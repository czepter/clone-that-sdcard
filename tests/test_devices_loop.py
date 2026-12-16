"""Real mounts on loop devices. Skipped unless INGEST_LOOP_TESTS=1.

Run in a privileged container that sees the host's /dev and /sys, for example:

    docker run --rm --privileged -v /dev:/dev -e INGEST_LOOP_TESTS=1 \\
        -v "$PWD":/src ingest-dev python -m pytest -q -p no:cacheprovider tests/test_devices_loop.py

Only /dev/loop40 and /dev/loop41 are used. They are detached after every test.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import random
import stat
import struct
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from ingest import devices
from ingest.devices import HostPaths, Mounter, MountError, Watcher, scan_disks
from ingest.models import Disk

pytestmark = pytest.mark.skipif(os.environ.get("INGEST_LOOP_TESTS") != "1", reason="set INGEST_LOOP_TESTS=1 (needs a privileged container)")

MIB = 1024 * 1024
LOOP_MINORS = (40, 41)
PHOTO = random.Random(7).randbytes(150_000)
GPT_EFI = "U"
GPT_DATA = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"


def sh(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise AssertionError(f"{args} failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def blk_read_only(dev: str) -> int:
    fd = os.open(dev, os.O_RDONLY)
    try:
        return struct.unpack("i", fcntl.ioctl(fd, devices.BLKROGET, b"\0\0\0\0"))[0]
    finally:
        os.close(fd)


def set_read_write(dev: str) -> None:
    fd = os.open(dev, os.O_RDONLY)
    try:
        fcntl.ioctl(fd, devices.BLKROSET, struct.pack("i", 0))
    finally:
        os.close(fd)


def mount_entries() -> list[tuple[str, str, set[str]]]:
    """(mount point, source, options) for every mount, per-mount and per-file-system options merged."""
    entries = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ")
        fields = left.split()
        fs_fields = right.split()
        options = set(fields[5].split(",")) | set(fs_fields[2].split(","))
        entries.append((fields[4], fs_fields[1], options))
    return entries


def mount_options(path: Path) -> set[str] | None:
    for point, _, options in reversed(mount_entries()):
        if point == str(path):
            return options
    return None


@pytest.fixture(scope="module", autouse=True)
def loop_nodes() -> Iterator[None]:
    if os.geteuid() != 0 or not os.path.exists("/dev/loop-control"):
        pytest.skip("needs root and /dev/loop-control")
    created = []
    for minor in LOOP_MINORS:
        node = f"/dev/loop{minor}"
        if not os.path.exists(node):
            os.mknod(node, stat.S_IFBLK | 0o660, os.makedev(7, minor))
            created.append(node)
    attached = sh("losetup", "-a")
    for minor in LOOP_MINORS:
        assert f"/dev/loop{minor}:" not in attached, f"/dev/loop{minor} is already in use"
    yield
    for node in created:
        # the kernel may have removed the node already
        if os.path.exists(node):
            os.unlink(node)


@pytest.fixture
def loops(tmp_path: Path) -> Iterator[Callable[..., str]]:
    used: list[str] = []

    def attach(image: Path, minor: int, partitions: bool = False) -> str:
        dev = f"/dev/loop{minor}"
        used.append(dev)
        sh("losetup", *(["-P"] if partitions else []), dev, str(image))
        # The kernel keeps BLKROSET on a loop device across detach and attach.
        set_read_write(dev)
        return dev

    yield attach
    for dev in used:
        for point, source, _ in reversed(mount_entries()):
            if source.startswith(dev):
                subprocess.run(["umount", "-l", point], capture_output=True, check=False)
        subprocess.run(["losetup", "-d", dev], capture_output=True, check=False)


def new_image(path: Path, size_mib: int = 16) -> Path:
    with path.open("wb") as f:
        f.truncate(size_mib * MIB)
    return path


MKFS = {
    "exfat": lambda img: sh("mkfs.exfat", "-L", "TEST CARD", str(img)),
    "vfat": lambda img: sh("mkfs.vfat", "-n", "TEST CARD", str(img)),
    "ntfs": lambda img: sh("mkfs.ntfs", "-F", "-Q", "-L", "TEST CARD", str(img)),
    "ext4": lambda img: sh("mkfs.ext4", "-q", "-b", "1024", "-L", "TEST CARD", str(img)),
}


def mkfs(fs: str, target: Path | str) -> None:
    MKFS[fs](target)


def populate(dev: str, fs: str, work: Path, *, options: str = "rw") -> None:
    point = work / "populate"
    point.mkdir(exist_ok=True)
    sh("mount", "-t", "ntfs3" if fs == "ntfs" else fs, "-o", options, dev, str(point))
    try:
        (point / "DCIM" / "100TEST").mkdir(parents=True)
        (point / "DCIM" / "100TEST" / "IMG_0001.JPG").write_bytes(PHOTO)
        sh("sync")
    finally:
        sh("umount", str(point))


def real_disk(name: str) -> Disk:
    (disk,) = [d for d in scan_disks(HostPaths()) if d.name == name]
    return disk


def mounter(tmp_path: Path) -> Mounter:
    return Mounter(HostPaths(), base=str(tmp_path / "mnt"))


def no_mountpoints_left(tmp_path: Path) -> bool:
    base = tmp_path / "mnt"
    return not base.exists() or list(base.iterdir()) == []


@pytest.mark.parametrize("fs", ["exfat", "vfat", "ntfs", "ext4"])
def test_file_system_mounts_read_only_and_the_image_is_untouched(fs: str, tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "card.img")
    mkfs(fs, image)
    dev = loops(image, 40)
    populate(dev, fs, tmp_path)
    sh("losetup", "-d", dev)
    before = sha256(image)
    dev = loops(image, 40)
    disk = real_disk("loop40")
    assert disk.bus == "loop" and disk.size == 16 * MIB

    with mounter(tmp_path).mounted(disk) as m:
        assert m.fs_type == fs
        assert m.label == "TEST CARD"
        assert m.partition.path == dev and m.partition.number is None
        assert (m.path / "DCIM" / "100TEST" / "IMG_0001.JPG").read_bytes() == PHOTO
        options = mount_options(m.path)
        assert options is not None and {"ro", "nosuid", "nodev", "noexec"} <= options
        assert "rw" not in options
        with pytest.raises(OSError) as e:
            (m.path / "new.txt").write_text("x")
        assert e.value.errno == errno.EROFS
        assert blk_read_only(dev) == 1
    assert mount_options(m.path) is None
    assert blk_read_only(dev) == 0
    assert not m.path.exists() and no_mountpoints_left(tmp_path)
    sh("losetup", "-d", dev)
    assert sha256(image) == before


def make_dirty_ext4(work: Path, loops) -> Path:
    """A copy of an ext4 image taken while it was mounted, as after a power loss."""
    image = new_image(work / "live.img")
    mkfs("ext4", image)
    dev = loops(image, 40)
    point = work / "live"
    point.mkdir()
    # data=journal and a long commit interval keep new data in the journal, not at its final place
    sh("mount", "-o", "commit=3600,data=journal", dev, str(point))
    try:
        (point / "DCIM").mkdir()
        (point / "DCIM" / "IMG_0001.JPG").write_bytes(PHOTO)
        sh("sync")
        dirty = work / "dirty.img"
        dirty.write_bytes(image.read_bytes())
    finally:
        sh("umount", str(point))
        sh("losetup", "-d", dev)
    return dirty


def needs_recovery(image: Path) -> bool:
    with image.open("rb") as f:
        f.seek(1024 + 0x60)
        (incompat,) = struct.unpack("<I", f.read(4))
    return bool(incompat & 0x4)


def test_ext4_with_dirty_journal_is_not_replayed(tmp_path: Path, loops) -> None:
    dirty = make_dirty_ext4(tmp_path, loops)
    assert needs_recovery(dirty)
    before = sha256(dirty)

    # Control: an ordinary read-only mount replays the journal and so changes the image.
    control = tmp_path / "control.img"
    control.write_bytes(dirty.read_bytes())
    dev = loops(control, 41)
    point = tmp_path / "control-mount"
    point.mkdir()
    sh("mount", "-o", "ro", dev, str(point))
    sh("umount", str(point))
    sh("losetup", "-d", dev)
    assert sha256(control) != before, "the control mount did not write, so this test proves nothing"

    # With noload the files that exist only in the journal would be missing, so the medium is refused.
    dev = loops(dirty, 40)
    with pytest.raises(MountError, match="not unmounted cleanly"):
        with mounter(tmp_path).mounted(real_disk("loop40")):
            raise AssertionError("must not get here")
    assert not [e for e in mount_entries() if e[1].startswith(dev)]
    assert blk_read_only(dev) == 0
    sh("losetup", "-d", dev)
    assert sha256(dirty) == before
    assert needs_recovery(dirty)


def test_clean_ext4_still_mounts_with_noload(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "clean.img")
    mkfs("ext4", image)
    dev = loops(image, 40)
    populate(dev, "ext4", tmp_path)
    assert not needs_recovery(image)
    with mounter(tmp_path).mounted(real_disk("loop40")) as m:
        assert "noload" in (mount_options(m.path) or set()) or "norecovery" in (mount_options(m.path) or set())
        assert (m.path / "DCIM" / "100TEST" / "IMG_0001.JPG").read_bytes() == PHOTO
    sh("losetup", "-d", dev)


@pytest.mark.parametrize(("bits", "size_mib", "extra"), [("12", 8, []), ("16", 16, []), ("32", 64, ["-s", "1"])])
def test_fat_check_walks_real_images_of_each_width(bits: str, size_mib: int, extra: list[str], tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "fat.img", size_mib)
    sh("mkfs.vfat", "-F", bits, *extra, "-n", "TEST CARD", str(image))
    dev = loops(image, 40)
    point = tmp_path / "fat"
    point.mkdir()
    sh("mount", "-t", "vfat", dev, str(point))
    try:
        deep = point / "DCIM" / "100TEST"
        deep.mkdir(parents=True)
        for i in range(60):  # more than one cluster of directory entries, with long names
            (deep / f"A rather long file name number {i:03d}.JPG").write_bytes(b"x")
        (point / "DCIM" / "101TEST" / "SUB").mkdir(parents=True)
        (point / "DCIM" / "101TEST" / "SUB" / "END.TXT").write_bytes(b"y")
    finally:
        sh("umount", str(point))
        sh("losetup", "-d", dev)

    reads: list[int] = []
    with devices._device_reader(str(image)) as read:
        def traced(offset: int, length: int) -> bytes:
            reads.append(offset)
            return read(offset, length)

        devices._check_fat_directories(traced)
        last = reads[-1]  # the last folder block it needed

        def flaky(offset: int, length: int) -> bytes:
            if offset <= last < offset + length:
                raise OSError(errno.EIO, "Input/output error")
            return read(offset, length)

        with pytest.raises(OSError):
            devices._check_fat_directories(flaky)


def test_small_fat32_is_checked_as_fat32(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "fat.img", 100)
    sh("mkfs.vfat", "-F", "32", "-s", "8", "-n", "TEST CARD", str(image))  # fewer than 65525 clusters
    dev = loops(image, 40)
    point = tmp_path / "fat"
    point.mkdir()
    sh("mount", "-t", "vfat", dev, str(point))
    try:
        (point / "DCIM").mkdir()
        (point / "DCIM" / "IMG_0001.JPG").write_bytes(b"x")
    finally:
        sh("umount", str(point))
        sh("losetup", "-d", dev)
    assert "vfat" in sh("blkid", "-o", "value", "-s", "TYPE", str(image))

    with devices._device_reader(str(image)) as read:
        reads: list[int] = []

        def traced(offset: int, length: int) -> bytes:
            reads.append(offset)
            return read(offset, length)

        devices._check_fat_directories(traced)
        assert len(reads) > 1  # it read the folders, not only the boot sector

        def flaky(offset: int, length: int) -> bytes:
            if offset >= 512:
                raise OSError(errno.EIO, "Input/output error")
            return read(offset, length)

        with pytest.raises(OSError):
            devices._check_fat_directories(flaky)


def test_unsupported_partition_before_the_imported_one_is_reported(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "disk.img", 32)
    script = f"label: gpt\nsize=4MiB, type={GPT_DATA}\ntype={GPT_DATA}\n"
    subprocess.run(["sfdisk", "-q", str(image)], input=script, text=True, check=True, capture_output=True)
    dev = loops(image, 41, partitions=True)
    assert wait_for(lambda: os.path.exists(f"{dev}p2"))
    sh("mkfs.minix", f"{dev}p1")
    mkfs("exfat", f"{dev}p2")
    populate(f"{dev}p2", "exfat", tmp_path)
    with mounter(tmp_path).mounted(real_disk("loop41")) as m:
        assert m.partition.name == "loop41p2"
        assert m.skipped == ("Partition 1 (minix, 4.2 MB) was not imported.",)
    sh("losetup", "-d", dev)


def test_fat_medium_with_a_good_structure_still_mounts(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "fat.img")
    mkfs("vfat", image)
    dev = loops(image, 40)
    populate(dev, "vfat", tmp_path)
    with mounter(tmp_path).mounted(real_disk("loop40")) as m:
        assert (m.path / "DCIM" / "100TEST" / "IMG_0001.JPG").read_bytes() == PHOTO
    sh("losetup", "-d", dev)


def partitioned_image(work: Path, loops, table: str) -> tuple[Path, str]:
    image = new_image(work / "disk.img", 32)
    if table == "gpt":
        script = f"label: gpt\nsize=4MiB, type={GPT_EFI}\ntype={GPT_DATA}\n"
    else:
        script = "label: dos\nsize=4MiB, type=ef\ntype=7\n"
    subprocess.run(["sfdisk", "-q", str(image)], input=script, text=True, check=True, capture_output=True)
    dev = loops(image, 41, partitions=True)
    assert wait_for(lambda: os.path.exists(f"{dev}p2"))
    mkfs("vfat", f"{dev}p1")
    mkfs("exfat", f"{dev}p2")
    first = work / "first"
    first.mkdir()
    sh("mount", f"{dev}p1", str(first))
    (first / "BOOT.TXT").write_text("firmware")
    sh("umount", str(first))
    populate(f"{dev}p2", "exfat", work)
    sh("losetup", "-d", dev)
    return image, dev


@pytest.mark.parametrize("table", ["gpt", "dos"])
def test_partitioned_medium_skips_the_efi_partition(table: str, tmp_path: Path, loops) -> None:
    image, _ = partitioned_image(tmp_path, loops, table)
    before = sha256(image)
    dev = loops(image, 41, partitions=True)
    assert wait_for(lambda: os.path.exists(f"{dev}p2"))
    disk = real_disk("loop41")
    assert [(p.name, p.number) for p in disk.partitions] == [("loop41p1", 1), ("loop41p2", 2)]
    assert disk.partitions[0].size == 4 * MIB

    with mounter(tmp_path).mounted(disk) as m:
        assert m.partition.name == "loop41p2"
        assert m.fs_type == "exfat" and m.label == "TEST CARD"
        assert sorted(os.listdir(m.path)) == ["DCIM"]  # not the EFI partition's BOOT.TXT
        assert blk_read_only(f"{dev}p2") == 1
    assert blk_read_only(f"{dev}p2") == 0
    sh("losetup", "-d", dev)
    assert sha256(image) == before


def test_disk_that_the_host_has_mounted_is_refused(tmp_path: Path, loops) -> None:
    image, _ = partitioned_image(tmp_path, loops, "gpt")
    dev = loops(image, 41, partitions=True)
    assert wait_for(lambda: os.path.exists(f"{dev}p2"))
    host = tmp_path / "hostmount"
    host.mkdir()
    sh("mount", "-o", "ro", f"{dev}p2", str(host))
    before = sha256(image)
    with pytest.raises(MountError, match="in use by the host"):
        with mounter(tmp_path).mounted(real_disk("loop41")):
            pytest.fail("must not mount")
    assert no_mountpoints_left(tmp_path)
    assert blk_read_only(f"{dev}p1") == 0  # nothing was changed on the way
    sh("umount", str(host))
    sh("losetup", "-d", dev)
    assert sha256(image) == before


def test_whole_disk_file_system_mounted_by_the_host_is_refused(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "card.img")
    mkfs("ext4", image)
    dev = loops(image, 40)
    host = tmp_path / "hostmount"
    host.mkdir()
    sh("mount", "-o", "ro,noload", dev, str(host))
    with pytest.raises(MountError, match="in use by the host"):
        with mounter(tmp_path).mounted(real_disk("loop40")):
            pytest.fail("must not mount")
    sh("umount", str(host))


def test_random_data_is_not_a_file_system(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "junk.img", 8)
    image.write_bytes(random.Random(1).randbytes(8 * MIB))
    before = sha256(image)
    dev = loops(image, 40)
    with pytest.raises(MountError, match="No file system could be recognised"):
        with mounter(tmp_path).mounted(real_disk("loop40")):
            pytest.fail("must not mount")
    assert no_mountpoints_left(tmp_path)
    assert blk_read_only(dev) == 0
    sh("losetup", "-d", dev)
    assert sha256(image) == before


def test_recognised_but_corrupt_file_system_fails_cleanly(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "bad.img")
    sh("mkfs.ext4", "-q", "-b", "1024", "-O", "^metadata_csum", str(image))
    with image.open("r+b") as f:
        f.seek(2048)  # the group descriptors; libblkid does not read them, the kernel does
        f.write(b"\0" * 1024)
    before = sha256(image)
    dev = loops(image, 40)
    with pytest.raises(MountError, match=r"ext4 file system on /dev/loop40 could not be mounted"):
        with mounter(tmp_path).mounted(real_disk("loop40")):
            pytest.fail("must not mount")
    assert no_mountpoints_left(tmp_path)
    assert blk_read_only(dev) == 0
    sh("losetup", "-d", dev)
    assert sha256(image) == before


def test_busy_file_system_is_detached_lazily(tmp_path: Path, loops) -> None:
    image = new_image(tmp_path / "card.img")
    mkfs("exfat", image)
    dev = loops(image, 40)
    populate(dev, "exfat", tmp_path)
    before = sha256(image)
    with mounter(tmp_path).mounted(real_disk("loop40")) as m:
        held = open(m.path / "DCIM" / "100TEST" / "IMG_0001.JPG", "rb")  # still open when the context ends
    try:
        assert mount_options(m.path) is None  # gone from the mount table although the file is open
        assert held.read(10) == PHOTO[:10]
        assert blk_read_only(dev) == 1  # not set back while the file system may still be in use
    finally:
        held.close()
    time.sleep(0.2)
    sh("losetup", "-d", dev)
    assert sha256(image) == before


# --- the watcher against the real sysfs ------------------------------------------------


def wait_for(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


@pytest.mark.parametrize("uevents", [False, True], ids=["polling", "uevents"])
def test_watcher_sees_a_loop_device_come_and_go(uevents: bool, tmp_path: Path, loops, monkeypatch: pytest.MonkeyPatch) -> None:
    if not uevents:
        monkeypatch.setattr(devices, "_open_uevent_socket", lambda: None)
    image = new_image(tmp_path / "card.img", 4)
    mkfs("vfat", image)
    inserted: list[Disk] = []
    removed: list[Disk] = []
    config = SimpleNamespace(source=SimpleNamespace(allow=(SimpleNamespace(path="/dev/loop40", bus=None, serial=None),)))
    # With uevents the poll interval is far too long to explain a quick reaction.
    watcher = Watcher(HostPaths(), lambda: config, inserted.append, removed.append, interval=0.3 if not uevents else 120)
    watcher.start()
    try:
        time.sleep(1.0)
        started = time.monotonic()
        dev = loops(image, 40)
        assert wait_for(lambda: len(inserted) == 1, timeout=8), "no insertion seen"
        assert time.monotonic() - started < 6
        assert inserted[0].name == "loop40" and inserted[0].bus == "loop"
        assert [d.name for d in watcher.snapshot() if d.name == "loop40"] == ["loop40"]
        sh("losetup", "-d", dev)
        assert wait_for(lambda: len(removed) == 1, timeout=8), "no removal seen"
        assert removed[0].identity == inserted[0].identity
        assert len(inserted) == 1
    finally:
        watcher.stop()
        watcher.join(5)
    assert not watcher.is_alive()
