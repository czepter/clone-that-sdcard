"""Finding removable media, mounting them read-only and watching for changes."""

from __future__ import annotations

import errno
import fcntl
import fnmatch
import json
import logging
import os
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .models import Disk, Partition

if TYPE_CHECKING:
    from .config import AllowRule, Config

log = logging.getLogger("ingest.devices")

BLKROSET = 0x125D
BLKROGET = 0x125E

SETTLE_SECONDS = 1.0  # a medium must be visible this long before on_insert fires
EVENT_DEBOUNCE = 0.5  # a burst of kernel events causes one scan, and scans are this far apart at most

SUPPORTED_FS = ("exfat", "vfat", "ntfs", "ext4", "ext3", "ext2")
EXT_FS = ("ext4", "ext3", "ext2")
# EFI system partition and Microsoft reserved partition (GPT GUIDs), EFI system (MBR type)
SKIPPED_PARTITION_TYPES = (
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae",
    "0xef",
)
MOUNT_OPTIONS = "ro,noexec,nosuid,nodev"

_SKIPPED_PREFIXES = ("ram", "zram", "dm-", "md", "sr", "zd")
_MMC_SPECIAL = re.compile(r"mmcblk\d+(boot\d+|rpmb)")


@dataclass(frozen=True)
class HostPaths:
    sys_block: str = "/sys/class/block"
    dev: str = "/dev"
    udev: str = "/run/udev/data"


@dataclass(frozen=True)
class Mounted:
    path: Path
    partition: Partition
    fs_type: str
    label: str | None
    uuid: str | None
    # One sentence per partition that was left alone, for the import's warnings.
    skipped: tuple[str, ...] = ()


class MountError(Exception):
    """The message is meant to be shown to a person."""


class MediumReadError(MountError):
    """A read of the medium failed. It may mean that the medium was pulled."""


class HostInUse(Exception):
    """The host has the disk open (mounted, or part of a pool or RAID). Not an error of the medium."""


# --- sysfs and udev ------------------------------------------------------------------


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    text = _read_text(path)
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def _udev_data(paths: HostPaths, sysdir: Path) -> dict[str, str]:
    devnum = _read_text(sysdir / "dev")
    if not devnum:
        return {}
    try:
        text = (Path(paths.udev) / f"b{devnum}").read_text(errors="replace")
    except OSError:
        return {}
    data: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("E:") and "=" in line:
            key, _, value = line[2:].partition("=")
            data[key] = value
    return data


def _decode_udev(value: str) -> str:
    """Undo udev's \\xHH escaping (used by the *_ENC variables)."""
    raw = re.sub(rb"\\x([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), value.encode())
    return raw.decode(errors="replace")


def _bus(name: str, resolved: str) -> str:
    parts = resolved.split("/")

    def has(pattern: str) -> bool:
        return any(re.fullmatch(pattern, p) for p in parts)

    if name.startswith("loop"):
        return "loop"
    if has(r"usb\d+"):  # a USB reader also has host/target components of SCSI
        return "usb"
    if name.startswith("mmcblk") or "mmc_host" in parts:
        return "mmc"
    if name.startswith("nvme") or "nvme" in parts:
        return "nvme"
    if has(r"ata\d+"):
        return "ata"
    if has(r"host\d+"):
        return "scsi"
    if has(r"virtio\d+"):
        return "virtio"
    return "other"


def _partitions(paths: HostPaths, name: str, sysdir: Path, disk_size: int, disk_udev: dict[str, str]) -> tuple[Partition, ...]:
    found: list[Partition] = []
    try:
        entries = sorted(sysdir.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        number = _read_int(entry / "partition")
        if number is None:
            continue  # queue, power, holders and the like
        sectors = _read_int(entry / "size") or 0
        found.append(_partition(paths, entry.name, entry, number, sectors * 512))
    found.sort(key=lambda p: p.number or 0)
    if found:
        return tuple(found)
    if disk_udev.get("ID_FS_TYPE"):  # file system without partition table
        return (_partition(paths, name, sysdir, None, disk_size, disk_udev),)
    return ()


def _partition(paths: HostPaths, name: str, sysdir: Path, number: int | None, size: int, udev: dict[str, str] | None = None) -> Partition:
    udev = _udev_data(paths, sysdir) if udev is None else udev
    label = udev.get("ID_FS_LABEL_ENC")
    return Partition(
        name=name,
        path=str(Path(paths.dev) / name),
        number=number,
        size=size,
        fs_type=udev.get("ID_FS_TYPE") or None,
        label=_decode_udev(label) if label else None,
        uuid=udev.get("ID_FS_UUID") or None,
    )


def _read_disk(paths: HostPaths, name: str, *, with_partitions: bool = True) -> Disk | None:
    """The whole disk `name`, or None if it is missing, a partition or of no interest."""
    if name.startswith(_SKIPPED_PREFIXES) or _MMC_SPECIAL.fullmatch(name):
        return None
    link = Path(paths.sys_block) / name
    sysdir = Path(os.path.realpath(link))
    if not sysdir.is_dir() or (sysdir / "partition").exists():
        return None
    size = (_read_int(sysdir / "size") or 0) * 512
    udev = _udev_data(paths, sysdir)
    serial = udev.get("ID_SERIAL_SHORT") or udev.get("ID_SERIAL") or None
    return Disk(
        name=name,
        path=str(Path(paths.dev) / name),
        size=size,
        bus=_bus(name, str(sysdir)),
        removable=_read_int(sysdir / "removable") == 1,
        diskseq=_read_int(sysdir / "diskseq"),
        serial=serial,
        partitions=_partitions(paths, name, sysdir, size, udev) if with_partitions else (),
    )


def _list_disks(paths: HostPaths, *, include_empty: bool, with_partitions: bool = True) -> list[Disk]:
    try:
        names = sorted(os.listdir(paths.sys_block))
    except OSError:
        return []
    disks = []
    for name in names:
        disk = _read_disk(paths, name, with_partitions=with_partitions)
        if disk is not None and (include_empty or disk.size > 0):
            disks.append(disk)
    return disks


def scan_disks(paths: HostPaths) -> list[Disk]:
    return _list_disks(paths, include_empty=False)


def _path_matches(disk: Disk, pattern: str) -> bool:
    if fnmatch.fnmatchcase(disk.path, pattern):
        return True
    return any(fnmatch.fnmatchcase(p.path, pattern) for p in disk.partitions)


def matches(disk: Disk, rules: Sequence[AllowRule]) -> bool:
    for rule in rules:
        if rule.path is None and rule.bus is None and rule.serial is None:
            continue  # an empty rule must not allow everything
        if rule.path is not None and not _path_matches(disk, rule.path):
            continue
        if rule.bus is not None and rule.bus != disk.bus:
            continue
        if rule.serial is not None and rule.serial != disk.serial:
            continue
        return True
    return False


def present(paths: HostPaths, disk: Disk) -> bool:
    current = _read_disk(paths, disk.name, with_partitions=False)
    return current is not None and current.identity == disk.identity


def probe_medium(paths: HostPaths, name: str) -> None:
    """Open the disk once so that the kernel re-checks a card reader's medium."""
    try:
        fd = os.open(Path(paths.dev) / name, os.O_RDONLY)
    except OSError:
        return  # ENOMEDIUM is the normal answer for an empty reader
    os.close(fd)


# --- checks before mounting ------------------------------------------------------------

EXT_MAGIC = 0xEF53
EXT_INCOMPAT_RECOVER = 0x4
FAT_PAGE = 4096


@contextmanager
def _device_reader(path: str) -> Iterator[Callable[[int, int], bytes]]:
    """Yields read(offset, length) for a device. Returns fewer bytes only at its end."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)

    def read(offset: int, length: int) -> bytes:
        chunks: list[bytes] = []
        got = 0
        while got < length:
            data = os.pread(fd, length - got, offset + got)
            if not data:
                break
            chunks.append(data)
            got += len(data)
        return b"".join(chunks)

    try:
        yield read
    finally:
        os.close(fd)


def _read_exact(read: Callable[[int, int], bytes], offset: int, length: int) -> bytes:
    data = read(offset, length)
    if len(data) != length:
        raise OSError(errno.EIO, os.strerror(errno.EIO))
    return data


def _check_ext_clean(read: Callable[[int, int], bytes], path: str) -> None:
    """Refuses an ext file system whose journal has not been replayed.

    The mount uses noload so that nothing is written to the medium. Without the
    replay, files that exist only in the journal would be missing or stale.
    """
    superblock = _read_exact(read, 1024, 1024)
    magic, = struct.unpack_from("<H", superblock, 0x38)
    incompat, = struct.unpack_from("<I", superblock, 0x60)
    if magic == EXT_MAGIC and incompat & EXT_INCOMPAT_RECOVER:
        raise MountError(
            f"The file system on {path} was not unmounted cleanly, and some of its changes are only in the journal. "
            "Mount it once on a computer, then insert it again. Nothing was imported."
        )


def _check_fat_directories(read: Callable[[int, int], bytes]) -> None:
    """Reads every directory of a FAT file system and raises OSError if a part cannot be read.

    The kernel skips an unreadable directory block without an error, so the files in
    it would be missing from the scan with no sign of it.
    """
    boot = _read_exact(read, 0, 512)
    bps, spc, reserved, nfats, root_entries, total16, _media, fat16 = struct.unpack_from("<HBHBHHBH", boot, 11)
    total32, fat32 = struct.unpack_from("<II", boot, 32)
    (root_cluster,) = struct.unpack_from("<I", boot, 44)
    fat_sectors = fat16 or fat32
    total = total16 or total32
    if bps not in (512, 1024, 2048, 4096) or spc == 0 or spc & (spc - 1) or not nfats or not fat_sectors:
        raise MountError("The FAT file system is damaged: its boot sector makes no sense.")
    root_sectors = (root_entries * 32 + bps - 1) // bps
    data_start = reserved + nfats * fat_sectors + root_sectors
    clusters = (total - data_start) // spc
    # The kernel takes FAT32 from the boot sector; the cluster count decides only between FAT12 and FAT16.
    bits = 32 if not fat16 and fat32 else 12 if clusters < 4085 else 16
    if bits != 32 and root_sectors == 0:
        raise MountError("The FAT file system is damaged: its root folder has no space.")
    end_of_chain = {12: 0xFF8, 16: 0xFFF8, 32: 0x0FFFFFF8}[bits]
    cluster_bytes = bps * spc
    fat_start = reserved * bps
    fat_bytes = fat_sectors * bps
    pages: dict[int, bytes] = {}

    def fat_bytes_at(offset: int, length: int) -> bytes:
        out = b""
        while length > 0:
            page, within = divmod(offset, FAT_PAGE)
            if page not in pages:
                size = min(FAT_PAGE, fat_bytes - page * FAT_PAGE)
                pages[page] = _read_exact(read, fat_start + page * FAT_PAGE, size)
            piece = pages[page][within : within + length]
            out += piece
            offset += len(piece)
            length -= len(piece)
        return out

    def next_cluster(cluster: int) -> int:
        if bits == 32:
            return struct.unpack("<I", fat_bytes_at(cluster * 4, 4))[0] & 0x0FFFFFFF
        if bits == 16:
            return struct.unpack("<H", fat_bytes_at(cluster * 2, 2))[0]
        value = struct.unpack("<H", fat_bytes_at(cluster + cluster // 2, 2))[0]
        return value >> 4 if cluster & 1 else value & 0xFFF

    def chain(first: int) -> Iterator[int]:
        cluster, seen = first, set()
        while True:
            if cluster < 2 or cluster >= clusters + 2 or cluster in seen:
                raise MountError("The FAT file system is damaged: a folder has an invalid cluster chain.")
            yield cluster
            seen.add(cluster)
            cluster = next_cluster(cluster)
            if cluster >= end_of_chain:
                return

    def blocks(first: int | None) -> Iterator[bytes]:
        step = min(cluster_bytes, FAT_PAGE)
        if first is None:  # the fixed root folder of FAT12 and FAT16
            offset = (reserved + nfats * fat_sectors) * bps
            for i in range(0, root_entries * 32, step):
                yield _read_exact(read, offset + i, min(step, root_entries * 32 - i))
            return
        for cluster in chain(first):
            offset = (data_start + (cluster - 2) * spc) * bps
            for i in range(0, cluster_bytes, step):
                yield _read_exact(read, offset + i, step)

    def subfolders(folder: int | None) -> Iterator[int]:
        for block in blocks(folder):
            for pos in range(0, len(block), 32):
                entry = block[pos : pos + 32]
                if entry[0] == 0:
                    return  # end of this folder
                attr = entry[11]
                is_folder = attr & 0x10 and not attr & 0x08 and attr != 0x0F
                if entry[0] == 0xE5 or not is_folder or entry[:2] == b". " or entry[:3] == b".. ":
                    continue
                first = struct.unpack_from("<H", entry, 26)[0]
                if bits == 32:
                    first |= struct.unpack_from("<H", entry, 20)[0] << 16
                if first >= 2:
                    yield first

    visited: set[int] = set()
    pending: list[int | None] = [root_cluster if bits == 32 else None]
    while pending:
        folder = pending.pop()
        if folder is not None:
            if folder in visited:
                continue
            visited.add(folder)
        pending.extend(subfolders(folder))


# --- mounting ------------------------------------------------------------------------


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout, check=False)


def _set_read_only(path: str, value: int) -> int | None:
    """Set BLKROSET and return the previous setting, or None if that was not possible."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as e:
        log.debug("cannot open %s to set read-only: %s", path, e)
        return None
    try:
        previous = struct.unpack("i", fcntl.ioctl(fd, BLKROGET, b"\0\0\0\0"))[0]
        fcntl.ioctl(fd, BLKROSET, struct.pack("i", value))
        return previous
    except OSError as e:
        log.debug("BLKROSET on %s failed: %s", path, e)
        return None
    finally:
        os.close(fd)


def _blkid(path: str) -> dict[str, str]:
    """File system and partition type of a device, probed from its content.

    The udev output format is used because it encodes unsafe characters; the export
    format would let a crafted label inject more lines.
    """
    try:
        result = _run(["blkid", "-p", "-o", "udev", path], 20)
    except subprocess.TimeoutExpired:
        raise MountError(f"Reading {path} took too long. The medium may be damaged.") from None
    except OSError as e:
        raise MountError(f"The blkid tool could not be run: {e}") from None
    if result.returncode not in (0, 2) or (result.returncode == 2 and result.stderr.strip()):
        detail = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else f"exit code {result.returncode}"
        raise MountError(f"{path} could not be read: {detail}")
    tags = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            tags[key] = value
    return tags


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)


def _size_text(n: int) -> str:
    value = float(n)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1000:
            return f"{int(value)} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


def _first_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0].removeprefix("mount: ") if lines else "no details from the system"


class Mounter:
    """Mounts the first usable partition of a disk read-only. Does not check the allow-list."""

    def __init__(self, paths: HostPaths, base: str = "/run/ingest/mnt", state_file: str | None = None) -> None:
        self.paths = paths
        self.base = base
        # Partitions whose read-only flag this process set, so that a crash cannot leave it set.
        self._state_file = state_file
        self._state_lock = threading.Lock()

    @contextmanager
    def mounted(self, disk: Disk) -> Iterator[Mounted]:
        current = _read_disk(self.paths, disk.name)
        if current is None or current.identity != disk.identity:
            raise MountError(f"The medium in {disk.path} was removed or changed before it could be read.")
        self._check_not_in_use(current)
        partition, tags, others = self._choose(current)
        fs_type = tags["ID_FS_TYPE"]

        self._remember(current, partition)
        previous_ro = _set_read_only(partition.path, 1)
        if previous_ro != 0:
            self._forget(partition)
        mountpoint: str | None = None
        clean = True  # False while a lazily unmounted file system may still be open
        try:
            self._check_medium(partition, fs_type)
            os.makedirs(self.base, exist_ok=True)
            mountpoint = tempfile.mkdtemp(prefix=f"{partition.name}-", dir=self.base)
            try:
                self._mount(partition, fs_type, mountpoint)
            except BaseException:
                # A mount that the tool gave up on may still have gone through.
                if os.path.ismount(mountpoint):
                    clean = self._unmount(mountpoint)
                raise
            label = tags.get("ID_FS_LABEL_ENC")
            try:
                yield Mounted(
                    path=Path(mountpoint),
                    partition=partition,
                    fs_type=fs_type,
                    label=_decode_udev(label) if label else None,
                    uuid=tags.get("ID_FS_UUID") or None,
                    skipped=others,
                )
            finally:
                clean = self._unmount(mountpoint)
        finally:
            if mountpoint is not None:
                self._remove_dir(mountpoint)
            # Only the writer of a previous setting restores it; a card that was write-protected stays so.
            if previous_ro == 0 and clean:
                _set_read_only(partition.path, 0)
                self._forget(partition)

    def restore_read_only(self) -> None:
        """At start-up: clears the read-only flag that a killed process left on a medium that is still in."""
        for entry in self._load_state():
            disk = _read_disk(self.paths, entry["disk"], with_partitions=False)
            if disk is None or disk.diskseq != entry["diskseq"]:
                continue  # the medium is gone; the flag went with it
            try:
                fd = os.open(entry["partition"], os.O_RDONLY | os.O_EXCL | os.O_CLOEXEC)
            except OSError as e:
                log.warning("not clearing the read-only flag of %s: %s", entry["partition"], e)
                continue
            os.close(fd)
            if _set_read_only(entry["partition"], 0) is not None:
                log.warning("cleared the read-only flag that was left on %s", entry["partition"])
        self._save_state([])

    def _load_state(self) -> list[dict]:
        if not self._state_file:
            return []
        try:
            with open(self._state_file) as f:
                entries = json.load(f)
        except (OSError, ValueError):
            return []
        return [e for e in entries if isinstance(e, dict) and {"disk", "diskseq", "partition"} <= e.keys()] if isinstance(entries, list) else []

    def _save_state(self, entries: list[dict]) -> None:
        if not self._state_file:
            return
        try:
            temp = f"{self._state_file}.tmp"
            with open(temp, "w") as f:
                json.dump(entries, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self._state_file)
        except OSError as e:
            log.warning("cannot record the read-only flag of a medium: %s", e)

    def _remember(self, disk: Disk, partition: Partition) -> None:
        with self._state_lock:
            entries = [e for e in self._load_state() if e["partition"] != partition.path]
            entries.append({"disk": disk.name, "diskseq": disk.diskseq, "partition": partition.path})
            self._save_state(entries)

    def _forget(self, partition: Partition) -> None:
        with self._state_lock:
            entries = self._load_state()
            kept = [e for e in entries if e["partition"] != partition.path]
            if len(kept) != len(entries):
                self._save_state(kept)

    def _check_medium(self, partition: Partition, fs_type: str) -> None:
        """Structure checks that the kernel's own error handling would hide."""
        if fs_type not in EXT_FS and fs_type != "vfat":
            return
        try:
            with _device_reader(partition.path) as read:
                if fs_type == "vfat":
                    _check_fat_directories(read)
                else:
                    _check_ext_clean(read, partition.path)
        except OSError as e:
            raise MediumReadError(f"Cannot read the medium: {_reason(e)}. It may be damaged.") from None

    def in_use(self, disk: Disk) -> bool:
        """True if the host has the whole disk open (mounted, pool or RAID member)."""
        try:
            fd = os.open(disk.path, os.O_RDONLY | os.O_EXCL)
        except OSError as e:
            return e.errno == errno.EBUSY
        os.close(fd)
        return False

    def _check_not_in_use(self, disk: Disk) -> None:
        try:
            fd = os.open(disk.path, os.O_RDONLY | os.O_EXCL)
        except OSError as e:
            if e.errno == errno.EBUSY:
                raise MountError(
                    f"{disk.path} is in use by the host (mounted, or part of a storage pool or RAID). It was not mounted."
                ) from None
            if e.errno == errno.ENOMEDIUM:
                raise MountError(f"There is no medium in {disk.path}.") from None
            raise MountError(f"{disk.path} cannot be opened: {e.strerror}.") from None
        os.close(fd)

    def _choose(self, disk: Disk) -> tuple[Partition, dict[str, str], tuple[str, ...]]:
        """The partition to import, its blkid tags, and a sentence for each partition left alone."""
        candidates = [p for p in disk.partitions if p.number is not None]
        if not candidates:
            candidates = [Partition(name=disk.name, path=disk.path, number=None, size=disk.size)]
        unsupported: list[str] = []
        passed_over: list[str] = []  # a sentence for each unsupported partition in front of the chosen one
        chosen: tuple[Partition, dict[str, str]] | None = None
        others: list[str] = []
        for partition in candidates:
            try:
                tags = _blkid(partition.path)
            except MountError:
                if chosen is None:
                    raise
                others.append(f"Partition {partition.number} could not be read and was not imported.")
                continue
            if tags.get("ID_PART_ENTRY_TYPE", "").lower() in SKIPPED_PARTITION_TYPES:
                continue
            fs_type = tags.get("ID_FS_TYPE")
            if chosen is not None:
                if fs_type:
                    others.append(f"Partition {partition.number} ({fs_type}, {_size_text(partition.size)}) was not imported.")
                continue
            if fs_type in SUPPORTED_FS:
                chosen = (partition, tags)
                continue
            if fs_type:
                unsupported.append(fs_type)
                passed_over.append(f"Partition {partition.number} ({fs_type}, {_size_text(partition.size)}) was not imported.")
            elif tags.get("ID_PART_TABLE_TYPE") and partition.number is None:
                raise MountError(f"{disk.path} has a partition table, but the system shows no partitions on it.")
        if chosen is not None:
            return chosen[0], chosen[1], (*passed_over, *others)
        if unsupported:
            raise MountError(
                f"No supported file system found (found: {', '.join(unsupported)}). Supported are exFAT, FAT32, NTFS and ext4."
            )
        raise MountError(
            f"No file system could be recognised on {disk.path}. The medium may be blank, damaged or formatted in an unsupported way."
        )

    def _mount(self, partition: Partition, fs_type: str, mountpoint: str) -> None:
        kinds = ["ntfs3", "ntfs"] if fs_type == "ntfs" else ["ext4"] if fs_type in EXT_FS else [fs_type]
        # A plain read-only ext4 mount still replays the journal, which writes to the medium.
        options = MOUNT_OPTIONS + (",noload" if fs_type in EXT_FS else "")
        error = ""
        for kind in kinds:
            try:
                result = _run(["mount", "-t", kind, "-o", options, partition.path, mountpoint], 60)
            except subprocess.TimeoutExpired:
                error = "the system did not answer in time"
                if os.path.ismount(mountpoint) and not self._unmount(mountpoint):
                    break  # the caller finds it mounted and detaches it
                continue
            except OSError as e:
                raise MountError(f"The mount tool could not be run: {e}") from None
            if result.returncode == 0:
                return
            error = _first_line(result.stderr)
        advice = (
            "The container needs the SYS_ADMIN capability and an unconfined AppArmor profile."
            if "permission denied" in error.lower()
            else "The medium may be damaged."
        )
        raise MountError(f"The {fs_type} file system on {partition.path} could not be mounted ({error}). {advice}")

    def _unmount(self, mountpoint: str) -> bool:
        """True after a clean unmount, False if only a lazy unmount worked or nothing did."""
        try:
            if _run(["umount", mountpoint], 30).returncode == 0:
                return True
        except (subprocess.TimeoutExpired, OSError) as e:
            log.warning("umount of %s failed: %s", mountpoint, e)
        log.warning("%s is busy, unmounting it lazily", mountpoint)
        try:
            if _run(["umount", "-l", mountpoint], 30).returncode == 0:
                return False
        except (subprocess.TimeoutExpired, OSError) as e:
            log.error("lazy umount of %s failed: %s", mountpoint, e)
            return False
        log.error("could not unmount %s", mountpoint)
        return False

    @staticmethod
    def _remove_dir(path: str) -> None:
        try:
            os.rmdir(path)
        except OSError as e:
            log.debug("cannot remove mount point %s: %s", path, e)


# --- watching ------------------------------------------------------------------------


def _open_uevent_socket() -> socket.socket | None:
    """Kernel uevents (netlink protocol 15, group 1). Without them the watcher just polls."""
    try:
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 15)
        sock.bind((0, 1))
    except (OSError, AttributeError) as e:
        log.debug("no uevent socket, polling only: %s", e)
        return None
    return sock


class Watcher(threading.Thread):
    """Reports media that appear on, and disappear from, allow-listed devices."""

    def __init__(
        self,
        paths: HostPaths,
        get_config: Callable[[], Config],
        on_insert: Callable[[Disk], None],
        on_remove: Callable[[Disk], None],
        interval: float = 2.0,
    ) -> None:
        super().__init__(name="device-watcher", daemon=True)
        self.paths = paths
        self._get_config = get_config
        self._on_insert = on_insert
        self._on_remove = on_remove
        self._interval = interval
        self._settle = min(SETTLE_SECONDS, interval)
        self._now = time.monotonic
        self._halt = threading.Event()
        self._kick = threading.Event()
        self._lock = threading.Lock()
        self._snapshot: list[Disk] = []
        self._scanned_at = self._now()  # when the snapshot was last replaced; the start counts until the first scan ends
        self._pending: dict[tuple, float] = {}  # identity -> first seen
        self._fired: dict[tuple, Disk] = {}  # identity -> disk that on_insert was called for
        self._retrying: set[tuple] = set()  # identities whose on_insert raised

    def snapshot(self) -> list[Disk]:
        with self._lock:
            return list(self._snapshot)

    def scan_age(self) -> float:
        """Seconds since a scan of the devices last finished. A scan that hangs, for example in an open() on a
        faulty reader, leaves the snapshot as it was, and this is the only sign of it."""
        with self._lock:
            return max(0.0, self._now() - self._scanned_at)

    def stop(self) -> None:
        self._halt.set()
        self._kick.set()

    def run(self) -> None:
        sock = _open_uevent_socket()
        if sock is not None:
            threading.Thread(target=self._listen, args=(sock,), name="uevent-listener", daemon=True).start()
        try:
            while not self._halt.is_set():
                try:
                    self._tick()
                except Exception:
                    log.exception("device scan failed")
                self._sleep()
        finally:
            if sock is not None:
                sock.close()

    def _sleep(self) -> None:
        timeout = self._settle if self._pending else self._interval
        if self._kick.wait(timeout) and not self._halt.is_set():
            # Let the burst of events that usually follows one change finish, then scan once.
            self._halt.wait(EVENT_DEBOUNCE)
            self._kick.clear()

    def _listen(self, sock: socket.socket) -> None:
        sock.settimeout(0.5)
        while not self._halt.is_set():
            try:
                data = sock.recv(16384)
            except TimeoutError:
                continue
            except OSError as e:
                if e.errno == errno.ENOBUFS:  # overflowed by a flood: something changed
                    self._kick.set()
                    continue
                log.debug("uevent socket closed: %s", e)
                return
            if not data:
                return
            if b"SUBSYSTEM=block" in data:
                self._kick.set()

    def _tick(self) -> None:
        rules = self._get_config().source.allow
        if rules:
            for disk in _list_disks(self.paths, include_empty=True):
                if disk.removable and matches(disk, rules):
                    probe_medium(self.paths, disk.name)
        disks = scan_disks(self.paths)
        with self._lock:
            self._snapshot = disks
            self._scanned_at = self._now()

        allowed = {d.identity: d for d in disks if matches(d, rules)}
        present_now = {d.identity for d in disks}
        now = self._now()

        for identity in list(self._fired):
            if identity in allowed:
                continue
            gone = self._fired.pop(identity)
            if identity not in present_now:  # leaving the allow-list is not a removal
                self._call(self._on_remove, gone)
        for identity in list(self._pending):
            if identity not in allowed:
                del self._pending[identity]
        self._retrying.intersection_update(allowed)

        for identity, disk in allowed.items():
            if identity in self._fired:
                continue
            first_seen = self._pending.setdefault(identity, now)
            if now - first_seen >= self._settle:
                del self._pending[identity]
                self._fired[identity] = disk
                if self._call(self._on_insert, disk, quiet=identity in self._retrying):
                    self._retrying.discard(identity)
                else:
                    # Nothing took the medium on: try again on a later tick, without filling the log.
                    del self._fired[identity]
                    self._retrying.add(identity)

    @staticmethod
    def _call(callback: Callable[[Disk], None], disk: Disk, quiet: bool = False) -> bool:
        try:
            callback(disk)
        except HostInUse:
            return False  # the callback logged it once; the disk is asked about again on a later tick
        except Exception:
            if not quiet:
                log.exception("device callback failed for %s", disk.path)
            return False
        return True
