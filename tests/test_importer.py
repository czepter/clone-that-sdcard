"""Importer tests. They use the real config, naming, selection and store.

Only the mounter, the device presence check and a few os calls are replaced.
"""

import ctypes
import errno
import os
import shutil
import stat
import threading
import time
import tracemalloc
from collections import namedtuple
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import xxhash

from ingest import config, devices, importer, selection
from ingest.importer import Importer, recover
from ingest.models import CancelToken, Disk, ImportRecord, ManifestEntry
from ingest.store import Store

T0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
MTIME = 1_700_000_000_123_456_789
DiskUsage = namedtuple("DiskUsage", "total used free")


def make_disk(name="sdb", serial="SER1", seq=7):
    return Disk(name, f"/dev/{name}", 64_000, "usb", True, seq, serial)


def xxh(data: bytes) -> str:
    return xxhash.xxh64(data).hexdigest()


def payload(n: int, salt: int = 0) -> bytes:
    # Not periodic with the chunk size, so a chunk mix-up changes the hash.
    return bytes((i * 7 + i // 251 + salt) % 256 for i in range(n))


class FakeMounter:
    def __init__(self, paths, order):
        self.paths = paths  # disk name -> directory
        self.order = order
        self.fail = None
        self.on_exit = None
        self.mounts = 0
        self.skipped = ()

    @contextmanager
    def mounted(self, disk):
        if self.fail:
            raise self.fail
        self.mounts += 1
        yield SimpleNamespace(
            path=self.paths[disk.name], partition=None, fs_type="exfat", label="EOS_R5", uuid="U-1",
            skipped=self.skipped,
        )
        self.order.append("unmounted")
        if self.on_exit:
            self.on_exit()


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        self.medium = tmp_path / "medium"
        self.medium.mkdir()
        self.target = tmp_path / "target"
        self.target.mkdir()
        self.store = Store(tmp_path / "history.db")
        self.order: list[str] = []
        self.events = []
        self.mounter = FakeMounter({"sdb": self.medium}, self.order)
        self.present = True
        monkeypatch.setattr(devices, "present", lambda paths, disk: self.present)
        self.importer = Importer(self.store, self.mounter, None, self._emit)
        self.importer.removal_grace = 0.3
        self.token = None
        self.counter = 0

    def _emit(self, event):
        self.order.append(event.kind)
        self.events.append(event)

    def kinds(self):
        return [e.kind for e in self.events]

    def cfg(self, **overrides):
        raw = {
            "target": {"root": str(self.target), "reserve_gb": 0, "template": "{label}_{seq}"},
            "verify": {},
        }
        for key, value in overrides.items():
            section, _, name = key.partition("__")
            raw.setdefault(section, {})[name] = value
        return config.parse(raw)

    def write(self, files, directory=None):
        directory = directory or self.medium
        for rel, data in files.items():
            path = directory / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            os.utime(path, ns=(MTIME, MTIME))

    def run(self, cfg=None, disk=None, cancel=None):
        self.counter += 1
        disk = disk or make_disk()
        record = ImportRecord(
            id=f"job{self.counter}", started_at=T0 + timedelta(seconds=self.counter),
            device=disk.path, serial=disk.serial,
        )
        self.store.create(record)
        self.token = cancel or CancelToken()
        result = self.importer.run(record, disk, cfg or self.cfg(), self.token)
        stored = self.store.get(record.id)
        # What was reported and what was persisted must agree.
        assert stored.result == result.result
        assert stored.state == result.state
        assert stored.target_path == result.target_path
        assert stored.incomplete_path == result.incomplete_path
        assert stored.error == result.error
        return stored

    def incomplete(self, record):
        return self.target / ".incomplete" / record.id

    def tree(self, root):
        out = {}
        for dirpath, _, names in os.walk(root):
            for name in names:
                path = os.path.join(dirpath, name)
                out[os.path.relpath(path, root)] = open(path, "rb").read()
        return out


@pytest.fixture(autouse=True)
def small_chunks(monkeypatch):
    monkeypatch.setattr(importer, "CHUNK", 64 * 1024)
    monkeypatch.setattr(importer, "RETRY_PAUSE", 0.0)


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def fd_path(fd):
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return ""


def hook(monkeypatch, name, where, action):
    """Replaces os.<name>. action(path, real) runs when the fd's path contains `where`."""
    real = getattr(os, name)

    def wrapper(fd, *args, **kwargs):
        path = fd_path(fd) if isinstance(fd, int) else ""
        if where in path:
            return action(path, lambda: real(fd, *args, **kwargs))
        return real(fd, *args, **kwargs)

    monkeypatch.setattr(os, name, wrapper)


def at_flush(monkeypatch, before=None, after=None):
    """Runs code around the flush of the target, which sits between writing and reading back.

    The callbacks get the work folder of the import.
    """
    real = importer._sync_filesystem

    def flush(fd):
        folder = fd_path(fd)
        if before:
            before(folder)
        real(fd)
        if after:
            after(folder)

    monkeypatch.setattr(importer, "_sync_filesystem", flush)


def before_read_back(monkeypatch, action):
    """Runs action(path) after a file was written and flushed, just before it is read back."""
    real = importer._Run._read_back

    def read_back(self, sf, dest, checksum):
        action(dest)
        return real(self, sf, dest, checksum)

    monkeypatch.setattr(importer._Run, "_read_back", read_back)


FILES = {
    "DCIM/100EOS/IMG_0001.CR3": payload(300_000, 1),
    "DCIM/100EOS/IMG_0002.CR3": payload(150_001, 2),
    "DCIM/101EOS/IMG_0003.JPG": payload(10, 3),
    "empty.txt": b"",
    "CLIP.MP4": payload(64 * 1024, 4),  # exactly one chunk
}


# ----- the happy path -----


@pytest.mark.parametrize("algorithm", ["xxh64", "blake3"])
def test_happy_path(env, algorithm):
    env.write(FILES)
    rec = env.run(env.cfg(verify__algorithm=algorithm))

    assert rec.result == "verified" and rec.state == "finished" and rec.error is None
    assert rec.files == len(FILES) and rec.bytes == sum(map(len, FILES.values()))
    assert rec.label == "EOS_R5" and rec.fs_type == "exfat" and rec.serial == "SER1"
    assert rec.fingerprint
    assert rec.finished_at is not None and rec.incomplete_path is None
    assert rec.target_path == str(env.target / "EOS_R5_001")
    assert env.tree(rec.target_path) == FILES
    assert not env.incomplete(rec).exists()

    entries = {e.path: e for e in env.store.files(rec.id)}
    assert set(entries) == set(FILES)
    for rel, data in FILES.items():
        entry = entries[rel]
        assert (entry.status, entry.size, entry.mtime_ns) == ("verified", len(data), MTIME)
        assert entry.algorithm == algorithm
        if algorithm == "xxh64":
            assert entry.checksum == xxh(data)

    progress = env.token.progress
    total = sum(map(len, FILES.values()))
    assert (progress.files_total, progress.files_done) == (len(FILES), len(FILES))
    assert (progress.bytes_total, progress.bytes_done, progress.bytes_verified) == (total, total, total)


def test_event_order_and_unmount_before_report(env):
    env.write(FILES)
    rec = env.run()
    kinds = env.kinds()
    assert kinds[0] == "started" and kinds[-1] == "verified"
    assert set(kinds[1:-1]) == {"progress"}
    assert env.order.index("unmounted") < env.order.index("verified")
    percents = [e.percent for e in env.events if e.kind == "progress"]
    assert percents == sorted(percents) and all(1 <= p <= 99 for p in percents)
    last = env.events[-1]
    assert last.record.id == rec.id and last.record.result == "verified"
    # The event holds a copy, not the live record.
    assert last.record is not env.store.get(rec.id)


def test_default_chunk_size_with_multi_chunk_file(env, monkeypatch):
    monkeypatch.setattr(importer, "CHUNK", 4 * 1024 * 1024)
    big = payload(9 * 1024 * 1024 + 123)
    env.write({"big.bin": big, "small.bin": b"x"})
    rec = env.run()
    assert rec.result == "verified"
    assert env.tree(rec.target_path) == {"big.bin": big, "small.bin": b"x"}


def test_mtime_and_permissions(env):
    env.write({"a/b.bin": payload(1000), "c.bin": payload(5)})
    os.chmod(env.medium / "a/b.bin", 0o600)
    os.chmod(env.medium / "c.bin", 0o755)
    os.chmod(env.medium / "a", 0o700)
    old = os.umask(0o027)
    try:
        rec = env.run()
    finally:
        os.umask(old)
    assert rec.result == "verified"
    for rel in ("a/b.bin", "c.bin"):
        st = os.stat(os.path.join(rec.target_path, rel))
        assert st.st_mtime_ns == MTIME
        assert stat.S_IMODE(st.st_mode) == 0o666 & ~0o027
    assert stat.S_IMODE(os.stat(os.path.join(rec.target_path, "a")).st_mode) == 0o777 & ~0o027
    assert stat.S_IMODE(os.stat(rec.target_path).st_mode) == 0o777 & ~0o027


def test_final_state_is_persisted_before_the_rename(env, monkeypatch):
    env.write(FILES)
    seen = {}
    real_rename = os.rename

    def rename(src, dst):
        stored = env.store.get("job1")
        seen.update(state=stored.state, target=stored.target_path, dst=dst)
        return real_rename(src, dst)

    monkeypatch.setattr(os, "rename", rename)
    rec = env.run()
    assert seen["state"] == "finalizing" and seen["target"] == seen["dst"] == rec.target_path


def test_progress_events_do_not_fail_the_import_when_emit_raises(env):
    env.write(FILES)

    def broken(event):
        raise RuntimeError("listener broke")

    env.importer._emit = broken
    assert env.run().result == "verified"


def test_memory_stays_bounded(env, monkeypatch):
    monkeypatch.setattr(importer, "CHUNK", 4 * 1024 * 1024)
    env.write({"big.bin": payload(48 * 1024 * 1024)})
    tracemalloc.start()
    try:
        rec = env.run()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert rec.result == "verified"
    assert peak < 24 * 1024 * 1024  # two chunk buffers plus small change, not the file


def test_manifest_is_written_in_batches(env, monkeypatch):
    env.write({f"d{i % 7}/f{i}.dat": f"file {i}".encode() for i in range(1100)})
    sizes = []
    real = env.store.add_files
    monkeypatch.setattr(env.store, "add_files", lambda id, entries: (sizes.append(len(entries)), real(id, entries)))
    rec = env.run()
    assert rec.result == "verified"
    assert sum(sizes) == 1100 and max(sizes) <= importer.MANIFEST_BATCH
    assert sum(1 for _ in env.store.files(rec.id)) == 1100


def test_target_in_subfolders_from_template(env):
    env.write(FILES)
    rec = env.run(env.cfg(target__template="{label}/{date}_{seq}", target__date_format="%Y"))
    assert rec.target_path == str(env.target / "EOS_R5" / "2026_001")
    assert env.tree(rec.target_path) == FILES


# ----- selection -----


def test_zero_matching_files_fail_and_touch_nothing(env):
    env.write({"notes.txt": b"x"})
    rec = env.run(env.cfg(source__include=["**/*.cr3"]))
    assert rec.result == "failed" and "No files" in rec.error
    assert not (env.target / ".incomplete").exists()
    assert env.order.count("unmounted") == 1 and env.kinds() == ["failed"]


def test_empty_medium_fails(env):
    rec = env.run()
    assert rec.result == "failed" and env.order[-2:] == ["unmounted", "failed"]


def test_source_symlinks_are_not_followed(env):
    outside = env.tmp / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    env.write({"real.bin": b"real"})
    os.symlink(outside / "secret.txt", env.medium / "link.txt")
    os.symlink(outside, env.medium / "linkdir")
    rec = env.run()
    assert rec.result == "verified" and rec.files == 1
    assert env.tree(rec.target_path) == {"real.bin": b"real"}
    assert any("link" in w for w in rec.warnings)


def test_symlink_swapped_in_after_the_scan_is_skipped(env, monkeypatch):
    outside = env.tmp / "secret.txt"
    outside.write_bytes(b"secret")
    env.write({"a.bin": b"aaa", "b.bin": b"bbb"})
    real_scan = selection.scan

    def scan(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        (env.medium / "b.bin").unlink()
        os.symlink(outside, env.medium / "b.bin")
        return result

    monkeypatch.setattr(selection, "scan", scan)
    rec = env.run()
    assert rec.result == "verified"
    assert env.tree(rec.target_path) == {"a.bin": b"aaa"}
    assert any("b.bin" in w and "symbolic link" in w for w in rec.warnings)


def test_special_file_listed_by_the_scan_is_skipped_not_opened_blocking(env, monkeypatch):
    env.write({"a.bin": b"aaa"})
    os.mkfifo(env.medium / "pipe")
    real_scan = selection.scan

    def scan(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        result.files.append(selection.SourceFile("pipe", 0, MTIME))
        return result

    monkeypatch.setattr(selection, "scan", scan)
    rec = env.run()
    assert rec.result == "verified"
    assert env.tree(rec.target_path) == {"a.bin": b"aaa"}
    assert any("not a regular file" in w for w in rec.warnings)


def test_unreadable_directory_fails(env, monkeypatch):
    env.write({"a/x.bin": b"x"})

    def scan(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(selection, "scan", scan)
    rec = env.run()
    assert rec.result == "failed" and "Cannot read the medium" in rec.error
    assert env.order.index("unmounted") < env.order.index("failed")


def test_subfolder_leaving_the_medium_fails(env):
    env.write({"a.bin": b"x"})
    cfg = env.cfg()  # the config would refuse this, so it is forced in
    cfg = replace(cfg, source=replace(cfg.source, subfolders=("../elsewhere",)))
    rec = env.run(cfg)
    assert rec.result == "failed" and not (env.target / ".incomplete").exists()


# ----- verification -----


def test_corruption_between_write_and_verify_fails_and_lists_the_file(env, monkeypatch):
    env.write(FILES)
    victim = "DCIM/100EOS/IMG_0002.CR3"

    def flip(path):
        if path.endswith(victim):
            fd = os.open(path, os.O_WRONLY)
            os.pwrite(fd, b"\xff\xfe", 100)
            os.close(fd)

    before_read_back(monkeypatch, flip)
    rec = env.run()

    assert rec.result == "failed"
    assert "IMG_0002.CR3" in rec.error
    assert rec.target_path is None
    assert rec.incomplete_path == str(env.incomplete(rec))
    assert env.tree(env.incomplete(rec)).keys() == FILES.keys()  # folder kept for inspection
    assert not any(p.name != ".incomplete" for p in env.target.iterdir())
    entries = {e.path: e for e in env.store.files(rec.id)}
    assert entries[victim].status == "failed" and "differs" in entries[victim].error
    # The other files are still checked.
    assert all(e.status == "verified" for p, e in entries.items() if p != victim)
    assert len(entries) == len(FILES)
    assert env.events[-1].kind == "failed" and env.events[-1].failed_files == (victim,)
    assert env.order.index("unmounted") < env.order.index("failed")


def test_truncated_target_file_fails(env, monkeypatch):
    env.write(FILES)

    before_read_back(monkeypatch, lambda path: path.endswith("IMG_0001.CR3") and os.truncate(path, 1000))
    rec = env.run()
    assert rec.result == "failed"
    entry = next(e for e in env.store.files(rec.id) if e.path.endswith("IMG_0001.CR3"))
    assert entry.status == "failed" and "size 1000" in entry.error


def test_target_file_that_vanished_fails(env, monkeypatch):
    env.write(FILES)

    before_read_back(monkeypatch, lambda path: path.endswith("IMG_0003.JPG") and os.unlink(path))
    rec = env.run()
    assert rec.result == "failed" and "IMG_0003.JPG" in rec.error


def test_files_are_flushed_in_batches(env, monkeypatch):
    env.write({f"f{i}.bin": payload(3000, i) for i in range(300)})
    flushes = []
    at_flush(monkeypatch, before=lambda folder: flushes.append(1))
    rec = env.run()
    assert rec.result == "verified"
    assert 1 <= len(flushes) < 300 // 2  # not one flush per file


def test_flush_error_fails_every_file_of_the_batch(env, monkeypatch):
    env.write(FILES)

    def broken(fd):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(importer, "_sync_filesystem", broken)
    rec = env.run()
    assert rec.result == "failed"
    entries = list(env.store.files(rec.id))
    assert len(entries) == len(FILES) and all(e.status == "failed" for e in entries)
    assert all("could not be flushed" in e.error for e in entries)
    assert os.path.isdir(rec.incomplete_path)


def test_without_syncfs_every_file_is_fsynced_and_still_checked(env, monkeypatch):
    env.write(FILES)
    victim = "DCIM/100EOS/IMG_0002.CR3"

    def unsupported(fd):
        raise OSError(errno.ENOSYS, "Function not implemented")

    monkeypatch.setattr(importer, "_sync_filesystem", unsupported)
    synced = []

    def flip(path, real):
        synced.append(path)
        if path.endswith(victim):
            fd = os.open(path, os.O_WRONLY)
            os.pwrite(fd, b"\xff", 5)
            os.close(fd)
        return real()

    hook(monkeypatch, "fsync", ".incomplete", flip)
    rec = env.run()
    assert rec.result == "failed" and env.events[-1].failed_files == (victim,)
    assert len([p for p in synced if p.endswith(tuple(FILES))]) == len(FILES)


def test_every_file_is_fsynced_even_when_syncfs_succeeds(env, monkeypatch):
    # syncfs returns 0 on some file systems (FUSE mounts) without reaching the data.
    env.write(FILES)
    synced = []
    hook(monkeypatch, "fsync", ".incomplete", lambda path, real: (synced.append(path), real())[1])
    rec = env.run()
    assert rec.result == "verified"
    assert {p.split(f"{rec.id}/", 1)[1] for p in synced if p.endswith(tuple(FILES))} == set(FILES)


def test_with_a_reliable_file_system_syncfs_alone_does_the_flush(env, monkeypatch):
    env.write(FILES)
    monkeypatch.setattr(importer, "_filesystem_magic", lambda fd: 0xEF53)  # ext4
    synced, flushed = [], []
    hook(monkeypatch, "fsync", ".incomplete", lambda path, real: (synced.append(path), real())[1])
    real_syncfs = importer._sync_filesystem
    monkeypatch.setattr(importer, "_sync_filesystem", lambda fd: (flushed.append(1), real_syncfs(fd))[1])
    rec = env.run()
    assert rec.result == "verified" and flushed
    assert not [p for p in synced if p.endswith(tuple(FILES))]  # no flush per file


def test_with_a_reliable_file_system_a_failing_syncfs_still_fails_the_import(env, monkeypatch):
    env.write(FILES)
    monkeypatch.setattr(importer, "_filesystem_magic", lambda fd: 0x58465342)  # xfs

    def broken(fd):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(importer, "_sync_filesystem", broken)
    rec = env.run()
    assert rec.result == "failed"
    assert all("could not be flushed" in e.error for e in env.store.files(rec.id))


def test_with_a_reliable_file_system_but_no_syncfs_every_file_is_fsynced(env, monkeypatch):
    env.write(FILES)
    monkeypatch.setattr(importer, "_filesystem_magic", lambda fd: 0x9123683E)  # btrfs

    def unsupported(fd):
        raise OSError(errno.ENOSYS, "Function not implemented")

    monkeypatch.setattr(importer, "_sync_filesystem", unsupported)
    synced = []
    hook(monkeypatch, "fsync", ".incomplete", lambda path, real: (synced.append(path), real())[1])
    assert env.run().result == "verified"
    assert len([p for p in synced if p.endswith(tuple(FILES))]) == len(FILES)


def test_only_known_file_systems_are_trusted_with_syncfs(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        magic = importer._filesystem_magic(fd)
    finally:
        os.close(fd)
    assert isinstance(magic, int)
    assert importer.SYNCFS_RELIABLE == {0xEF53, 0x58465342, 0x9123683E, 0x2FC12FC1}
    assert 0x65735546 not in importer.SYNCFS_RELIABLE  # FUSE


def test_fsync_error_of_a_file_fails_that_file(env, monkeypatch):
    env.write(FILES)

    def broken(path, real):
        if path.endswith("IMG_0003.JPG"):
            raise OSError(errno.EIO, "Input/output error")
        return real()

    hook(monkeypatch, "fsync", ".incomplete", broken)
    rec = env.run()
    assert rec.result == "failed" and env.events[-1].failed_files == ("DCIM/101EOS/IMG_0003.JPG",)
    entry = next(e for e in env.store.files(rec.id) if e.path.endswith("IMG_0003.JPG"))
    assert "could not be flushed" in entry.error


def test_syncfs_error_code_is_raised(monkeypatch):
    class Libc:
        def __init__(self, result, code=0):
            self.result, self.code = result, code

        def syncfs(self, fd):
            ctypes.set_errno(self.code)
            return self.result

    monkeypatch.setattr(importer, "_libc", Libc(-1, errno.EIO))
    with pytest.raises(OSError) as raised:
        importer._sync_filesystem(0)
    assert raised.value.errno == errno.EIO
    monkeypatch.setattr(importer, "_libc", Libc(0))
    importer._sync_filesystem(0)


def test_folders_are_flushed_before_the_rename_and_the_parents_after(env, monkeypatch):
    env.write(FILES)
    steps = []
    real_fsync_dir, real_rename = importer._fsync_dir, os.rename
    monkeypatch.setattr(importer, "_fsync_dir", lambda path: (steps.append(("fsync", path)), real_fsync_dir(path))[1])

    def rename(src, dst):
        steps.append(("rename", src, dst))
        stored = env.store.get("job1")
        steps.append(("recorded", stored.state, stored.target_path))
        return real_rename(src, dst)

    monkeypatch.setattr(os, "rename", rename)
    rec = env.run()
    assert rec.result == "verified"
    work = str(env.incomplete(rec))
    moved = next(i for i, step in enumerate(steps) if step[0] == "rename")
    before = {step[1] for step in steps[:moved] if step[0] == "fsync"}
    assert before == {work, f"{work}/DCIM", f"{work}/DCIM/100EOS", f"{work}/DCIM/101EOS"}
    assert steps[moved + 1] == ("recorded", "finalizing", rec.target_path)
    after = [step[1] for step in steps[moved + 2 :] if step[0] == "fsync"]
    assert after == [str(env.target), str(env.target / ".incomplete")]


def test_manifest_with_a_lost_entry_fails_the_import(env, monkeypatch):
    env.write(FILES)
    real = env.store.files
    monkeypatch.setattr(env.store, "files", lambda import_id: iter(list(real(import_id))[:-1]))
    rec = env.run()
    assert rec.result == "failed" and "manifest has 4 entries but 5 files were expected" in rec.error
    assert rec.target_path is None and os.path.isdir(rec.incomplete_path)


def test_manifest_entries_lost_in_memory_fail_the_import(env, monkeypatch):
    env.write(FILES)
    real = importer._Run._add_entry
    dropped = []

    def lossy(self, entry):
        if not dropped and entry.status == "verified":
            dropped.append(entry.path)
            return
        real(self, entry)

    monkeypatch.setattr(importer._Run, "_add_entry", lossy)
    rec = env.run()
    assert rec.result == "failed" and "manifest has" in rec.error


def test_target_file_replaced_by_another_file_during_the_read_back_fails(env, monkeypatch):
    env.write(FILES)
    victim = "DCIM/100EOS/IMG_0002.CR3"
    real_stat, swapped = os.stat, []

    def stat_after_swap(path, *args, **kwargs):
        if isinstance(path, str) and path.endswith(victim) and ".incomplete" in path and not swapped:
            swapped.append(path)
            data = open(path, "rb").read()  # same bytes, another file
            os.unlink(path)
            with open(path, "wb") as f:
                f.write(data)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_after_swap)
    rec = env.run()
    assert swapped and rec.result == "failed" and env.events[-1].failed_files == (victim,)
    entry = next(e for e in env.store.files(rec.id) if e.path == victim)
    assert "replaced" in entry.error



def test_verifier_reads_from_the_target_not_from_memory(env, monkeypatch):
    env.write({"a.bin": payload(5000)})
    calls = []
    real = os.posix_fadvise
    monkeypatch.setattr(os, "posix_fadvise", lambda fd, off, n, advice: (calls.append((fd_path(fd), advice)), real(fd, off, n, advice))[1])
    env.run()
    flushed = [advice for path, advice in calls if ".incomplete" in path and advice == os.POSIX_FADV_DONTNEED]
    assert flushed, "the target file was not dropped from the page cache before the read-back"


# ----- read errors on the medium -----


def test_short_read_then_success_is_retried(env, monkeypatch):
    env.write({"a.bin": payload(100_000), "b.bin": b"bbb"})
    fired = []

    def eof_once(path, real):
        if path.endswith("a.bin") and not fired:
            fired.append(1)
            return 0  # the card reports the end of the file too early
        return real()

    hook(monkeypatch, "readv", str(env.medium), eof_once)
    rec = env.run()
    assert rec.result == "verified"
    assert env.tree(rec.target_path) == {"a.bin": payload(100_000), "b.bin": b"bbb"}
    assert env.token.progress.bytes_done == 100_003  # the failed attempt is not counted twice


def test_persistent_short_read_fails_and_keeps_the_folder(env, monkeypatch):
    env.write({"a.bin": payload(100_000), "b.bin": b"bbb"})
    real_scan = selection.scan

    def scan(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        os.truncate(env.medium / "a.bin", 99_999)
        return result

    monkeypatch.setattr(selection, "scan", scan)
    rec = env.run()
    assert rec.result == "failed" and "a.bin" in rec.error and "short read" in rec.error
    assert rec.incomplete_path and os.path.isdir(rec.incomplete_path)
    entry = next(e for e in env.store.files(rec.id) if e.path == "a.bin")
    assert entry.status == "failed"
    assert env.events[-1].failed_files == ("a.bin",)


def test_file_that_grew_after_the_scan_fails(env, monkeypatch):
    env.write({"a.bin": payload(1000)})
    real_scan = selection.scan

    def scan(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        with open(env.medium / "a.bin", "ab") as fh:
            fh.write(b"more")
        return result

    monkeypatch.setattr(selection, "scan", scan)
    assert env.run().result == "failed"


def test_transient_read_error_is_retried_and_the_data_is_right(env, monkeypatch):
    data = payload(200_000)
    env.write({"a.bin": data})
    failures = []

    def flaky(path, real):
        if len(failures) < importer.RETRIES:  # the last allowed retry succeeds
            failures.append(1)
            raise OSError(errno.EIO, "Input/output error")
        return real()

    hook(monkeypatch, "readv", str(env.medium), flaky)
    rec = env.run()
    assert rec.result == "verified" and len(failures) == importer.RETRIES
    assert env.tree(rec.target_path) == {"a.bin": data}


def test_error_in_the_middle_of_a_file_restarts_the_file(env, monkeypatch):
    data = payload(300_000)
    env.write({"a.bin": data})
    calls = []

    def flaky(path, real):
        calls.append(1)
        if len(calls) == 3:  # third chunk of the first attempt
            raise OSError(errno.EIO, "Input/output error")
        return real()

    hook(monkeypatch, "readv", str(env.medium), flaky)
    rec = env.run()
    assert rec.result == "verified"
    assert env.tree(rec.target_path) == {"a.bin": data}  # no duplicated or missing chunk
    assert env.token.progress.bytes_done == 300_000


def test_permanent_read_error_fails_and_names_the_file(env, monkeypatch):
    env.write({"a.bin": b"aaa", "b.bin": payload(5000)})
    attempts = []

    def dead(path, real):
        if path.endswith("b.bin"):
            attempts.append(1)
            raise OSError(errno.EIO, "Input/output error")
        return real()

    hook(monkeypatch, "readv", str(env.medium), dead)
    rec = env.run()
    assert rec.result == "failed"
    assert "b.bin" in rec.error and "Input/output error" in rec.error
    assert len(attempts) == importer.RETRIES + 1
    assert os.path.isdir(rec.incomplete_path)
    assert [e.path for e in env.store.files(rec.id) if e.status == "failed"] == ["b.bin"]
    assert env.events[-1].failed_files == ("b.bin",)


def test_read_error_while_the_device_is_gone_is_an_abort(env, monkeypatch):
    env.write({"a.bin": payload(5000)})

    def dead(path, real):
        env.present = False
        raise OSError(errno.EIO, "Input/output error")

    hook(monkeypatch, "readv", str(env.medium), dead)
    rec = env.run()
    assert rec.result == "aborted" and rec.incomplete_path is None
    assert not env.incomplete(rec).exists()
    assert env.token.reason == "removed"


def test_read_error_waits_for_the_removal_to_show(env, monkeypatch):
    env.write({"a.bin": payload(5000)})

    def dead(path, real):
        threading.Timer(0.1, lambda: setattr(env, "present", False)).start()
        raise OSError(errno.EIO, "Input/output error")

    hook(monkeypatch, "readv", str(env.medium), dead)
    assert env.run().result == "aborted"


def test_open_error_is_a_read_error(env, monkeypatch):
    env.write({"a.bin": b"aaa"})
    real_open = os.open

    def deny(path, flags, *args, **kwargs):
        if str(path).startswith(str(env.medium)) and str(path).endswith("a.bin"):
            raise OSError(errno.EIO, "Input/output error")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny)
    rec = env.run()
    assert rec.result == "failed" and "a.bin" in rec.error


# ----- writing to the target -----


def test_target_write_error_fails_at_once_and_keeps_partial_data(env, monkeypatch):
    env.write({"a.bin": payload(3000), "b.bin": payload(200_000), "c.bin": b"ccc"})

    def full(path, real):
        if path.endswith("b.bin"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real()

    hook(monkeypatch, "write", ".incomplete", full)
    rec = env.run()
    assert rec.result == "failed" and "target is full" in rec.error and "b.bin" in rec.error
    assert os.path.isdir(rec.incomplete_path)
    assert not (env.incomplete(rec) / "c.bin").exists()  # no further file was started
    assert [e.path for e in env.store.files(rec.id) if e.status == "failed"] == ["b.bin"]
    assert env.order.index("unmounted") < env.order.index("failed")


def test_partial_writes_are_completed(env, monkeypatch):
    data = payload(200_000)
    env.write({"a.bin": data})
    real = os.write

    def dribble(fd, buf):
        return real(fd, bytes(buf[:1000])) if ".incomplete" in fd_path(fd) else real(fd, buf)

    monkeypatch.setattr(os, "write", dribble)
    rec = env.run()
    assert rec.result == "verified" and env.tree(rec.target_path) == {"a.bin": data}


def test_work_folder_cannot_be_created(env):
    env.write({"a.bin": b"x"})
    (env.target / ".incomplete").write_text("a file is in the way")
    rec = env.run()
    assert rec.result == "failed" and "work folder" in rec.error


def test_missing_target_root_fails(env):
    env.write({"a.bin": b"x"})
    shutil.rmtree(env.target)
    rec = env.run()
    assert rec.result == "failed" and "does not exist" in rec.error
    assert not env.target.exists()  # the service does not invent the root


def test_rename_error_keeps_the_folder_and_clears_the_claim(env, monkeypatch):
    env.write({"a.bin": b"x"})

    def refuse(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "rename", refuse)
    rec = env.run()
    assert rec.result == "failed" and "move the finished copy" in rec.error
    assert rec.target_path is None
    assert os.path.isdir(rec.incomplete_path)
    assert [p.name for p in env.target.iterdir()] == [".incomplete"]  # no empty claimed folder


# ----- free space -----


def fake_free(monkeypatch, free):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: DiskUsage(10**12, 0, free))


def test_not_enough_space_fails_before_writing_anything(env, monkeypatch):
    env.write({"a.bin": payload(100_000)})
    fake_free(monkeypatch, 99_999)
    rec = env.run()
    assert rec.result == "failed" and "Not enough free space" in rec.error
    assert not (env.target / ".incomplete").exists()
    assert env.kinds() == ["failed"] and env.order.index("unmounted") < env.order.index("failed")


def test_exactly_enough_space_passes_and_the_reserve_counts(env, monkeypatch):
    env.write({"a.bin": payload(100_000)})
    gib = 1024**3
    fake_free(monkeypatch, 100_000 + gib - 1)
    assert env.run(env.cfg(target__reserve_gb=1)).result == "failed"
    fake_free(monkeypatch, 100_000 + gib)
    assert env.run(env.cfg(target__reserve_gb=1)).result == "verified"


def test_reservations_of_parallel_jobs_count(env, monkeypatch):
    other = env.tmp / "medium2"
    other.mkdir()
    env.mounter.paths["sdc"] = other
    env.write({"a.bin": payload(200_000, 1)})
    env.write({"b.bin": payload(200_000, 2)}, other)
    fake_free(monkeypatch, 300_000)  # fits one job, not two

    started = threading.Event()
    release = threading.Event()

    def hold(path, real):
        started.set()
        assert release.wait(10)
        return real()

    hook(monkeypatch, "readv", str(env.medium), hold)
    result = {}
    first = threading.Thread(target=lambda: result.update(a=env.run(disk=make_disk("sdb"))))
    first.start()
    assert started.wait(10)
    second = env.run(disk=make_disk("sdc", "SER2", 8))
    assert second.result == "failed" and "Not enough free space" in second.error
    assert second.incomplete_path is None
    release.set()
    first.join(20)
    assert result["a"].result == "verified"
    # The reservation is gone when the job ends.
    assert env.importer._active == {}
    assert env.run(disk=make_disk("sdc", "SER2", 8)).result == "verified"


def test_reservation_counts_only_what_other_jobs_still_have_to_write():
    importer_ = Importer(None, None, None, lambda event: None)
    other = CancelToken().progress
    other.bytes_total, other.bytes_done = 1000, 900  # 100 bytes still to come
    importer_._active["x"] = other
    assert importer_.reserve("y", CancelToken().progress, free=500, need=401) == 1
    assert importer_.reserve("y", CancelToken().progress, free=500, need=400) is None
    assert set(importer_._active) == {"x", "y"}


# ----- removal, cancel, shutdown -----


def test_removal_while_copying_aborts_and_deletes_the_folder(env, monkeypatch):
    env.write({"a.bin": payload(100_000), "b.bin": payload(300_000)})
    calls = []

    def pull(path, real):
        calls.append(1)
        if path.endswith("b.bin") and len(calls) > 3:
            env.token.cancel("removed")
        return real()

    token = CancelToken()
    env.token = token
    hook(monkeypatch, "readv", str(env.medium), pull)
    rec = env.run(cancel=token)
    assert rec.result == "aborted" and "removed" in rec.error
    assert rec.incomplete_path is None and not env.incomplete(rec).exists()
    assert [p.name for p in env.target.iterdir()] == [".incomplete"]
    assert list((env.target / ".incomplete").iterdir()) == []
    assert env.kinds()[-1] == "aborted" and env.order.index("unmounted") < env.order.index("aborted")


def test_removal_while_verifying_aborts(env, monkeypatch):
    env.write(FILES)
    token = CancelToken()

    at_flush(monkeypatch, before=lambda folder: token.cancel("removed"))
    rec = env.run(cancel=token)
    assert rec.result == "aborted" and not env.incomplete(rec).exists()


def test_cancel_by_the_user(env, monkeypatch):
    env.write({"a.bin": payload(300_000)})
    token = CancelToken()

    def pull(path, real):
        token.cancel("cancelled")
        return real()

    hook(monkeypatch, "readv", str(env.medium), pull)
    rec = env.run(cancel=token)
    assert rec.result == "aborted" and "cancelled" in rec.error
    assert not env.incomplete(rec).exists()


def test_cancel_before_start_does_not_even_mount(env):
    env.write({"a.bin": b"x"})
    token = CancelToken()
    token.cancel("removed")
    rec = env.run(cancel=token)
    assert rec.result == "aborted" and env.mounter.mounts == 0
    assert env.kinds() == ["aborted"]


def test_first_reason_wins(env, monkeypatch):
    env.write({"a.bin": payload(300_000)})
    token = CancelToken()

    def pull(path, real):
        token.cancel("shutdown")
        token.cancel("removed")
        return real()

    hook(monkeypatch, "readv", str(env.medium), pull)
    assert env.run(cancel=token).result == "interrupted"


def test_shutdown_interrupts_and_keeps_the_partial_copy(env, monkeypatch):
    env.write({"a.bin": payload(300_000), "b.bin": b"bbb"})
    token = CancelToken()

    def pull(path, real):
        token.cancel("shutdown")
        return real()

    hook(monkeypatch, "readv", str(env.medium), pull)
    rec = env.run(cancel=token)
    assert rec.result == "interrupted" and rec.state == "finished"
    assert rec.incomplete_path == str(env.incomplete(rec)) and env.incomplete(rec).is_dir()
    assert env.kinds()[-1] == "interrupted" and env.order.index("unmounted") < env.order.index("interrupted")


def test_removal_during_unmount_after_the_rename_stays_verified(env):
    env.write(FILES)
    token = CancelToken()
    env.mounter.on_exit = lambda: token.cancel("removed")
    rec = env.run(cancel=token)
    assert rec.result == "verified" and env.tree(rec.target_path) == FILES


def test_removal_during_the_rename_window_stays_verified(env, monkeypatch):
    env.write(FILES)
    token = CancelToken()
    real_rename = os.rename

    def rename(src, dst):
        real_rename(src, dst)
        token.cancel("removed")  # the card is pulled right after the rename

    monkeypatch.setattr(os, "rename", rename)
    rec = env.run(cancel=token)
    assert rec.result == "verified" and env.tree(rec.target_path) == FILES


def test_medium_gone_after_verification_but_before_the_rename_aborts(env, monkeypatch):
    env.write({"a.bin": payload(5000)})

    at_flush(monkeypatch, after=lambda folder: setattr(env, "present", False))
    rec = env.run()
    assert rec.result == "aborted" and not env.incomplete(rec).exists()
    assert [p.name for p in env.target.iterdir()] == [".incomplete"]


def test_unmount_failure_after_success_is_a_warning(env):
    env.write({"a.bin": b"x"})

    def fail():
        raise devices.MountError("busy")

    env.mounter.on_exit = fail
    rec = env.run()
    assert rec.result == "verified" and any("unmounted" in w for w in rec.warnings)


def test_mount_error_fails_with_the_message(env):
    env.mounter.fail = devices.MountError("The file system on /dev/sdb is not supported.")
    rec = env.run()
    assert rec.result == "failed" and rec.error == "The file system on /dev/sdb is not supported."
    assert not (env.target / ".incomplete").exists()


def test_read_error_before_the_mount_waits_for_the_removal_to_show(env):
    # A reader may report the pulled card only after the next probe: a read error is an abort then.
    env.mounter.fail = devices.MediumReadError("Cannot read the medium: Input/output error. It may be damaged.")
    calls = []

    def present(paths, disk):
        calls.append(1)
        return len(calls) < 3  # still there on the first looks, gone a moment later

    env.monkeypatch.setattr(devices, "present", present)
    assert env.run().result == "aborted"


def test_a_plain_mount_error_is_judged_on_one_look(env):
    env.mounter.fail = devices.MountError("no such device")
    calls = []
    env.monkeypatch.setattr(devices, "present", lambda paths, disk: (calls.append(1), True)[1])
    assert env.run().result == "failed" and len(calls) == 1


def test_mount_error_because_the_card_is_gone_is_an_abort(env):
    env.mounter.fail = devices.MountError("no such device")
    env.present = False
    assert env.run().result == "aborted"


# ----- names -----


def test_name_collision_gets_the_next_number(env):
    env.write({"a.bin": b"1"})
    (env.target / "EOS_R5_001").mkdir()
    (env.target / "EOS_R5_002").mkdir()
    rec = env.run()
    assert rec.target_path == str(env.target / "EOS_R5_003")
    assert (env.target / "EOS_R5_001").is_dir() and not os.listdir(env.target / "EOS_R5_001")


def test_name_without_seq_gets_a_suffix(env):
    env.write({"a.bin": b"1"})
    (env.target / "EOS_R5").mkdir()
    rec = env.run(env.cfg(target__template="{label}"))
    assert rec.target_path == str(env.target / "EOS_R5_2")


def test_name_of_a_deleted_import_is_not_reused(env):
    env.write({"a.bin": b"1"})
    first = env.run()
    shutil.rmtree(first.target_path)
    env.write({"a.bin": b"2"})
    second = env.run(env.cfg(verify__dedup_media=False))
    assert second.target_path == str(env.target / "EOS_R5_002")


def test_an_existing_folder_is_never_overwritten(env, monkeypatch):
    env.write({"a.bin": b"new"})
    (env.target / "EOS_R5_001").mkdir()
    (env.target / "EOS_R5_001" / "keep.txt").write_text("keep")
    # A folder shows up between picking the name and claiming it.
    monkeypatch.setattr(importer.naming, "pick_name", lambda *a, **k: "EOS_R5_001")
    rec = env.run()
    assert rec.result == "failed"
    assert (env.target / "EOS_R5_001" / "keep.txt").read_text() == "keep"
    assert os.path.isdir(rec.incomplete_path)


def test_parallel_jobs_get_distinct_folders(env):
    media = []
    for i in range(4):
        d = env.tmp / f"m{i}"
        d.mkdir()
        env.mounter.paths[f"sd{i}"] = d
        env.write({"x.bin": payload(70_000, i), f"only{i}.bin": b"y" * (i + 1)}, d)
        media.append((make_disk(f"sd{i}", f"S{i}", i), d))
    results = []
    cfg = env.cfg(target__template="{label}")  # same name for all, no {seq}
    threads = [
        threading.Thread(target=lambda disk=disk: results.append(env.run(cfg, disk)))
        for disk, _ in media
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert [r.result for r in results] == ["verified"] * 4
    assert len({r.target_path for r in results}) == 4
    contents = sorted(env.tree(r.target_path)["x.bin"] for r in results)
    assert contents == sorted(payload(70_000, i) for i in range(4))
    assert env.importer._active == {}


# ----- dedup -----


def test_same_medium_again_is_already_imported(env):
    env.write(FILES)
    first = env.run()
    second = env.run()
    assert second.result == "already_imported" and second.target_path == first.target_path
    assert second.state == "finished" and second.incomplete_path is None
    assert [p.name for p in env.target.iterdir() if p.name != ".incomplete"] == ["EOS_R5_001"]
    assert env.kinds()[-1] == "already_imported"
    assert env.kinds().count("started") == 1  # only the first import started
    assert env.order.index("unmounted", env.order.index("verified")) < env.order.index("already_imported")


def test_already_imported_is_a_plain_success_without_an_error_text(env):
    env.write(FILES)
    env.run()
    second = env.run()
    assert second.result == "already_imported" and second.error is None and second.warnings == []


def imported_again(env, first):
    second = env.run()
    assert second.result == "verified" and second.target_path != first.target_path
    assert any("matches an earlier import" in w and "imported again" in w for w in second.warnings)
    assert env.tree(second.target_path) == FILES
    return second


def test_earlier_folder_that_is_gone_means_importing_again(env):
    env.write(FILES)
    first = env.run()
    shutil.rmtree(first.target_path)
    second = imported_again(env, first)
    assert "missing" in second.warnings[0]


def test_earlier_folder_that_was_emptied_means_importing_again(env):
    env.write(FILES)
    first = env.run()
    for child in os.scandir(first.target_path):
        shutil.rmtree(child.path) if child.is_dir() else os.unlink(child.path)
    imported_again(env, first)


@pytest.mark.parametrize("damage", ["deleted", "shrunk", "replaced_by_dir"])
def test_one_missing_or_changed_file_in_the_earlier_folder_means_importing_again(env, damage):
    env.write(FILES)
    first = env.run()
    victim = os.path.join(first.target_path, "DCIM/101EOS/IMG_0003.JPG")
    if damage == "deleted":
        os.unlink(victim)
    elif damage == "shrunk":
        os.truncate(victim, 3)
    else:
        os.unlink(victim)
        os.mkdir(victim)
    second = imported_again(env, first)
    assert "1 of its 5 files" in second.warnings[0]


def test_earlier_import_that_pointed_to_another_folder_needs_that_folder(env):
    env.write({"a.bin": payload(5000, 1), "b.bin": payload(60, 2)})
    holder = env.run()
    second_medium(env, {"x/a.bin": payload(5000, 1), "y/b.bin": payload(60, 2)})
    cfg = env.cfg(verify__dedup_files=True)
    all_dedup = env.run(cfg)
    assert all_dedup.result == "verified" and all_dedup.target_path is None
    assert env.run(cfg).result == "already_imported"
    shutil.rmtree(holder.target_path)  # the only copy of the files is gone
    again = env.run(cfg)
    assert again.result == "verified" and again.target_path is not None
    assert any("imported again" in w for w in again.warnings)


def test_earlier_record_without_a_manifest_is_not_trusted(env):
    env.write(FILES)
    first = env.run()
    env.store._db.execute("DELETE FROM files WHERE import_id = ?", (first.id,))
    imported_again(env, first)


def test_changed_medium_is_not_a_duplicate(env):
    env.write(FILES)
    env.run()
    env.write({"DCIM/new.jpg": b"new"})
    rec = env.run()
    assert rec.result == "verified" and "DCIM/new.jpg" in env.tree(rec.target_path)


def test_a_file_with_a_new_mtime_is_not_a_duplicate(env):
    env.write({"a.bin": b"abc"})
    env.run()
    os.utime(env.medium / "a.bin", ns=(MTIME + 10**9, MTIME + 10**9))
    assert env.run().result == "verified"


def test_media_dedup_off_imports_again(env):
    env.write(FILES)
    env.run()
    assert env.run(env.cfg(verify__dedup_media=False)).result == "verified"


def test_failed_import_does_not_count_as_imported(env, monkeypatch):
    env.write({"a.bin": payload(5000)})
    with monkeypatch.context() as m:
        before_read_back(m, lambda path: os.truncate(path, 1))
        assert env.run().result == "failed"
    assert env.run().result == "verified"


def second_medium(env, files):
    shutil.rmtree(env.medium)
    env.medium.mkdir()
    env.write(files)


def test_file_dedup_skips_a_file_that_is_still_there(env):
    env.write({"a.bin": payload(80_000, 1), "b.bin": payload(1000, 2)})
    first = env.run()
    second_medium(env, {"a.bin": payload(80_000, 1), "c.bin": payload(500, 3)})
    rec = env.run(env.cfg(verify__dedup_files=True))
    assert rec.result == "verified"
    assert env.tree(rec.target_path) == {"c.bin": payload(500, 3)}
    entries = {e.path: e for e in env.store.files(rec.id)}
    assert entries["a.bin"].status == "deduplicated"
    assert entries["a.bin"].existing_path == "EOS_R5_001/a.bin"
    assert entries["a.bin"].checksum == xxh(payload(80_000, 1))
    assert entries["c.bin"].status == "verified"
    assert rec.files == 2 and env.token.progress.bytes_verified == 80_500
    assert env.tree(first.target_path)["a.bin"] == payload(80_000, 1)


def test_file_dedup_off_copies_everything(env):
    env.write({"a.bin": payload(8000, 1)})
    env.run()
    second_medium(env, {"a.bin": payload(8000, 1), "z.bin": b"z"})
    rec = env.run(env.cfg())
    assert set(env.tree(rec.target_path)) == {"a.bin", "z.bin"}


@pytest.mark.parametrize("damage", ["altered", "truncated", "deleted", "replaced_by_dir", "symlink"])
def test_file_dedup_does_not_trust_a_stale_existing_file(env, damage):
    data = payload(80_000, 1)
    env.write({"a.bin": data, "b.bin": b"b"})
    first = env.run()
    existing = os.path.join(first.target_path, "a.bin")
    if damage == "altered":
        with open(existing, "r+b") as fh:  # same size, one byte different
            fh.write(b"\x00\x01")
    elif damage == "truncated":
        os.truncate(existing, 10)
    elif damage == "deleted":
        os.unlink(existing)
    elif damage == "replaced_by_dir":
        os.unlink(existing)
        os.mkdir(existing)
    else:
        os.unlink(existing)
        os.symlink(env.tmp / "elsewhere", existing)
        (env.tmp / "elsewhere").write_bytes(data)
    second_medium(env, {"a.bin": data, "c.bin": b"c"})
    rec = env.run(env.cfg(verify__dedup_files=True))
    assert rec.result == "verified"
    assert env.tree(rec.target_path) == {"a.bin": data, "c.bin": b"c"}
    entries = {e.path: e for e in env.store.files(rec.id)}
    assert entries["a.bin"].status == "verified" and entries["a.bin"].existing_path is None


def test_file_dedup_prefers_a_fresh_candidate_over_a_stale_one(env):
    data = payload(5000, 1)
    env.write({"a.bin": data})
    old = env.run(env.cfg(verify__dedup_media=False))
    env.write({"a.bin": data, "other.bin": b"o"})  # different file set, same a.bin
    newer = env.run(env.cfg(verify__dedup_files=False))
    os.truncate(os.path.join(newer.target_path, "a.bin"), 3)  # the newest copy is damaged
    second_medium(env, {"a.bin": data, "q.bin": b"q"})
    rec = env.run(env.cfg(verify__dedup_files=True))
    entry = next(e for e in env.store.files(rec.id) if e.path == "a.bin")
    assert entry.status == "deduplicated"
    assert entry.existing_path == f"{os.path.basename(old.target_path)}/a.bin"


def test_all_files_deduplicated_is_verified_without_a_folder(env):
    env.write({"a.bin": payload(5000, 1), "b.bin": payload(60, 2)})
    first = env.run()
    second_medium(env, {"x/a.bin": payload(5000, 1), "y/b.bin": payload(60, 2)})
    rec = env.run(env.cfg(verify__dedup_files=True))
    assert rec.result == "verified" and rec.target_path is None
    assert any("already in the target" in w for w in rec.warnings)
    assert [p.name for p in env.target.iterdir() if p.name != ".incomplete"] == [os.path.basename(first.target_path)]
    assert list((env.target / ".incomplete").iterdir()) == [] and rec.incomplete_path is None
    assert {e.status for e in env.store.files(rec.id)} == {"deduplicated"}
    assert env.events[-1].kind == "verified"
    # And the same card again is now recognised as imported.
    assert env.run(env.cfg(verify__dedup_files=True)).result == "already_imported"


# ----- ownership -----


def test_chown_failure_is_a_warning(env, monkeypatch):
    env.write(FILES)

    def deny(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "chown", deny)
    rec = env.run(env.cfg(target__owner="1000:1000"))
    assert rec.result == "verified" and env.tree(rec.target_path) == FILES
    assert any("Ownership could not be set" in w for w in rec.warnings)
    assert sum("Ownership" in w for w in rec.warnings) == 1  # one warning, not one per file


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root")
def test_chown_sets_owner_on_everything(env):
    env.write(FILES)
    rec = env.run(env.cfg(target__owner="1234:5678"))
    assert rec.result == "verified" and not rec.warnings
    for dirpath, dirnames, filenames in os.walk(rec.target_path):
        for name in [".", *dirnames, *filenames]:
            st = os.lstat(os.path.join(dirpath, name))
            assert (st.st_uid, st.st_gid) == (1234, 5678)


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root")
def test_chown_does_not_follow_symlinks(env, monkeypatch):
    env.write({"a.bin": b"x"})
    outside = env.tmp / "outside.txt"
    outside.write_text("o")
    real_walk = os.walk

    def walk(top, *a, **k):
        # A link that appears in the tree must not lead chown out of it.
        if str(top).endswith("job1") and not os.path.lexists(os.path.join(top, "sneaky")):
            os.symlink(outside, os.path.join(top, "sneaky"))
        return real_walk(top, *a, **k)

    monkeypatch.setattr(os, "walk", walk)
    env.run(env.cfg(target__owner="1234:5678"))
    assert os.stat(outside).st_uid != 1234


def test_invalid_owner_is_a_warning(env):
    env.write({"a.bin": b"x"})
    cfg = env.cfg()
    cfg = replace(cfg, target=replace(cfg.target, owner="nobody"))  # the config only allows numbers
    rec = env.run(cfg)
    assert rec.result == "verified" and any("not valid" in w for w in rec.warnings)


@pytest.mark.parametrize("owner", ["5000000000:1", "1:5000000000", "-5:1", "4294967295:1"])
def test_owner_outside_the_id_range_is_a_warning_not_a_failure(env, monkeypatch, owner):
    env.write(FILES)
    cfg = env.cfg()
    cfg = replace(cfg, target=replace(cfg.target, owner=owner))
    rec = env.run(cfg)
    assert rec.result == "verified" and env.tree(rec.target_path) == FILES
    assert sum("not valid" in w for w in rec.warnings) == 1


def test_overflow_from_chown_does_not_fail_the_import(env, monkeypatch):
    env.write({"a.bin": b"x"})

    def overflow(*args, **kwargs):
        raise OverflowError("uid is greater than maximum")

    monkeypatch.setattr(os, "chown", overflow)
    rec = env.run(env.cfg(target__owner="1000:1000"))
    assert rec.result == "verified" and any("Ownership could not be set" in w for w in rec.warnings)


def test_partitions_that_were_left_alone_become_warnings(env):
    env.write(FILES)
    env.mounter.skipped = ("Partition 2 (exfat, 40.0 GB) was not imported.",)
    rec = env.run()
    assert rec.result == "verified"
    assert "Partition 2 (exfat, 40.0 GB) was not imported." in rec.warnings
    assert env.store.get(rec.id).warnings == rec.warnings


def test_partition_warning_survives_a_failed_import(env):
    env.mounter.skipped = ("Partition 2 (exfat, 40.0 GB) was not imported.",)
    rec = env.run()  # empty medium
    assert rec.result == "failed" and "Partition 2 (exfat, 40.0 GB) was not imported." in rec.warnings


# ----- unexpected exceptions -----


def boom(*args, **kwargs):
    raise RuntimeError("boom")


@pytest.mark.parametrize(
    "target",
    [
        (selection, "scan"),
        (selection, "fingerprint"),
        (importer.naming, "pick_name"),
        (shutil, "disk_usage"),
        (os, "utime"),
        (os, "makedirs"),
    ],
)
def test_unexpected_exception_ends_in_a_recorded_failure(env, monkeypatch, target):
    module, name = target
    env.write(FILES)
    monkeypatch.setattr(module, name, boom)
    rec = env.run()
    assert rec.result == "failed" and rec.state == "finished" and rec.finished_at
    assert rec.error
    assert env.kinds()[-1] == "failed"
    assert env.order.index("unmounted") < env.order.index("failed")


def test_camera_detection_failure_does_not_fail_the_import(env, monkeypatch):
    env.write(FILES)
    monkeypatch.setattr(selection, "detect_camera", boom)
    rec = env.run()
    assert rec.result == "verified" and rec.camera is None


def test_unexpected_exception_in_the_store_lookup(env, monkeypatch):
    env.write(FILES)
    monkeypatch.setattr(env.store, "find_verified_by_fingerprint", boom)
    rec = env.run()
    assert rec.result == "failed" and "Unexpected error" in rec.error


@pytest.mark.parametrize("method", ["add_files", "files"])
def test_unexpected_exception_in_the_manifest(env, monkeypatch, method):
    env.write(FILES)
    monkeypatch.setattr(env.store, method, boom)
    rec = env.run()
    assert rec.result == "failed" and rec.state == "finished"


def test_unexpected_exception_in_the_verifier_does_not_hang(env, monkeypatch):
    env.write({f"f{i}.bin": payload(70_000, i) for i in range(60)})  # more files than the queue holds
    monkeypatch.setattr(importer, "_sync_filesystem", boom)
    started = time.monotonic()
    rec = env.run()
    assert time.monotonic() - started < 15
    assert rec.result == "failed" and "Verification stopped unexpectedly" in rec.error
    assert os.path.isdir(rec.incomplete_path)


def test_verifier_thread_dying_abnormally_does_not_hang(env, monkeypatch):
    env.write({f"f{i}.bin": payload(70_000, i) for i in range(200)})

    def die(self, sync_fd, batch):
        raise SystemExit(3)

    monkeypatch.setattr(importer._Run, "_verify_batch", die)
    started = time.monotonic()
    rec = env.run()
    assert time.monotonic() - started < 15
    assert rec.result == "failed" and "Verification stopped unexpectedly" in rec.error


def test_exception_in_the_copier_stops_the_verifier(env, monkeypatch):
    env.write({"a.bin": b"a", "b.bin": b"b"})
    before = threading.active_count()
    monkeypatch.setattr(os, "utime", boom)
    assert env.run().result == "failed"
    assert threading.active_count() == before


def test_store_failure_at_the_start_still_reports(env, monkeypatch):
    env.write({"a.bin": b"x"})
    monkeypatch.setattr(env.store, "update", boom)
    record = ImportRecord(id="j", started_at=T0, device="/dev/sdb")
    env.store.create(record)
    result = env.importer.run(record, make_disk(), env.cfg(), CancelToken())
    assert result.result == "failed" and result.state == "finished"
    assert env.kinds() == ["failed"]


def test_threads_do_not_leak(env):
    env.write(FILES)
    before = threading.active_count()
    for _ in range(3):
        env.run(env.cfg(verify__dedup_media=False))
    assert threading.active_count() == before


# ----- recovery -----


def record(store, id, state, **kw):
    rec = ImportRecord(id=id, started_at=T0, device="/dev/sdb", state=state, **kw)
    store.create(rec)
    return rec


def test_recover_every_state(tmp_path):
    store = Store(tmp_path / "h.db")
    root = tmp_path / "target"
    (root / ".incomplete").mkdir(parents=True)
    keep = {}
    for state in ("queued", "preparing", "copying", "verifying"):
        record(store, f"no-folder-{state}", state)
        record(store, f"folder-{state}", state)
        (root / ".incomplete" / f"folder-{state}").mkdir()
        (root / ".incomplete" / f"folder-{state}" / "x").write_text(state)

    # finalizing: renamed already, folder still there, and target missing
    final = root / "2026_final"
    final.mkdir()
    (final / "x").write_text("data")
    record(store, "fin-done", "finalizing", target_path=str(final))
    store.add_files("fin-done", [ManifestEntry("x", 4, 0, "xxh64", "c")])
    record(store, "fin-folder-left", "finalizing", target_path=str(root / "2026_claimed"))
    (root / "2026_claimed").mkdir()
    (root / ".incomplete" / "fin-folder-left").mkdir()
    record(store, "fin-target-missing", "finalizing", target_path=str(root / "2026_gone"))
    record(store, "fin-no-path", "finalizing")

    # finished records are left alone, even with a folder
    record(store, "old-failed", "finished", result="failed", incomplete_path=str(root / ".incomplete" / "old-failed"))
    (root / ".incomplete" / "old-failed").mkdir()
    # a folder without a record, a stray file, and a link
    (root / ".incomplete" / "orphan").mkdir()
    (root / ".incomplete" / "orphan" / "x").write_text("orphan data")
    (root / ".incomplete" / "stray.txt").write_text("x")
    os.symlink(tmp_path, root / ".incomplete" / "link")

    changed = recover(store, root)

    def get(id):
        return store.get(id)

    for state in ("queued", "preparing", "copying", "verifying"):
        rec = get(f"no-folder-{state}")
        assert (rec.state, rec.result, rec.incomplete_path) == ("finished", "interrupted", None)
        assert rec.finished_at is not None and rec.error
        rec = get(f"folder-{state}")
        assert rec.result == "interrupted" and rec.incomplete_path == str(root / ".incomplete" / f"folder-{state}")
    done = get("fin-done")
    assert (done.state, done.result, done.target_path) == ("finished", "verified", str(final))
    assert get("fin-folder-left").result == "interrupted"
    assert get("fin-folder-left").incomplete_path == str(root / ".incomplete" / "fin-folder-left")
    assert get("fin-target-missing").result == "interrupted"
    assert get("fin-no-path").result == "interrupted"
    assert get("old-failed").result == "failed"
    orphan = get("orphan")
    assert orphan.result == "interrupted" and orphan.incomplete_path == str(root / ".incomplete" / "orphan")
    assert orphan.state == "finished" and orphan.started_at.tzinfo is not None
    assert get("stray.txt") is None and get("link") is None
    assert store.running() == []
    assert {r.id for r in changed} >= {"orphan", "fin-done", "folder-copying"}

    # nothing is deleted
    assert (root / ".incomplete" / "folder-copying" / "x").read_text() == "copying"
    assert (root / ".incomplete" / "orphan" / "x").read_text() == "orphan data"
    assert (final / "x").read_text() == "data"
    # a second run changes nothing
    assert recover(store, root) == []


def finalizing(store, root, id, files, **kw):
    """A record whose work folder was renamed away, with the final folder holding `files`."""
    final = root / f"final-{id}"
    final.mkdir(parents=True)
    for rel, data in files.items():
        (final / rel).parent.mkdir(parents=True, exist_ok=True)
        (final / rel).write_bytes(data)
    rec = record(store, id, "finalizing", target_path=str(final), **kw)
    store.add_files(id, [ManifestEntry(rel, len(data), 0, "xxh64", "c") for rel, data in files.items()])
    return final


def test_recover_does_not_call_an_empty_or_partial_final_folder_verified(tmp_path):
    store = Store(tmp_path / "h.db")
    root = tmp_path / "target"
    # the folder was claimed with mkdir but the rename never happened
    claimed = finalizing(store, root, "empty", {"a": b"1234"})
    os.unlink(claimed / "a")
    finalizing(store, root, "short", {"a": b"1234", "d/b": b"123456"})
    os.truncate(root / "final-short" / "d" / "b", 2)
    finalizing(store, root, "whole", {"a": b"1234", "d/b": b"123456"})
    record(store, "no-manifest", "finalizing", target_path=str(claimed))
    recover(store, root)
    assert {i: store.get(i).result for i in ("empty", "short", "whole", "no-manifest")} == {
        "empty": "interrupted", "short": "interrupted", "whole": "verified", "no-manifest": "interrupted",
    }


def test_recover_uses_the_work_folder_of_the_record_when_the_target_root_changed(tmp_path):
    store = Store(tmp_path / "h.db")
    old_root, new_root = tmp_path / "old", tmp_path / "new"
    work = old_root / ".incomplete" / "r1"
    work.mkdir(parents=True)
    (work / "a").write_bytes(b"data")
    claimed = old_root / "2026_claimed"
    claimed.mkdir()
    new_root.mkdir()
    record(store, "r1", "finalizing", target_path=str(claimed), incomplete_path=str(work))
    store.add_files("r1", [ManifestEntry("a", 4, 0, "xxh64", "c")])
    recover(store, new_root)
    rec = store.get("r1")
    assert rec.result == "interrupted" and rec.incomplete_path == str(work)
    assert (work / "a").read_bytes() == b"data"


def test_recover_with_missing_root_or_no_incomplete_folder(tmp_path):
    store = Store(tmp_path / "h.db")
    record(store, "r1", "copying")
    assert [r.id for r in recover(store, tmp_path / "does-not-exist")] == ["r1"]
    assert store.get("r1").result == "interrupted"
    (tmp_path / "t").mkdir()
    assert recover(store, tmp_path / "t") == []


def test_recovered_import_is_imported_again_on_the_next_insertion(env):
    env.write(FILES)
    record(env.store, "old", "copying", fingerprint="x")
    recover(env.store, env.target)
    assert env.run().result == "verified"
