"""Device scanning, matching, mounting and watching against fake sysfs, /dev and udev trees."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from ingest import devices
from ingest.devices import HostPaths, Mounter, MountError, Watcher, _check_ext_clean, _check_fat_directories, matches, present, scan_disks
from ingest.models import Disk, Partition

USB_PATH = "pci0000:00/0000:00:14.0/usb1/1-2/1-2:1.0/host6/target6:0:0/6:0:0:0/block"
SD_PATH = "pci0000:00/0000:00:1a.0/mmc_host/mmc0/mmc0:aaaa/block"
EFI = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
MS_RESERVED = "e3c9e316-0b5c-4db8-817d-f92df00215ae"


class Tree:
    """A fake /sys/class/block, /dev and /run/udev/data below a temporary directory."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.paths = HostPaths(str(root / "sys/class/block"), str(root / "dev"), str(root / "run/udev/data"))
        for p in (self.paths.sys_block, self.paths.dev, self.paths.udev):
            Path(p).mkdir(parents=True)
        self._minor = 0

    def _udev(self, devnum: str, data: dict[str, str] | None) -> None:
        if data is not None:
            lines = ["S:disk/by-id/x", "I:123"] + [f"E:{k}={v}" for k, v in data.items()]
            (Path(self.paths.udev) / f"b{devnum}").write_text("\n".join(lines) + "\n")

    def add_disk(
        self,
        name: str,
        *,
        sectors: int = 2048,
        devpath: str = USB_PATH,
        removable: bool = True,
        diskseq: int | None = 7,
        udev: dict[str, str] | None = None,
        partitions: tuple[tuple[int, int, dict[str, str] | None], ...] = (),
    ) -> Path:
        """partitions: (number, sectors, udev data)."""
        sysdir = self.root / "sys/devices" / devpath / name
        sysdir.mkdir(parents=True, exist_ok=True)
        (sysdir / "size").write_text(f"{sectors}\n")
        (sysdir / "removable").write_text("1\n" if removable else "0\n")
        if diskseq is not None:
            (sysdir / "diskseq").write_text(f"{diskseq}\n")
        self._minor += 16
        (sysdir / "dev").write_text(f"8:{self._minor}\n")
        for junk in ("queue", "power", "holders"):
            (sysdir / junk).mkdir(exist_ok=True)
        self._udev(f"8:{self._minor}", udev)
        link = Path(self.paths.sys_block) / name
        if not link.is_symlink():
            link.symlink_to(os.path.relpath(sysdir, link.parent))
        (Path(self.paths.dev) / name).touch()
        for number, psectors, pudev in partitions:
            pname = f"{name}p{number}" if name[-1].isdigit() else f"{name}{number}"
            pdir = sysdir / pname
            pdir.mkdir(exist_ok=True)
            (pdir / "partition").write_text(f"{number}\n")
            (pdir / "size").write_text(f"{psectors}\n")
            (pdir / "dev").write_text(f"8:{self._minor + number}\n")
            self._udev(f"8:{self._minor + number}", pudev)
            plink = Path(self.paths.sys_block) / pname
            if not plink.is_symlink():
                plink.symlink_to(os.path.relpath(pdir, plink.parent))
            (Path(self.paths.dev) / pname).touch()
        return sysdir

    def set_size(self, name: str, sectors: int) -> None:
        (Path(os.path.realpath(Path(self.paths.sys_block) / name)) / "size").write_text(f"{sectors}\n")

    def set_diskseq(self, name: str, seq: int) -> None:
        (Path(os.path.realpath(Path(self.paths.sys_block) / name)) / "diskseq").write_text(f"{seq}\n")

    def remove(self, name: str) -> None:
        (Path(self.paths.sys_block) / name).unlink()


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


@pytest.fixture(autouse=True)
def no_real_uevents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(devices, "_open_uevent_socket", lambda: None)


def rule(path: str | None = None, bus: str | None = None, serial: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(path=path, bus=bus, serial=serial)


def disk_of(tree: Tree, name: str) -> Disk:
    (found,) = [d for d in scan_disks(tree.paths) if d.name == name]
    return found


# --- scan_disks ----------------------------------------------------------------------


def test_usb_disk_with_partitions_and_udev_data(tree: Tree) -> None:
    tree.add_disk(
        "sdb",
        sectors=2000,
        udev={"ID_SERIAL": "Vendor_Reader_0123", "ID_SERIAL_SHORT": "0123", "ID_PART_TABLE_TYPE": "gpt"},
        partitions=(
            (2, 1000, {"ID_FS_TYPE": "exfat", "ID_FS_LABEL": "MY_CARD", "ID_FS_LABEL_ENC": "MY\\x20CARD", "ID_FS_UUID": "ABCD-1234"}),
            (1, 100, {"ID_FS_TYPE": "vfat"}),
        ),
    )
    (disk,) = scan_disks(tree.paths)
    assert (disk.name, disk.path, disk.size, disk.bus) == ("sdb", f"{tree.paths.dev}/sdb", 2000 * 512, "usb")
    assert disk.removable is True
    assert disk.diskseq == 7
    assert disk.serial == "0123"
    assert [(p.number, p.name, p.size) for p in disk.partitions] == [(1, "sdb1", 100 * 512), (2, "sdb2", 1000 * 512)]
    second = disk.partitions[1]
    assert second.path == f"{tree.paths.dev}/sdb2"
    assert (second.fs_type, second.label, second.uuid) == ("exfat", "MY CARD", "ABCD-1234")
    assert disk.partitions[0].label is None


def test_serial_falls_back_to_id_serial(tree: Tree) -> None:
    tree.add_disk("sdb", udev={"ID_SERIAL": "Vendor_0123"})
    assert disk_of(tree, "sdb").serial == "Vendor_0123"


@pytest.mark.parametrize(
    ("name", "devpath", "bus"),
    [
        ("sdb", USB_PATH, "usb"),  # USB wins over the SCSI host in its path
        ("mmcblk0", SD_PATH, "mmc"),
        ("nvme0n1", "pci0000:00/0000:00:01.1/0000:01:00.0/nvme/nvme0", "nvme"),
        ("sda", "pci0000:00/0000:00:17.0/ata1/host0/target0:0:0/0:0:0:0/block", "ata"),
        ("sdc", "pci0000:00/0000:00:1e.0/virtio1/host0/target0:0:0/0:0:0:0/block", "scsi"),
        ("vda", "pci0000:00/0000:00:04.0/virtio2/block", "virtio"),
        ("loop7", "virtual/block", "loop"),
        ("xyz0", "platform/odd/block", "other"),
    ],
)
def test_bus_comes_from_the_resolved_path(tree: Tree, name: str, devpath: str, bus: str) -> None:
    tree.add_disk(name, devpath=devpath)
    assert disk_of(tree, name).bus == bus


@pytest.mark.parametrize(
    "name", ["ram0", "zram0", "dm-0", "md0", "sr0", "zd0", "mmcblk0boot0", "mmcblk0boot1", "mmcblk0rpmb"]
)
def test_uninteresting_devices_are_skipped(tree: Tree, name: str) -> None:
    tree.add_disk(name, devpath="virtual/block")
    assert scan_disks(tree.paths) == []


def test_zero_size_and_unattached_loop_devices_are_skipped_but_attached_ones_listed(tree: Tree) -> None:
    tree.add_disk("sdb", sectors=0)  # reader without a medium
    tree.add_disk("loop0", sectors=0, devpath="virtual/block", removable=False)
    tree.add_disk("loop1", sectors=8, devpath="virtual/block", removable=False)
    assert [d.name for d in scan_disks(tree.paths)] == ["loop1"]


def test_partitions_are_not_listed_as_disks_and_junk_subdirectories_are_ignored(tree: Tree) -> None:
    tree.add_disk("mmcblk0", devpath=SD_PATH, partitions=((1, 100, None),))
    (disk,) = scan_disks(tree.paths)
    assert disk.name == "mmcblk0"
    assert [p.name for p in disk.partitions] == ["mmcblk0p1"]  # not queue, power or holders


def test_file_system_without_partition_table_becomes_one_partition(tree: Tree) -> None:
    tree.add_disk("sdb", udev={"ID_FS_TYPE": "vfat", "ID_FS_LABEL_ENC": "CARD", "ID_FS_UUID": "1111-2222"})
    (disk,) = scan_disks(tree.paths)
    (part,) = disk.partitions
    assert (part.number, part.path, part.fs_type, part.label) == (None, disk.path, "vfat", "CARD")
    assert part.size == disk.size


def test_disk_without_udev_data_or_diskseq(tree: Tree) -> None:
    tree.add_disk("sdb", diskseq=None, udev=None)
    (disk,) = scan_disks(tree.paths)
    assert disk.diskseq is None and disk.serial is None and disk.partitions == ()


def test_broken_sysfs_entries_do_not_break_the_scan(tree: Tree) -> None:
    tree.add_disk("sdb")
    tree.add_disk("sdc")
    sysdir = Path(os.path.realpath(Path(tree.paths.sys_block) / "sdc"))
    (sysdir / "size").write_text("garbage\n")
    (Path(tree.paths.sys_block) / "sdd").symlink_to("../../devices/gone/sdd")  # dangling
    assert [d.name for d in scan_disks(tree.paths)] == ["sdb"]


def test_missing_sys_block_gives_empty_list(tmp_path: Path) -> None:
    assert scan_disks(HostPaths(str(tmp_path / "nope"), str(tmp_path), str(tmp_path))) == []


def test_udev_data_for_the_wrong_device_number_is_not_used(tree: Tree) -> None:
    tree.add_disk("sdb", udev={"ID_SERIAL_SHORT": "mine"})
    tree.add_disk("sdc", udev=None)
    assert disk_of(tree, "sdc").serial is None


# --- matches, present, probe_medium ----------------------------------------------------


def make_disk(**kw) -> Disk:
    base = dict(name="sdb", path="/dev/sdb", size=1, bus="usb", removable=True, diskseq=1, serial="S1", partitions=())
    base.update(kw)
    return Disk(**base)


def test_matches_path_bus_serial() -> None:
    disk = make_disk()
    assert matches(disk, [rule(path="/dev/sd*")])
    assert not matches(disk, [rule(path="/dev/mmcblk*")])
    assert matches(disk, [rule(bus="usb")])
    assert not matches(disk, [rule(bus="mmc")])
    assert matches(disk, [rule(serial="S1")])
    assert not matches(disk, [rule(serial="S2")])


def test_keys_in_one_rule_are_anded_and_rules_are_ored() -> None:
    disk = make_disk()
    assert not matches(disk, [rule(bus="usb", serial="S2")])
    assert matches(disk, [rule(bus="usb", serial="S2"), rule(path="/dev/sdb")])
    assert not matches(disk, [])


def test_rule_without_any_key_matches_nothing() -> None:
    assert not matches(make_disk(), [rule()])


def test_disk_without_serial_never_matches_a_serial_rule() -> None:
    assert not matches(make_disk(serial=None), [rule(serial="")])
    assert not matches(make_disk(serial=None), [rule(serial="S1")])


def test_glob_matching_only_a_partition_selects_the_disk() -> None:
    part = Partition(name="sdb1", path="/dev/sdb1", number=1, size=1)
    disk = make_disk(partitions=(part,))
    assert matches(disk, [rule(path="/dev/sdb1")])
    assert not matches(disk, [rule(path="/dev/sdb2")])
    assert not matches(make_disk(name="sdc", path="/dev/sdc"), [rule(path="/dev/sdb1")])
    assert not matches(disk, [rule(path="/dev/sdb1", bus="mmc")])  # the other keys still apply


def test_present_requires_same_name_diskseq_and_size(tree: Tree) -> None:
    tree.add_disk("sdb", sectors=100, diskseq=5)
    disk = disk_of(tree, "sdb")
    assert present(tree.paths, disk)
    tree.set_diskseq("sdb", 6)
    assert not present(tree.paths, disk)
    tree.set_diskseq("sdb", 5)
    tree.set_size("sdb", 200)
    assert not present(tree.paths, disk)
    tree.set_size("sdb", 0)
    assert not present(tree.paths, disk)
    tree.set_size("sdb", 100)
    assert present(tree.paths, disk)
    tree.remove("sdb")
    assert not present(tree.paths, disk)


def test_probe_medium_opens_the_disk_read_only_and_swallows_errors(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    opened: list[tuple[str, int]] = []
    real_open = os.open

    def fake_open(path, flags, *a, **kw):
        opened.append((str(path), flags))
        if str(path).endswith("sdc"):
            raise OSError(errno.ENOMEDIUM, "No medium found")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(devices.os, "open", fake_open)
    devices.probe_medium(tree.paths, "sdb")
    devices.probe_medium(tree.paths, "sdc")  # no medium: no exception
    devices.probe_medium(tree.paths, "missing")  # no node: no exception
    assert opened[0] == (f"{tree.paths.dev}/sdb", os.O_RDONLY)


# --- Mounter -------------------------------------------------------------------------


@dataclass
class Fake:
    """Replaces subprocesses and the read-only ioctls; records everything in one ordered log."""

    log: list[tuple]
    blkid: dict[str, dict[str, str] | int]  # device path -> tags, or a return code
    mount_results: dict[str, int]  # mount -t <type> -> return code
    umount_rc: int = 0
    lazy_rc: int = 0
    ro_state: int = 0
    mount_hangs: bool = False

    def run(self, args: list[str], timeout: float):
        assert isinstance(args, list) and all(isinstance(a, str) for a in args)
        assert timeout > 0
        self.log.append(("run", *args))
        cp = lambda rc, out="", err="": subprocess.CompletedProcess(args, rc, out, err)  # noqa: E731
        if args[0] == "blkid":
            answer = self.blkid.get(args[-1], {})
            if isinstance(answer, int):
                return cp(answer, "", "blkid: error")
            return cp(0 if answer else 2, "".join(f"{k}={v}\n" for k, v in answer.items()))
        if args[0] == "mount":
            if self.mount_hangs:
                raise subprocess.TimeoutExpired(args, timeout)
            kind = args[2]
            rc = self.mount_results.get(kind, 0)
            return cp(rc, "", "" if rc == 0 else "mount: wrong fs type, bad option, bad superblock on x\n       dmesg may have more\n")
        if args[:2] == ["umount", "-l"]:
            return cp(self.lazy_rc)
        if args[0] == "umount":
            return cp(self.umount_rc, "", "umount: target is busy\n")
        raise AssertionError(args)

    def ioctl(self, fd: int, request: int, arg: bytes):
        import struct

        if request == devices.BLKROGET:
            return struct.pack("i", self.ro_state)
        assert request == devices.BLKROSET
        (value,) = struct.unpack("i", arg)
        self.log.append(("BLKROSET", value))
        self.ro_state = value
        return arg


@contextlib.contextmanager
def _empty_reader(path: str):
    yield lambda offset, length: b""


@pytest.fixture
def fake(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> Fake:
    f = Fake(log=[], blkid={}, mount_results={})
    monkeypatch.setattr(devices, "_run", f.run)
    monkeypatch.setattr(devices.fcntl, "ioctl", f.ioctl)
    # The structure checks read the device; they have their own tests below.
    monkeypatch.setattr(devices, "_check_ext_clean", lambda read, path: None)
    monkeypatch.setattr(devices, "_check_fat_directories", lambda read: None)
    monkeypatch.setattr(devices, "_device_reader", _empty_reader)
    return f


def tags(fs: str | None, label: str | None = None, part_type: str | None = None, table: str | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    if fs:
        out["ID_FS_TYPE"] = fs
        out["ID_FS_UUID"] = "u-" + fs
    if label:
        out["ID_FS_LABEL_ENC"] = label
    if part_type:
        out["ID_PART_ENTRY_TYPE"] = part_type
    if table:
        out["ID_PART_TABLE_TYPE"] = table
    return out


def commands(fake: Fake, name: str) -> list[tuple]:
    return [e for e in fake.log if e[0] == "run" and e[1] == name]


def mounter(tree: Tree, tmp_path: Path) -> Mounter:
    return Mounter(tree.paths, base=str(tmp_path / "mnt"))


def test_mount_read_only_with_safe_options_and_restore(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", partitions=((1, 100, None),))
    disk = disk_of(tree, "sdb")
    fake.blkid[f"{tree.paths.dev}/sdb1"] = tags("vfat", "SD\\x20CARD")
    with mounter(tree, tmp_path).mounted(disk) as m:
        assert m.path.is_dir() and m.path.parent == tmp_path / "mnt"
        assert (m.fs_type, m.label, m.uuid) == ("vfat", "SD CARD", "u-vfat")
        assert m.partition.name == "sdb1"
        assert ("BLKROSET", 1) in fake.log
        assert not commands(fake, "umount")
    (mount,) = commands(fake, "mount")
    assert mount[1:6] == ("mount", "-t", "vfat", "-o", "ro,noexec,nosuid,nodev")
    assert mount[6] == f"{tree.paths.dev}/sdb1"
    order = [e[0] if e[0] != "run" else e[1] for e in fake.log]
    assert order.index("BLKROSET") < order.index("mount") < order.index("umount")
    assert fake.log[-1] == ("BLKROSET", 0)
    assert list((tmp_path / "mnt").iterdir()) == []


def test_ext_file_systems_use_the_ext4_driver_without_journal_replay(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    for fs in ("ext4", "ext3", "ext2"):
        fake.log.clear()
        fake.blkid[f"{tree.paths.dev}/sdb"] = tags(fs)
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
            assert m.fs_type == fs
        (mount,) = commands(fake, "mount")
        assert mount[3] == "ext4"
        assert "noload" in mount[5].split(",") and "ro" in mount[5].split(",")


def test_other_file_systems_get_no_noload(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
        pass
    assert commands(fake, "mount")[0][3:6] == ("exfat", "-o", "ro,noexec,nosuid,nodev")


def test_whole_disk_file_system_is_mounted_from_the_disk_node(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.partition.number is None and m.partition.path == f"{tree.paths.dev}/sdb"
    assert commands(fake, "mount")[0][-2] == f"{tree.paths.dev}/sdb"


def test_efi_and_reserved_partitions_are_skipped_and_first_supported_wins(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", partitions=((1, 10, None), (2, 10, None), (3, 10, None), (4, 10, None)))
    d = tree.paths.dev
    fake.blkid[f"{d}/sdb1"] = tags("vfat", part_type=EFI.upper())  # supported type, but the EFI system partition
    fake.blkid[f"{d}/sdb2"] = tags(None, part_type=MS_RESERVED)
    fake.blkid[f"{d}/sdb3"] = tags("crypto_LUKS")  # unsupported, skipped over
    fake.blkid[f"{d}/sdb4"] = tags("ext4")
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.partition.name == "sdb4"
    assert [c[-1] for c in commands(fake, "blkid")] == [f"{d}/sdb{i}" for i in (1, 2, 3, 4)]


def test_mbr_efi_partition_type_is_skipped(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", partitions=((1, 10, None), (2, 10, None)))
    d = tree.paths.dev
    fake.blkid[f"{d}/sdb1"] = tags("vfat", part_type="0xef")
    fake.blkid[f"{d}/sdb2"] = tags("exfat", part_type="0x7")
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.partition.name == "sdb2"


def test_ntfs_tries_ntfs3_then_ntfs(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("ntfs")
    fake.mount_results["ntfs3"] = 32
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.fs_type == "ntfs"
    assert [c[3] for c in commands(fake, "mount")] == ["ntfs3", "ntfs"]


def test_ntfs_failing_both_drivers_is_a_clear_error_and_cleans_up(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("ntfs")
    fake.mount_results.update(ntfs3=32, ntfs=32)
    with pytest.raises(MountError, match=r"ntfs file system on .*sdb could not be mounted.*bad superblock"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            raise AssertionError("must not get here")
    assert not commands(fake, "umount")  # nothing was mounted
    assert fake.log[-1] == ("BLKROSET", 0)
    assert list((tmp_path / "mnt").iterdir()) == []


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (tags("crypto_LUKS"), "crypto_LUKS"),
        (tags("btrfs"), "btrfs"),
        ({}, "No file system could be recognised"),
        (tags(None, table="gpt"), "partition table, but the system shows no partitions"),
    ],
)
def test_nothing_usable_is_a_message_and_never_a_mount(tree: Tree, fake: Fake, tmp_path: Path, answer: dict, text: str) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = answer
    with pytest.raises(MountError, match=text):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass
    assert not commands(fake, "mount")


def test_blkid_failure_and_timeout_become_mount_errors(tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = 4
    with pytest.raises(MountError, match="could not be read"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass

    def hang(args, timeout):
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(devices, "_run", hang)
    with pytest.raises(MountError, match="took too long"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass


def test_label_with_control_characters_is_decoded_not_injected(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    # blkid -o udev encodes a newline as \x0a, so it can never start a new KEY=value line
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat", "a\\x20b\\x0aID_FS_TYPE=ntfs\\xc3\\xa4")
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.fs_type == "exfat"
        assert m.label == "a b\nID_FS_TYPE=ntfsä"


def test_disk_in_use_by_the_host_is_never_probed_or_mounted(tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    flags_seen: list[int] = []
    real_open = os.open

    def busy(path, flags, *a, **kw):
        if flags & os.O_EXCL:
            flags_seen.append(flags)
            raise OSError(errno.EBUSY, "Device or resource busy")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(devices.os, "open", busy)
    with pytest.raises(MountError, match="in use by the host"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass
    assert flags_seen and flags_seen[0] & os.O_ACCMODE == os.O_RDONLY
    assert fake.log == []  # no blkid, no mount, no BLKROSET


def test_in_use_answers_for_ebusy_only(tree: Tree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    real_open = os.open
    answer = {"error": errno.EBUSY}

    def opener(path, flags, *a, **kw):
        if flags & os.O_EXCL and answer["error"]:
            raise OSError(answer["error"], "x")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(devices.os, "open", opener)
    disk, m = disk_of(tree, "sdb"), mounter(tree, tmp_path)
    assert m.in_use(disk) is True
    answer["error"] = errno.ENOMEDIUM
    assert m.in_use(disk) is False  # an empty reader is not the host using it
    answer["error"] = 0
    assert m.in_use(disk) is False


def test_exclusive_open_is_closed_again_before_mounting(tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    open_fds: set[int] = set()
    real_open, real_close = os.open, os.close

    def tracking_open(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        if flags & os.O_EXCL:
            open_fds.add(fd)
        return fd

    def tracking_close(fd):
        open_fds.discard(fd)
        real_close(fd)

    monkeypatch.setattr(devices.os, "open", tracking_open)
    monkeypatch.setattr(devices.os, "close", tracking_close)
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
        assert open_fds == set()


def test_no_medium_in_reader_is_reported(tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    disk = disk_of(tree, "sdb")

    def nomedium(path, flags, *a, **kw):
        raise OSError(errno.ENOMEDIUM, "No medium found")

    monkeypatch.setattr(devices.os, "open", nomedium)
    with pytest.raises(MountError, match="no medium"):
        with mounter(tree, tmp_path).mounted(disk):
            pass


def test_medium_swapped_since_the_scan_is_refused(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", diskseq=3)
    disk = disk_of(tree, "sdb")
    tree.set_diskseq("sdb", 4)
    with pytest.raises(MountError, match="removed or changed"):
        with mounter(tree, tmp_path).mounted(disk):
            pass
    assert fake.log == []
    tree.remove("sdb")
    with pytest.raises(MountError, match="removed or changed"):
        with mounter(tree, tmp_path).mounted(disk):
            pass


def test_busy_unmount_falls_back_to_lazy_and_keeps_device_read_only(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    fake.umount_rc = 32
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
        pass
    umounts = commands(fake, "umount")
    assert len(umounts) == 2
    assert umounts[0][2] != "-l" and umounts[1][2] == "-l"
    assert umounts[0][-1] == umounts[1][-1]
    assert ("BLKROSET", 0) not in fake.log  # still possibly open: stays read-only


def test_failing_lazy_unmount_does_not_raise(tree: Tree, fake: Fake, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    fake.umount_rc = 32
    fake.lazy_rc = 1
    with caplog.at_level(logging.ERROR, logger="ingest.devices"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass
    assert any("could not unmount" in r.message for r in caplog.records)


def test_body_exception_still_unmounts_and_propagates(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    with pytest.raises(KeyError):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            raise KeyError("boom")
    assert len(commands(fake, "umount")) == 1
    assert fake.log[-1] == ("BLKROSET", 0)
    assert list((tmp_path / "mnt").iterdir()) == []


def test_write_protected_medium_is_left_as_it_was(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    fake.ro_state = 1  # card with its write-protect switch on
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
        pass
    assert ("BLKROSET", 0) not in fake.log
    assert fake.ro_state == 1


def test_mount_still_works_when_blkroset_is_not_possible(tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")

    def denied(fd, request, arg):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(devices.fcntl, "ioctl", denied)
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
        pass
    assert len(commands(fake, "mount")) == 1


# --- checks before mounting -------------------------------------------------------------


def ext_superblock(*, incompat: int = 0, magic: int = 0xEF53) -> bytes:
    block = bytearray(2048)
    struct.pack_into("<H", block, 1024 + 0x38, magic)
    struct.pack_into("<I", block, 1024 + 0x60, incompat)
    return bytes(block)


def reader_of(image: bytes | bytearray):
    return lambda offset, length: bytes(image[offset : offset + length])


def test_ext_with_an_unreplayed_journal_is_refused_with_advice() -> None:
    with pytest.raises(MountError, match=r"not unmounted cleanly.*Mount it once on a computer, then insert it again"):
        _check_ext_clean(reader_of(ext_superblock(incompat=0x4 | 0x40)), "/dev/sdb1")
    _check_ext_clean(reader_of(ext_superblock(incompat=0x40)), "/dev/sdb1")  # extents, no recovery flag
    _check_ext_clean(reader_of(ext_superblock(incompat=0x4, magic=0)), "/dev/sdb1")  # not ext: the mount reports that


def test_unreadable_superblock_is_an_error() -> None:
    with pytest.raises(OSError):
        _check_ext_clean(reader_of(b"\0" * 100), "/dev/sdb1")


@pytest.mark.parametrize("fs", ["ext4", "ext3", "ext2"])
def test_dirty_ext_medium_is_not_mounted_and_the_device_is_released(
    tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fs: str
) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags(fs)
    monkeypatch.setattr(devices, "_check_ext_clean", _check_ext_clean)

    @contextlib.contextmanager
    def dirty(path: str):
        yield reader_of(ext_superblock(incompat=0x4))

    monkeypatch.setattr(devices, "_device_reader", dirty)
    with pytest.raises(MountError, match="not unmounted cleanly"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            raise AssertionError("must not get here")
    assert not commands(fake, "mount")
    assert fake.log[-1] == ("BLKROSET", 0)
    assert not (tmp_path / "mnt").exists()


def test_read_error_during_the_check_is_reported_as_unreadable_medium(
    tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("vfat")

    def broken(read):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(devices, "_check_fat_directories", broken)
    with pytest.raises(MountError, match="Cannot read the medium: Input/output error"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass
    assert not commands(fake, "mount")


class Fat32:
    """A FAT32 image built by hand: 512-byte clusters, one FAT, root folder in cluster 2."""

    FAT_START = 32
    FAT_SECTORS = 544
    DATA_START = FAT_START + FAT_SECTORS
    TOTAL = 70000

    def __init__(self) -> None:
        self.image = bytearray(self.TOTAL * 512)
        boot = self.image
        struct.pack_into("<HBHBHHBH", boot, 11, 512, 1, self.FAT_START, 1, 0, 0, 0xF8, 0)
        struct.pack_into("<II", boot, 32, self.TOTAL, self.FAT_SECTORS)
        struct.pack_into("<I", boot, 44, 2)
        self.next_free = 3
        self.fat(2, 0x0FFFFFFF)

    def fat(self, cluster: int, value: int) -> None:
        struct.pack_into("<I", self.image, self.FAT_START * 512 + cluster * 4, value)

    def offset(self, cluster: int) -> int:
        return (self.DATA_START + cluster - 2) * 512

    @staticmethod
    def entry(name: bytes, attr: int, cluster: int = 0) -> bytes:
        raw = bytearray(32)
        raw[:11] = name.ljust(11)
        raw[11] = attr
        struct.pack_into("<H", raw, 20, cluster >> 16)
        struct.pack_into("<H", raw, 26, cluster & 0xFFFF)
        return bytes(raw)

    def folder(self, cluster: int, entries: list[bytes], *, chain_to: int | None = None) -> None:
        """Writes the entries into one cluster. An end marker follows unless chain_to continues the folder."""
        if chain_to is not None:  # a folder only continues in the next cluster once this one is full
            entries = entries + [self.entry(b"PAD", 0x20)] * (16 - len(entries))
        data = b"".join(entries)
        self.image[self.offset(cluster) : self.offset(cluster) + len(data)] = data
        self.fat(cluster, chain_to if chain_to is not None else 0x0FFFFFFF)

    def reads(self) -> tuple[list[tuple[int, int]], object]:
        seen: list[tuple[int, int]] = []

        def read(offset: int, length: int) -> bytes:
            seen.append((offset, length))
            return bytes(self.image[offset : offset + length])

        return seen, read


DOT = [Fat32.entry(b".", 0x10, 3), Fat32.entry(b"..", 0x10, 0)]


def flaky(fat: Fat32, bad_cluster: int, *, short: bool = False):
    start = fat.offset(bad_cluster)

    def read(offset: int, length: int) -> bytes:
        if offset < start + 512 and start < offset + length:
            if short:
                return bytes(fat.image[offset:start]) if offset < start else b""
            raise OSError(errno.EIO, "Input/output error")
        return bytes(fat.image[offset : offset + length])

    return read


def tree_with_two_levels() -> Fat32:
    """Root: DCIM (2 clusters: 3, then 5) with 100TEST (4, then 7) and 200TEST (6)."""
    fat = Fat32()
    fat.folder(2, [Fat32.entry(b"DCIM", 0x10, 3), Fat32.entry(b"LABEL", 0x08), Fat32.entry(b"LFN", 0x0F), Fat32.entry(b"A   TXT", 0x20)])
    fat.folder(3, DOT + [Fat32.entry(b"100TEST", 0x10, 4)], chain_to=5)
    fat.folder(5, [Fat32.entry(b"200TEST", 0x10, 6)])
    fat.folder(4, [Fat32.entry(b"IMG_0001JPG", 0x20)], chain_to=7)
    fat.folder(7, [Fat32.entry(b"IMG_0002JPG", 0x20)])
    fat.folder(6, [Fat32.entry(b"IMG_0003JPG", 0x20)])
    return fat


def test_fat_walk_reads_every_folder_cluster_and_accepts_a_good_image() -> None:
    fat = tree_with_two_levels()
    seen, read = fat.reads()
    _check_fat_directories(read)
    wanted = {fat.offset(c) for c in (2, 3, 4, 5, 6, 7)}
    assert wanted <= {offset for offset, _ in seen}


@pytest.mark.parametrize("cluster", [2, 3, 4, 5, 6, 7], ids=["root", "first", "nested", "second-of-two", "other-branch", "second-nested"])
@pytest.mark.parametrize("short", [False, True], ids=["eio", "short-read"])
def test_unreadable_sector_in_any_folder_is_an_error(cluster: int, short: bool) -> None:
    fat = tree_with_two_levels()
    with pytest.raises(OSError):
        _check_fat_directories(flaky(fat, cluster, short=short))


def test_unreadable_fat_sector_of_a_folder_chain_is_an_error() -> None:
    fat = tree_with_two_levels()
    bad = fat.FAT_START * 512  # entries of clusters 0 to 127

    def read(offset: int, length: int) -> bytes:
        if offset < bad + 512 and bad < offset + length:
            raise OSError(errno.EIO, "Input/output error")
        return bytes(fat.image[offset : offset + length])

    with pytest.raises(OSError):
        _check_fat_directories(read)


def test_deleted_folders_and_space_after_the_end_marker_are_not_read() -> None:
    fat = tree_with_two_levels()
    deleted = bytearray(Fat32.entry(b"GONE", 0x10, 8))
    deleted[0] = 0xE5
    fat.folder(2, [Fat32.entry(b"DCIM", 0x10, 3), bytes(deleted)])
    # Cluster 5 follows cluster 3 in the chain but only after the end marker of cluster 3.
    fat.folder(3, DOT + [Fat32.entry(b"100TEST", 0x10, 4), bytes(32)] + [Fat32.entry(b"PAD", 0x20)] * 12)
    fat.fat(3, 5)
    seen, read = fat.reads()
    _check_fat_directories(read)
    offsets = {offset for offset, _ in seen}
    assert fat.offset(8) not in offsets and fat.offset(5) not in offsets
    _check_fat_directories(flaky(fat, 8))
    _check_fat_directories(flaky(fat, 5))


def test_folder_that_points_back_to_its_parent_does_not_loop() -> None:
    fat = tree_with_two_levels()
    fat.folder(6, [Fat32.entry(b"BACK", 0x10, 3)])
    _check_fat_directories(fat.reads()[1])


@pytest.mark.parametrize("value", [0, 1, 0x0FFFFFF7, 0x0FFFFFFF + 0 - 0x10000000 + 69500], ids=["free", "reserved", "bad", "beyond-end"])
def test_invalid_cluster_chain_is_a_damage_error(value: int) -> None:
    fat = tree_with_two_levels()
    fat.fat(3, value & 0x0FFFFFFF)
    with pytest.raises(MountError, match="damaged"):
        _check_fat_directories(fat.reads()[1])


def test_chain_that_loops_on_itself_is_a_damage_error() -> None:
    fat = tree_with_two_levels()
    fat.folder(3, DOT + [Fat32.entry(b"100TEST", 0x10, 4)], chain_to=5)
    fat.folder(5, [], chain_to=3)
    with pytest.raises(MountError, match="damaged"):
        _check_fat_directories(fat.reads()[1])


def test_nonsense_boot_sector_is_a_damage_error() -> None:
    with pytest.raises(MountError, match="damaged"):
        _check_fat_directories(reader_of(bytes(4096)))


class SmallFat32(Fat32):
    """A FAT32 image with fewer than 65525 clusters, which the cluster count alone would call FAT16."""

    FAT_SECTORS = 80
    DATA_START = Fat32.FAT_START + FAT_SECTORS
    TOTAL = 10000


def test_small_fat32_is_read_as_fat32_and_its_folders_are_checked() -> None:
    fat = SmallFat32()
    fat.folder(2, [Fat32.entry(b"DCIM", 0x10, 3)])
    fat.folder(3, DOT + [Fat32.entry(b"IMG_0001JPG", 0x20)])
    seen, read = fat.reads()
    _check_fat_directories(read)
    assert {fat.offset(2), fat.offset(3)} <= {offset for offset, _ in seen}
    for cluster in (2, 3):
        with pytest.raises(OSError):
            _check_fat_directories(flaky(fat, cluster))


def test_fat16_without_a_root_folder_is_a_damage_error() -> None:
    fat = SmallFat32()
    struct.pack_into("<H", fat.image, 22, 80)  # a 16-bit FAT length makes it FAT16, with root_entries 0
    struct.pack_into("<I", fat.image, 36, 0)
    with pytest.raises(MountError, match="root folder"):
        _check_fat_directories(fat.reads()[1])


# --- partitions that are left alone ------------------------------------------------------


def test_other_partitions_with_a_file_system_are_reported_not_hidden(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", partitions=((1, 100, None), (2, 80_000_000, None), (3, 10, None), (4, 10, None), (5, 10, None)))
    d = tree.paths.dev
    fake.blkid[f"{d}/sdb1"] = tags("vfat")
    fake.blkid[f"{d}/sdb2"] = tags("exfat")
    fake.blkid[f"{d}/sdb3"] = tags("crypto_LUKS")
    fake.blkid[f"{d}/sdb4"] = tags(None, part_type=EFI)  # the EFI partition is not data
    fake.blkid[f"{d}/sdb5"] = tags(None)  # nothing on it
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.partition.name == "sdb1"
        assert m.skipped == (
            "Partition 2 (exfat, 41.0 GB) was not imported.",
            "Partition 3 (crypto_LUKS, 5.1 KB) was not imported.",
        )


def test_an_unsupported_partition_in_front_of_the_imported_one_is_reported(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", partitions=((1, 80_000_000, None), (2, 100, None)))
    d = tree.paths.dev
    fake.blkid[f"{d}/sdb1"] = tags("minix")
    fake.blkid[f"{d}/sdb2"] = tags("exfat")
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.partition.name == "sdb2"
        assert m.skipped == ("Partition 1 (minix, 41.0 GB) was not imported.",)


def test_single_partition_has_nothing_skipped(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")) as m:
        assert m.skipped == ()


# --- a mount that outlives its timeout ----------------------------------------------------


def test_mount_that_finishes_after_the_timeout_is_unmounted(tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    fake.mount_hangs = True
    # The kernel completed the mount after the tool was killed.
    monkeypatch.setattr(devices.os.path, "ismount", lambda p: not commands(fake, "umount"))
    with pytest.raises(MountError, match="did not answer in time"):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            raise AssertionError("must not get here")
    assert len(commands(fake, "umount")) == 1
    assert fake.log[-1] == ("BLKROSET", 0)
    assert list((tmp_path / "mnt").iterdir()) == []


def test_stuck_mount_keeps_the_device_read_only_when_it_cannot_be_detached(
    tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    fake.mount_hangs = True
    fake.umount_rc = 32
    fake.lazy_rc = 32
    monkeypatch.setattr(devices.os.path, "ismount", lambda p: True)
    with pytest.raises(MountError):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass
    assert ("BLKROSET", 0) not in fake.log


def test_ntfs_does_not_try_the_second_driver_while_the_first_is_mounted(
    tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("ntfs")
    fake.mount_hangs = True
    monkeypatch.setattr(devices.os.path, "ismount", lambda p: not commands(fake, "umount"))
    with pytest.raises(MountError):
        with mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
            pass
    assert [c[3] for c in commands(fake, "mount")] == ["ntfs3", "ntfs"]
    first_umount = next(i for i, e in enumerate(fake.log) if e[:2] == ("run", "umount"))
    second_mount = [i for i, e in enumerate(fake.log) if e[:2] == ("run", "mount")][1]
    assert first_umount < second_mount


# --- the read-only flag across a crash ----------------------------------------------------


def state_mounter(tree: Tree, tmp_path: Path) -> Mounter:
    return Mounter(tree.paths, base=str(tmp_path / "mnt"), state_file=str(tmp_path / "ro-flags.json"))


def test_flag_is_recorded_while_mounted_and_forgotten_after(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", diskseq=11)
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    m = state_mounter(tree, tmp_path)
    with m.mounted(disk_of(tree, "sdb")):
        recorded = json.loads((tmp_path / "ro-flags.json").read_text())
        assert recorded == [{"disk": "sdb", "diskseq": 11, "partition": f"{tree.paths.dev}/sdb"}]
    assert json.loads((tmp_path / "ro-flags.json").read_text()) == []


def test_write_protected_medium_is_never_recorded(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb")
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    fake.ro_state = 1
    with state_mounter(tree, tmp_path).mounted(disk_of(tree, "sdb")):
        assert json.loads((tmp_path / "ro-flags.json").read_text()) == []


def test_flag_left_by_a_killed_process_is_cleared_at_start(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    tree.add_disk("sdb", diskseq=11)
    fake.blkid[f"{tree.paths.dev}/sdb"] = tags("exfat")
    disk = disk_of(tree, "sdb")
    first = state_mounter(tree, tmp_path)
    first._remember(disk, disk.partitions[0] if disk.partitions else devices.Partition("sdb", disk.path, None, disk.size))
    fake.ro_state = 1  # what a SIGKILL left behind
    state_mounter(tree, tmp_path).restore_read_only()
    assert fake.ro_state == 0
    assert json.loads((tmp_path / "ro-flags.json").read_text()) == []


def test_flag_of_a_different_medium_or_a_busy_one_is_left_alone(tree: Tree, fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb", diskseq=11)
    disk = disk_of(tree, "sdb")
    partition = devices.Partition("sdb", disk.path, None, disk.size)
    state_mounter(tree, tmp_path)._remember(disk, partition)
    tree.set_diskseq("sdb", 12)  # another medium now, with its own flag
    fake.ro_state = 1
    state_mounter(tree, tmp_path).restore_read_only()
    assert fake.ro_state == 1

    tree.set_diskseq("sdb", 11)
    state_mounter(tree, tmp_path)._remember(disk, partition)
    real_open = os.open

    def busy(path, flags, *a, **kw):
        if flags & os.O_EXCL:
            raise OSError(errno.EBUSY, "Device or resource busy")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(devices.os, "open", busy)
    state_mounter(tree, tmp_path).restore_read_only()
    assert fake.ro_state == 1  # the host uses it now


def test_restore_without_a_state_file_or_with_garbage_does_nothing(tree: Tree, fake: Fake, tmp_path: Path) -> None:
    Mounter(tree.paths, base=str(tmp_path / "mnt")).restore_read_only()
    (tmp_path / "ro-flags.json").write_text("{not json")
    state_mounter(tree, tmp_path).restore_read_only()
    assert fake.log == []



# --- parsing helpers ------------------------------------------------------------------


def test_decode_udev_handles_utf8_and_stray_text() -> None:
    assert devices._decode_udev("a\\x20b") == "a b"
    assert devices._decode_udev("caf\\xc3\\xa9") == "café"
    assert devices._decode_udev("bad\\xff") == "bad�"
    assert devices._decode_udev("plain\\x") == "plain\\x"


# --- Watcher -------------------------------------------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.inserted: list[Disk] = []
        self.removed: list[Disk] = []

    def insert(self, disk: Disk) -> None:
        self.inserted.append(disk)

    def remove(self, disk: Disk) -> None:
        self.removed.append(disk)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def config(*rules: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(source=SimpleNamespace(allow=tuple(rules)))


def make_watcher(tree: Tree, rec: Recorder, rules: list, interval: float = 0.05):
    clock = Clock()
    allow = list(rules)
    w = Watcher(tree.paths, lambda: config(*allow), rec.insert, rec.remove, interval=interval)
    w._now = clock
    return w, clock, allow


def test_insert_fires_once_after_the_settle_time(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")], interval=2.0)
    tree.add_disk("sdb")
    w._tick()
    assert rec.inserted == []  # first seen
    clock.t += 0.4
    w._tick()
    assert rec.inserted == []
    clock.t += 0.7
    w._tick()
    assert [d.name for d in rec.inserted] == ["sdb"]
    for _ in range(5):
        clock.t += 2
        w._tick()
    assert len(rec.inserted) == 1


def test_a_disk_the_host_uses_is_asked_about_again_without_a_traceback(tree: Tree, caplog: pytest.LogCaptureFixture) -> None:
    busy = {"now": True}
    calls: list[str] = []

    def insert(disk: Disk) -> None:
        calls.append(disk.name)
        if busy["now"]:
            raise devices.HostInUse(disk.path)

    w, clock, _ = make_watcher(tree, Recorder(), [rule(bus="usb")], interval=2.0)
    w._on_insert = insert
    tree.add_disk("sdb")
    with caplog.at_level(logging.DEBUG, logger="ingest.devices"):
        for _ in range(4):
            w._tick()
            clock.t += 2
    assert len(calls) >= 2  # retried on later ticks
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    busy["now"] = False
    for _ in range(3):
        w._tick()
        clock.t += 2
    before = len(calls)
    for _ in range(3):
        w._tick()
        clock.t += 2
    assert len(calls) == before  # taken on, so not asked again


def test_a_medium_that_is_gone_before_the_settle_time_never_fires(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")], interval=2.0)
    tree.add_disk("sdb")
    w._tick()
    tree.remove("sdb")
    clock.t += 0.5
    w._tick()
    tree.add_disk("sdb")
    clock.t += 0.7  # 1.2 s after the first sighting, but the sighting was interrupted
    w._tick()
    assert rec.inserted == []
    assert rec.removed == []


def test_disk_that_is_not_allowed_is_ignored_but_shown_in_the_snapshot(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="mmc")])
    tree.add_disk("sdb")
    w._tick()
    clock.t += 5
    w._tick()
    assert rec.inserted == []
    assert [d.name for d in w.snapshot()] == ["sdb"]


def test_media_present_at_start_count_as_new(tree: Tree) -> None:
    tree.add_disk("sdb")
    tree.add_disk("mmcblk0", devpath=SD_PATH)
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(path=f"{tree.paths.dev}/*")])
    w._tick()
    clock.t += 5
    w._tick()
    assert sorted(d.name for d in rec.inserted) == ["mmcblk0", "sdb"]


def test_removal_fires_once_and_reinsert_of_a_new_medium_fires_again(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")])
    tree.add_disk("sdb", diskseq=1)
    for _ in range(2):
        w._tick()
        clock.t += 2
    assert len(rec.inserted) == 1
    tree.set_size("sdb", 0)  # card pulled, reader stays
    w._tick()
    w._tick()
    assert [d.name for d in rec.removed] == ["sdb"]
    assert rec.removed[0].identity == rec.inserted[0].identity
    tree.set_size("sdb", 2048)
    tree.set_diskseq("sdb", 2)
    for _ in range(2):
        w._tick()
        clock.t += 2
    assert len(rec.inserted) == 2 and rec.inserted[1].diskseq == 2


def test_card_swapped_between_two_polls_removes_the_old_and_inserts_the_new(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")])
    tree.add_disk("sdb", diskseq=1)
    for _ in range(2):
        w._tick()
        clock.t += 2
    tree.set_diskseq("sdb", 2)  # same name and size, new diskseq
    for _ in range(2):
        w._tick()
        clock.t += 2
    assert [d.diskseq for d in rec.removed] == [1]
    assert [d.diskseq for d in rec.inserted] == [1, 2]


def test_size_change_alone_is_a_new_medium(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")])
    tree.add_disk("sdb")
    for _ in range(2):
        w._tick()
        clock.t += 2
    tree.set_size("sdb", 4096)
    for _ in range(2):
        w._tick()
        clock.t += 2
    assert len(rec.removed) == 1 and len(rec.inserted) == 2


def test_leaving_the_allow_list_is_not_a_removal_and_coming_back_inserts_again(tree: Tree) -> None:
    rec = Recorder()
    w, clock, allow = make_watcher(tree, rec, [rule(bus="usb")])
    tree.add_disk("sdb")
    for _ in range(2):
        w._tick()
        clock.t += 2
    allow.clear()
    for _ in range(2):
        w._tick()
        clock.t += 2
    assert rec.removed == []  # a running import must not be aborted by a settings change
    allow.append(rule(bus="usb"))
    for _ in range(3):
        w._tick()
        clock.t += 2
    assert len(rec.inserted) == 2 and rec.inserted[0].identity == rec.inserted[1].identity


def test_removal_is_only_reported_for_media_that_were_inserted(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")], interval=2.0)
    tree.add_disk("sdb")
    w._tick()
    tree.remove("sdb")
    clock.t += 5
    w._tick()
    assert rec.removed == []


def test_snapshot_follows_the_current_state(tree: Tree) -> None:
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")])
    tree.add_disk("sdb")
    w._tick()
    assert [d.name for d in w.snapshot()] == ["sdb"]
    tree.remove("sdb")
    w._tick()
    assert w.snapshot() == []


def test_readers_are_probed_each_tick_even_without_a_medium(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    probed: list[str] = []
    monkeypatch.setattr(devices, "probe_medium", lambda paths, name: probed.append(name))
    tree.add_disk("sdb", sectors=0, removable=True)  # allowed reader, empty
    tree.add_disk("sdc", removable=True, udev={"ID_SERIAL_SHORT": "other"})  # removable, not allowed
    tree.add_disk("sdd", removable=False)  # allowed by path, but not removable
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(path=f"{tree.paths.dev}/sdb"), rule(path=f"{tree.paths.dev}/sdd"), rule(serial="x")])
    w._tick()
    w._tick()
    assert probed == ["sdb", "sdb"]


def test_a_card_put_into_a_connected_reader_is_seen_after_the_probe(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    tree.add_disk("sdb", sectors=0)

    def probe(paths: HostPaths, name: str) -> None:
        # the kernel only learns about the new medium when the device is opened
        tree.set_size(name, 2048)

    monkeypatch.setattr(devices, "probe_medium", probe)
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")])
    w._tick()
    clock.t += 2
    w._tick()
    assert [d.name for d in rec.inserted] == ["sdb"]


def test_no_probe_without_allow_rules(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    probed: list[str] = []
    monkeypatch.setattr(devices, "probe_medium", lambda paths, name: probed.append(name))
    tree.add_disk("sdb")
    w, _, _ = make_watcher(tree, Recorder(), [])
    w._tick()
    assert probed == []


def test_failing_callbacks_do_not_stop_other_disks(tree: Tree, caplog: pytest.LogCaptureFixture) -> None:
    tree.add_disk("sdb")
    tree.add_disk("sdc")
    seen: list[str] = []

    def insert(disk: Disk) -> None:
        seen.append(disk.name)
        raise RuntimeError("boom")

    w = Watcher(tree.paths, lambda: config(rule(bus="usb")), insert, lambda d: None, interval=0.05)
    clock = Clock()
    w._now = clock
    with caplog.at_level(logging.ERROR, logger="ingest.devices"):
        w._tick()
        clock.t += 2
        w._tick()
    assert seen == ["sdb", "sdc"]  # one failure does not keep the other disk waiting
    assert len([r for r in caplog.records if "callback failed" in r.message]) == 2


def test_insert_that_raised_is_tried_again_and_logged_once(tree: Tree, caplog: pytest.LogCaptureFixture) -> None:
    tree.add_disk("sdb")
    calls: list[str] = []
    broken = [True]

    def insert(disk: Disk) -> None:
        calls.append(disk.name)
        if broken[0]:
            raise RuntimeError("history is read-only")

    rec = Recorder()
    w = Watcher(tree.paths, lambda: config(rule(bus="usb")), insert, rec.remove, interval=0.05)
    clock = Clock()
    w._now = clock
    with caplog.at_level(logging.ERROR, logger="ingest.devices"):
        for _ in range(6):
            w._tick()
            clock.t += 2
        assert len(calls) >= 3 and len([r for r in caplog.records if "callback failed" in r.message]) == 1
        broken[0] = False
        for _ in range(3):
            w._tick()
            clock.t += 2
    done = len(calls)
    for _ in range(4):
        w._tick()
        clock.t += 2
    assert len(calls) == done  # taken on, so not called again
    tree.remove("sdb")
    w._tick()
    assert [d.name for d in rec.removed] == ["sdb"]


def wait_for(condition, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def test_thread_detects_insert_and_removal_by_polling(tree: Tree) -> None:
    rec = Recorder()
    w = Watcher(tree.paths, lambda: config(rule(bus="usb")), rec.insert, rec.remove, interval=0.05)
    w.start()
    try:
        tree.add_disk("sdb")
        assert wait_for(lambda: len(rec.inserted) == 1)
        tree.set_size("sdb", 0)
        assert wait_for(lambda: len(rec.removed) == 1)
        time.sleep(0.3)
        assert len(rec.inserted) == 1 and len(rec.removed) == 1
    finally:
        w.stop()
        w.join(2)
    assert not w.is_alive()


def test_thread_survives_a_tick_that_raises(tree: Tree, caplog: pytest.LogCaptureFixture) -> None:
    rec = Recorder()
    calls = {"n": 0}

    def get_config():
        calls["n"] += 1
        if calls["n"] <= 3:
            raise RuntimeError("config store broke")
        return config(rule(bus="usb"))

    tree.add_disk("sdb")
    w = Watcher(tree.paths, get_config, rec.insert, rec.remove, interval=0.02)
    with caplog.at_level(logging.ERROR, logger="ingest.devices"):
        w.start()
        try:
            assert wait_for(lambda: len(rec.inserted) == 1)
            assert w.is_alive()
        finally:
            w.stop()
            w.join(2)
    assert sum("device scan failed" in r.message for r in caplog.records) == 3


def test_stop_returns_promptly_even_with_a_long_interval(tree: Tree) -> None:
    w = Watcher(tree.paths, lambda: config(), lambda d: None, lambda d: None, interval=60)
    w.start()
    time.sleep(0.1)
    started = time.monotonic()
    w.stop()
    w.join(2)
    assert not w.is_alive()
    assert time.monotonic() - started < 1.5


class CountingScan:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        real = devices.scan_disks

        def counting(paths: HostPaths) -> list[Disk]:
            self.count += 1
            return real(paths)

        monkeypatch.setattr(devices, "scan_disks", counting)


def uevent(subsystem: str = "block") -> bytes:
    return f"add@/devices/virtual/block/x\0ACTION=add\0DEVPATH=/devices/virtual/block/x\0SUBSYSTEM={subsystem}\0SEQNUM=1\0".encode()


@pytest.fixture
def uevent_pair(monkeypatch: pytest.MonkeyPatch):
    kernel, ours = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    monkeypatch.setattr(devices, "_open_uevent_socket", lambda: ours)
    yield kernel
    kernel.close()


def test_kernel_event_wakes_the_scanner_before_the_next_poll(tree: Tree, uevent_pair, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(devices, "EVENT_DEBOUNCE", 0.05)
    monkeypatch.setattr(devices, "SETTLE_SECONDS", 0.1)
    rec = Recorder()
    scans = CountingScan(monkeypatch)
    w = Watcher(tree.paths, lambda: config(rule(bus="usb")), rec.insert, rec.remove, interval=30)
    w.start()
    try:
        assert wait_for(lambda: scans.count >= 1)
        tree.add_disk("sdb")  # appears with no poll due for 30 s
        uevent_pair.send(uevent())
        assert wait_for(lambda: len(rec.inserted) == 1, timeout=3)
    finally:
        w.stop()
        w.join(2)


def test_events_of_other_subsystems_do_not_wake_the_scanner(tree: Tree, uevent_pair, monkeypatch: pytest.MonkeyPatch) -> None:
    scans = CountingScan(monkeypatch)
    w = Watcher(tree.paths, lambda: config(), lambda d: None, lambda d: None, interval=30)
    w.start()
    try:
        assert wait_for(lambda: scans.count == 1)
        for _ in range(20):
            uevent_pair.send(uevent("net"))
        time.sleep(1.0)
        assert scans.count == 1
    finally:
        w.stop()
        w.join(2)


def test_flood_of_events_does_not_busy_loop_the_scanner(tree: Tree, uevent_pair, monkeypatch: pytest.MonkeyPatch) -> None:
    scans = CountingScan(monkeypatch)
    w = Watcher(tree.paths, lambda: config(), lambda d: None, lambda d: None, interval=30)
    w.start()
    try:
        assert wait_for(lambda: scans.count == 1)
        start = time.monotonic()
        sent = 0
        while time.monotonic() - start < 2.0:
            uevent_pair.send(uevent())
            sent += 1
        time.sleep(0.3)
        elapsed = time.monotonic() - start
        assert sent > 1000  # a real flood
        assert scans.count >= 2  # it did wake the scanner
        assert scans.count - 1 <= elapsed / devices.EVENT_DEBOUNCE + 1  # but at most one scan per debounce period
    finally:
        w.stop()
        w.join(2)


def test_listener_survives_socket_overflow_and_closing(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    scans = CountingScan(monkeypatch)
    monkeypatch.setattr(devices, "EVENT_DEBOUNCE", 0.05)

    class Flaky:
        def __init__(self) -> None:
            self.calls = 0
            self.closed = False

        def settimeout(self, t: float) -> None:
            pass

        def recv(self, n: int) -> bytes:
            self.calls += 1
            if self.calls == 1:
                raise OSError(errno.ENOBUFS, "No buffer space available")
            if self.calls == 2:
                raise OSError(errno.EBADF, "closed")
            raise AssertionError("listener kept reading after an error")

        def close(self) -> None:
            self.closed = True

    flaky = Flaky()
    monkeypatch.setattr(devices, "_open_uevent_socket", lambda: flaky)
    w = Watcher(tree.paths, lambda: config(), lambda d: None, lambda d: None, interval=0.1)
    w.start()
    try:
        assert wait_for(lambda: flaky.calls == 2)
        n = scans.count
        assert wait_for(lambda: scans.count > n + 2)  # polling goes on
    finally:
        w.stop()
        w.join(2)
    assert flaky.closed


def test_uevent_socket_failure_falls_back_to_polling_silently(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.undo()  # the autouse fixture replaced the function under test

    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(devices.socket, "socket", refuse)
    with caplog.at_level(logging.DEBUG, logger="ingest.devices"):
        assert devices._open_uevent_socket() is None
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


def test_watcher_polls_when_there_is_no_uevent_socket(tree: Tree) -> None:
    rec = Recorder()
    w = Watcher(tree.paths, lambda: config(rule(bus="usb")), rec.insert, rec.remove, interval=0.05)
    tree.add_disk("sdb")
    w.start()
    try:
        assert wait_for(lambda: len(rec.inserted) == 1)
    finally:
        w.stop()
        w.join(2)


def test_snapshot_is_a_copy(tree: Tree) -> None:
    tree.add_disk("sdb")
    w, _, _ = make_watcher(tree, Recorder(), [])
    w._tick()
    snap = w.snapshot()
    snap.clear()
    assert len(w.snapshot()) == 1


def test_threads_do_not_leak(tree: Tree) -> None:
    before = threading.active_count()
    for _ in range(3):
        w = Watcher(tree.paths, lambda: config(), lambda d: None, lambda d: None, interval=0.02)
        w.start()
        w.stop()
        w.join(2)
    assert wait_for(lambda: threading.active_count() <= before)


def test_scan_age_grows_while_a_scan_hangs_and_resets_when_one_ends(tree: Tree, monkeypatch: pytest.MonkeyPatch) -> None:
    """The snapshot of a scan that hangs stays as it was. The age is the only sign of it."""
    rec = Recorder()
    w, clock, _ = make_watcher(tree, rec, [rule(bus="usb")], interval=2.0)
    tree.add_disk("sdb")
    w._tick()
    assert w.scan_age() == 0
    assert [d.name for d in w.snapshot()] == ["sdb"]
    clock.t += 5
    assert w.scan_age() == 5

    gate, entered = threading.Event(), threading.Event()
    real = devices.scan_disks

    def hanging(paths):
        entered.set()
        gate.wait(10)
        return real(paths)

    monkeypatch.setattr(devices, "scan_disks", hanging)
    hung = threading.Thread(target=w._tick, daemon=True)
    hung.start()
    try:
        assert entered.wait(5)
        clock.t += 30
        assert [d.name for d in w.snapshot()] == ["sdb"]  # still the old list
        assert w.scan_age() == 35
    finally:
        gate.set()
        hung.join(5)
    assert w.scan_age() == 0
