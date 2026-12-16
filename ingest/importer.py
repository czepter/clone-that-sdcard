"""Copies one medium into the target folder and verifies every file.

The medium is the only copy until this module says "verified". When in doubt it
fails the import and keeps what it wrote. See docs/design.md.
"""

from __future__ import annotations

import ctypes
import dataclasses
import errno
import logging
import os
import queue
import shutil
import stat
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import blake3
import xxhash

from . import devices, naming, selection
from .config import ID_MAX
from .models import (
    CancelToken,
    Disk,
    Event,
    ImportRecord,
    ManifestEntry,
    Progress,
    SourceFile,
)

log = logging.getLogger(__name__)

CHUNK = 4 * 1024 * 1024
RETRIES = 3
RETRY_PAUSE = 0.2  # seconds, times the attempt number
MANIFEST_BATCH = 500
# Also the most files flushed together. The verifier takes whatever is queued, so batches grow while it
# flushes. A flush costs about 30 ms on a disk with a few thousand dirty files: with 64 files per batch
# a card of 3000 small files spent 1.8 s of 2.5 s in syncfs, with 1024 it spends 1.1 s of 1.7 s.
VERIFY_QUEUE_DEPTH = 1024
INCOMPLETE = ".incomplete"
GIB = 1024**3

# Names are picked and the folder is renamed under this lock, so that two jobs
# of any importer in this process cannot choose the same final name.
_NAME_LOCK = threading.Lock()

_OPEN_SOURCE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_OPEN_TARGET_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_OPEN_TARGET_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC

_KINDS = {
    "verified": "verified",
    "failed": "failed",
    "aborted": "aborted",
    "already_imported": "already_imported",
    "interrupted": "interrupted",
}


@dataclasses.dataclass
class Outcome:
    result: str
    error: str | None = None
    failed_files: tuple[str, ...] = ()
    target_path: str | None = None


class _Finish(Exception):
    """Ends the import early with the given outcome."""

    def __init__(self, outcome: Outcome) -> None:
        super().__init__(outcome.error or outcome.result)
        self.outcome = outcome


class _SourceError(Exception):
    """Reading the source failed. Retried, unless retry is False."""

    def __init__(self, message: str, retry: bool = True) -> None:
        super().__init__(message)
        self.retry = retry


class _Skip(Exception):
    """The source entry is not a regular file. It is not copied."""


class _TargetError(Exception):
    def __init__(self, exc: OSError) -> None:
        super().__init__(str(exc))
        self.exc = exc


class _Stopped(Exception):
    """The verifier was told to stop."""


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)


def _human(n: int) -> str:
    value = float(n)
    for unit in ("bytes", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{n} bytes" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} bytes"


def _new_hasher(algorithm: str) -> Any:
    if algorithm == "blake3":
        return blake3.blake3()
    return xxhash.xxh64()


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _advise(fd: int, advice: int) -> None:
    try:
        os.posix_fadvise(fd, 0, 0, advice)
    except OSError:
        pass  # only a hint


_libc = ctypes.CDLL(None, use_errno=True)


def _sync_filesystem(fd: int) -> None:
    """Writes out everything dirty on the file system that fd belongs to."""
    syncfs = getattr(_libc, "syncfs", None)
    if syncfs is None:
        raise OSError(errno.ENOSYS, "syncfs is not available")
    if syncfs(fd) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


# File systems on which a successful syncfs has written the data of every file to the device.
# On FUSE, network and unknown file systems it may return 0 without that, so there the fsync
# of each file stays.
SYNCFS_RELIABLE = {
    0xEF53,  # ext2, ext3, ext4
    0x58465342,  # xfs
    0x9123683E,  # btrfs
    0x2FC12FC1,  # zfs
}


def _filesystem_magic(fd: int) -> int | None:
    """The f_type of statfs for the file system of fd, or None if it cannot be read."""
    statfs = getattr(_libc, "fstatfs", None)
    if statfs is None:
        return None
    buf = ctypes.create_string_buffer(256)  # struct statfs starts with f_type, a long
    if statfs(fd, buf) != 0:
        return None
    return ctypes.c_long.from_buffer(buf).value & 0xFFFFFFFF


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _has_size(path: str, size: int) -> bool:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == size


def _safe_relative(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\0" in rel:
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def _parse_owner(owner: str) -> tuple[int, int]:
    user, _, group = owner.partition(":")
    uid, gid = (int(user) if user else -1, int(group) if group else -1)
    if not -1 <= uid <= ID_MAX or not -1 <= gid <= ID_MAX:
        raise ValueError("outside the range of user and group ids")
    return uid, gid


class Importer:
    def __init__(
        self,
        store: Any,
        mounter: Any,
        paths: Any,
        emit: Callable[[Event], None],
    ) -> None:
        self.store = store
        self.mounter = mounter
        self.paths = paths
        self._emit = emit
        # How long a read error waits for the removal of the medium to show.
        self.removal_grace = 3.0
        self._lock = threading.Lock()
        # Progress of every running job, for the free space reservations.
        self._active: dict[str, Progress] = {}

    def run(
        self,
        record: ImportRecord,
        disk: Disk,
        cfg: Any,
        cancel: CancelToken,
    ) -> ImportRecord:
        """Runs one import to a recorded result. Does not raise."""
        job = _Run(self, record, disk, cfg, cancel)
        try:
            job.execute()
        finally:
            with self._lock:
                self._active.pop(record.id, None)
        return record

    def emit(self, event: Event) -> None:
        try:
            self._emit(event)
        except Exception:
            log.exception("emit failed")

    def reserve(self, record_id: str, progress: Progress, free: int, need: int) -> int | None:
        """Registers a job if it fits. Returns the shortfall in bytes, or None."""
        with self._lock:
            others = sum(
                max(0, p.bytes_total - p.bytes_done)
                for key, p in self._active.items()
                if key != record_id
            )
            available = free - others
            if available < need:
                return need - available
            self._active[record_id] = progress
            return None


class _Run:
    """State of one import."""

    def __init__(
        self,
        importer: Importer,
        record: ImportRecord,
        disk: Disk,
        cfg: Any,
        cancel: CancelToken,
    ) -> None:
        self.importer = importer
        self.store = importer.store
        self.record = record
        self.disk = disk
        self.cfg = cfg
        self.cancel = cancel
        self.progress = cancel.progress
        self.algorithm: str = cfg.verify.algorithm
        self.root = os.fspath(cfg.target.root)
        self.incomplete = os.path.join(self.root, INCOMPLETE, record.id)
        self.mount = ""
        self.files: Sequence[SourceFile] = ()
        self.committed = False
        self.copied = 0  # files that stay in the folder (not deduplicated)
        self.skipped = 0  # symlinks and special files that were listed anyway
        self._buf = bytearray(CHUNK)  # the copier thread's buffer
        self._vbuf = bytearray(CHUNK)  # the verifier thread's buffer
        self.made_dirs: set[str] = set()
        self.last_percent = 0
        self.progress_lock = threading.Lock()
        self.manifest_lock = threading.Lock()
        self.manifest: list[ManifestEntry] = []
        self.manifest_total = 0
        self.failed_files: list[str] = []
        self.stop = threading.Event()  # tells the verifier to quit
        self.verifier_error: str | None = None
        self._fsync_each = True  # False only after a successful syncfs on a file system that is known to honour it
        self._syncfs_reliable = False  # set by the verifier thread from the target's file system
        self.verifier = threading.Thread()
        self.queue: queue.Queue[tuple[SourceFile, str, str] | None] = queue.Queue(
            VERIFY_QUEUE_DEPTH
        )

    # ----- record helpers -----

    def _set(self, **fields: Any) -> None:
        for name, value in fields.items():
            setattr(self.record, name, value)
        self.store.update(self.record.id, **fields)

    def _snapshot(self) -> ImportRecord:
        return dataclasses.replace(self.record, warnings=list(self.record.warnings))

    def _emit(self, kind: str, **extra: Any) -> None:
        self.importer.emit(Event(kind, self._snapshot(), **extra))

    # ----- top level -----

    def execute(self) -> None:
        outcome: Outcome | None = None
        try:
            self._set(state="preparing")
            if self.cancel.cancelled:
                self._conclude(self._cancel_outcome())
                return
            try:
                with self.importer.mounter.mounted(self.disk) as mounted:
                    try:
                        self._import(mounted)
                        outcome = Outcome("verified", target_path=self.record.target_path)
                    except _Finish as stop:
                        outcome = stop.outcome
                    except Exception as exc:
                        log.exception("import %s failed unexpectedly", self.record.id)
                        outcome = self._error_outcome(f"Unexpected error: {type(exc).__name__}: {exc}")
                    finally:
                        self.stop.set()
            except Exception as exc:
                # Mounting failed, or unmounting after the work did.
                if outcome is None:
                    outcome = self._mount_failure(exc)
                else:
                    log.warning("unmount failed: %s", exc)
                    self.record.warnings.append(f"The medium could not be unmounted cleanly: {exc}")
            assert outcome is not None
            self._conclude(outcome)
        except Exception as exc:
            log.exception("import %s could not be concluded", self.record.id)
            self._last_resort(exc)

    def _error_outcome(self, message: str) -> Outcome:
        if self.cancel.cancelled and not self.committed:
            return self._cancel_outcome()
        return Outcome("failed", message)

    def _mount_failure(self, exc: Exception) -> Outcome:
        if self.cancel.cancelled:
            return self._cancel_outcome()
        # A failed read may be a pulled medium that the reader has not reported yet.
        grace = None if isinstance(exc, devices.MediumReadError) else 0
        if self._wait_removed(grace=grace):
            return self._cancel_outcome()
        log.warning("mount failed for %s: %s", self.disk.path, exc)
        return Outcome("failed", str(exc) or type(exc).__name__)

    def _cancel_outcome(self) -> Outcome:
        reason = self.cancel.reason
        if reason == "shutdown":
            return Outcome("interrupted", "The service stopped before the import finished.")
        if reason == "removed":
            return Outcome("aborted", "The medium was removed during the import.")
        return Outcome("aborted", "The import was cancelled.")

    def _conclude(self, outcome: Outcome) -> None:
        """Runs after the unmount: cleans up, records the result, reports it."""
        rec = self.record
        fields: dict[str, Any] = {}
        if outcome.result == "aborted":
            self._remove_incomplete()
        elif outcome.result == "verified" and not self.committed:
            # Every file was deduplicated; nothing is left in the folder.
            self._remove_incomplete()
        if not os.path.isdir(self.incomplete):
            rec.incomplete_path = None
        if outcome.result == "already_imported":
            fields["target_path"] = outcome.target_path
        fields.update(
            state="finished",
            result=outcome.result,
            finished_at=_now(),
            error=outcome.error,
            incomplete_path=rec.incomplete_path,
            warnings=list(rec.warnings),
        )
        self._set(**fields)
        self._emit(
            _KINDS[outcome.result],
            failed_files=outcome.failed_files,
        )

    def _last_resort(self, exc: Exception) -> None:
        """Something broke while recording the result. Record whatever is possible."""
        rec = self.record
        rec.state = "finished"
        rec.result = rec.result or "failed"
        rec.finished_at = rec.finished_at or _now()
        rec.error = rec.error or f"Unexpected error: {type(exc).__name__}: {exc}"
        try:
            self.store.update(
                rec.id,
                state=rec.state,
                result=rec.result,
                finished_at=rec.finished_at,
                error=rec.error,
            )
        except Exception:
            log.exception("could not record the result of %s", rec.id)
        self._emit(_KINDS.get(rec.result, "failed"))

    def _remove_incomplete(self) -> None:
        try:
            shutil.rmtree(self.incomplete)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("could not remove %s: %s", self.incomplete, exc)
            self.record.warnings.append(f"Could not delete the partial copy: {_reason(exc)}")

    # ----- removal and cancel -----

    def _check(self) -> None:
        if self.cancel.cancelled and not self.committed:
            raise _Finish(self._cancel_outcome())
        if self.stop.is_set():
            raise _Finish(Outcome("failed", self.verifier_error or "Verification stopped."))

    def _wait_removed(self, grace: float | None = None) -> bool:
        """After a read error: True if the medium is gone or the job was stopped.

        Waits up to the grace period for the removal to show.
        """
        if grace is None:
            grace = self.importer.removal_grace
        deadline = time.monotonic() + grace
        while True:
            if self.cancel.cancelled:
                return True
            if not devices.present(self.importer.paths, self.disk):
                self.cancel.cancel("removed")
                return True
            if time.monotonic() >= deadline:
                return False
            self.cancel.wait(0.1)

    def _unreadable(self, message: str, failed: tuple[str, ...] = ()) -> _Finish:
        if self._wait_removed():
            return _Finish(self._cancel_outcome())
        return _Finish(Outcome("failed", message, failed))

    # ----- steps -----

    def _import(self, mounted: Any) -> None:
        rec = self.record
        cfg = self.cfg
        self.mount = os.fspath(mounted.path)
        self._set(
            label=mounted.label,
            fs_type=mounted.fs_type,
            serial=rec.serial or self.disk.serial,
        )
        rec.warnings.extend(getattr(mounted, "skipped", ()))
        self._check()
        self._prepare(Path(self.mount))
        self._check()
        self._reserve_space()
        self._make_incomplete()
        self._set(state="copying")
        self._emit("started")

        verifier = self.verifier = threading.Thread(
            target=self._verify_loop, name=f"verify-{rec.id}", daemon=True
        )
        verifier.start()
        try:
            for source_file in self.files:
                self._check()
                self._copy_file(source_file)
                self.progress.files_done += 1
            self._set(state="verifying")
            self._put(None)
        except BaseException:
            self.stop.set()
            raise
        finally:
            verifier.join()
            self._flush_manifest()
        self._check()
        if self.failed_files:
            names = ", ".join(self.failed_files[:5])
            more = len(self.failed_files) - 5
            if more > 0:
                names += f" and {more} more"
            raise _Finish(
                Outcome(
                    "failed",
                    f"{len(self.failed_files)} file(s) did not verify: {names}",
                    tuple(self.failed_files),
                )
            )
        self._finalize()

    def _prepare(self, mount: Path) -> None:
        cfg = self.cfg
        rec = self.record
        try:
            scan = selection.scan(
                mount, cfg.source.subfolders, cfg.source.include, cfg.source.exclude
            )
        except OSError as exc:
            raise self._unreadable(f"Cannot read the medium: {_reason(exc)}") from exc
        except ValueError as exc:
            raise _Finish(Outcome("failed", f"The source settings do not fit the medium: {exc}")) from exc
        warnings = list(scan.warnings)
        files = list(scan.files)
        if not files:
            hint = f" ({warnings[0]})" if warnings else ""
            rec.warnings.extend(warnings)
            raise _Finish(
                Outcome("failed", f"No files on the medium match the source settings{hint}.")
            )
        try:
            camera = selection.detect_camera(mount, files)
        except Exception:
            log.exception("camera detection failed")
            camera = None
        fingerprint = selection.fingerprint(files)
        rec.warnings.extend(warnings)
        self.files = files
        self.progress.files_total = len(files)
        self.progress.bytes_total = scan.total_bytes
        self._set(
            camera=camera,
            fingerprint=fingerprint,
            files=len(files),
            bytes=scan.total_bytes,
            excluded=scan.excluded,
            warnings=list(rec.warnings),
        )
        if cfg.verify.dedup_media:
            earlier = self.store.find_verified_by_fingerprint(fingerprint)
            if earlier is not None:
                problem = self._earlier_import_problem(earlier)
                if problem is None:
                    raise _Finish(
                        Outcome("already_imported", target_path=earlier.target_path)
                    )
                # Only a complete copy may stand in for this one.
                rec.warnings.append(
                    f"The medium matches an earlier import, but {problem}. It is imported again."
                )

    def _earlier_import_problem(self, earlier: ImportRecord) -> str | None:
        """What is missing from an earlier import's files, or None if all of them are there."""
        missing = 0
        first = ""
        total = 0
        for entry in self.store.files(earlier.id):
            if entry.status == "deduplicated":
                if not entry.existing_path or not _safe_relative(entry.existing_path):
                    path = None
                else:
                    path = os.path.join(self.root, entry.existing_path)
            elif entry.status == "verified" and earlier.target_path:
                path = os.path.join(earlier.target_path, entry.path)
            else:
                path = None
            total += 1
            if path is None or not _has_size(path, entry.size):
                missing += 1
                first = first or entry.path
        if total == 0:
            return "it has no recorded files"
        if missing:
            return f"{missing} of its {total} files are missing or have another size in the target (first: {first})"
        return None

    def _reserve_space(self) -> None:
        rec = self.record
        if not os.path.isdir(self.root):
            raise _Finish(Outcome("failed", f"The target folder {self.root} does not exist."))
        reserve = int(self.cfg.target.reserve_gb * GIB)
        try:
            free = shutil.disk_usage(self.root).free
        except OSError as exc:
            raise _Finish(Outcome("failed", f"Cannot check free space: {_reason(exc)}")) from exc
        short = self.importer.reserve(rec.id, self.progress, free, rec.bytes + reserve)
        if short is not None:
            raise _Finish(
                Outcome(
                    "failed",
                    f"Not enough free space on the target: {_human(rec.bytes)} to copy plus "
                    f"{_human(reserve)} reserve, short by {_human(short)}.",
                )
            )

    def _make_incomplete(self) -> None:
        try:
            os.makedirs(self.incomplete)
        except OSError as exc:
            raise _Finish(
                Outcome("failed", f"Cannot create the work folder in the target: {_reason(exc)}")
            ) from exc
        self._set(incomplete_path=self.incomplete)

    # ----- copying -----

    def _copy_file(self, sf: SourceFile) -> None:
        rel = sf.path
        if not _safe_relative(rel):
            raise _Finish(Outcome("failed", f"Unsafe file path on the medium: {rel!r}", (rel,)))
        source = os.path.join(self.mount, rel)
        dest = os.path.join(self.incomplete, rel)
        try:
            self._ensure_dir(os.path.dirname(dest))
            out = os.open(dest, _OPEN_TARGET_NEW, 0o666)
        except OSError as exc:
            raise self._target_failure(rel, exc) from exc
        skipped: _Skip | None = None
        try:
            checksum = self._copy_with_retries(source, out, sf)
            os.utime(out, ns=(sf.mtime_ns, sf.mtime_ns))
        except _Skip as exc:
            skipped = exc
        except _TargetError as exc:
            raise self._target_failure(rel, exc.exc) from exc
        except OSError as exc:
            raise self._target_failure(rel, exc) from exc
        finally:
            os.close(out)

        if skipped is not None:
            self._skip(sf, dest, str(skipped))
            return
        if self.cfg.verify.dedup_files:
            existing = self._find_duplicate(sf, checksum)
            if existing is not None:
                try:
                    os.unlink(dest)
                except OSError as exc:
                    raise self._target_failure(rel, exc) from exc
                self.progress.bytes_verified += sf.size
                self._add_entry(
                    ManifestEntry(
                        rel, sf.size, sf.mtime_ns, self.algorithm, checksum,
                        "deduplicated", existing_path=existing,
                    )
                )
                self._tick()
                return
        self.copied += 1
        self._put((sf, dest, checksum))

    def _skip(self, sf: SourceFile, dest: str, why: str) -> None:
        """Symlinks and special files are not copied. The scan should not list them."""
        try:
            os.unlink(dest)
        except OSError as exc:
            raise self._target_failure(sf.path, exc) from exc
        self.record.warnings.append(f"Not copied, {why}: {sf.path}")
        self.skipped += 1
        self.progress.bytes_done += sf.size
        self.progress.bytes_verified += sf.size

    def _target_failure(self, rel: str, exc: OSError) -> _Finish:
        message = (
            "The target is full"
            if exc.errno == errno.ENOSPC
            else f"Cannot write to the target ({_reason(exc)})"
        )
        self._add_entry(self._failed_entry(rel, message))
        return _Finish(Outcome("failed", f"{message} while writing {rel}.", (rel,)))

    def _failed_entry(self, rel: str, error: str, sf: SourceFile | None = None) -> ManifestEntry:
        size = sf.size if sf else 0
        mtime = sf.mtime_ns if sf else 0
        return ManifestEntry(rel, size, mtime, self.algorithm, None, "failed", error=error)

    def _ensure_dir(self, path: str) -> None:
        if path not in self.made_dirs:
            os.makedirs(path, exist_ok=True)
            self.made_dirs.add(path)

    def _copy_with_retries(self, source: str, out: int, sf: SourceFile) -> str:
        last = ""
        for attempt in range(RETRIES + 1):
            if attempt:
                self.cancel.wait(RETRY_PAUSE * attempt)
                self._check()
                try:
                    os.ftruncate(out, 0)
                    os.lseek(out, 0, os.SEEK_SET)
                except OSError as exc:
                    raise _TargetError(exc) from exc
            try:
                return self._copy_once(source, out, sf)
            except _SourceError as exc:
                last = str(exc)
                if not exc.retry:
                    break
        self._add_entry(self._failed_entry(sf.path, last, sf))
        raise self._unreadable(f"Cannot read {sf.path} from the medium: {last}.", (sf.path,))

    def _copy_once(self, source: str, out: int, sf: SourceFile) -> str:
        hasher = _new_hasher(self.algorithm)
        size = sf.size
        counted = 0
        try:
            fd = os.open(source, _OPEN_SOURCE)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _Skip("it is a symbolic link") from exc
            raise _SourceError(_reason(exc)) from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _Skip("it is not a regular file")
            big = size >= CHUNK // 4
            if big:
                _advise(fd, os.POSIX_FADV_SEQUENTIAL)
            buf = self._buf
            view = memoryview(buf)
            total = 0
            while True:
                if self.cancel.cancelled:
                    raise _Finish(self._cancel_outcome())
                try:
                    n = os.readv(fd, (buf,))
                except OSError as exc:
                    raise _SourceError(_reason(exc)) from exc
                if n == 0:
                    break
                total += n
                if total > size:
                    raise _SourceError(f"the file is larger than the {size} bytes scanned")
                chunk = view if n == len(buf) else view[:n]
                hasher.update(chunk)
                try:
                    written = 0
                    while written < n:
                        written += os.write(out, chunk[written:])
                except OSError as exc:
                    raise _TargetError(exc) from exc
                counted += n
                self.progress.bytes_done += n
                self._tick()
            if total != size:
                raise _SourceError(f"short read, got {total} of {size} bytes")
            if big:
                _advise(fd, os.POSIX_FADV_DONTNEED)
            return hasher.hexdigest()
        except _SourceError:
            self.progress.bytes_done -= counted
            raise
        finally:
            os.close(fd)

    # ----- dedup -----

    def _find_duplicate(self, sf: SourceFile, checksum: str) -> str | None:
        try:
            candidates = self.store.find_file(self.algorithm, checksum, sf.size, root=self.root)
        except Exception:
            log.exception("file dedup lookup failed")
            return None
        for existing in candidates:
            if not _safe_relative(existing) or existing.split("/")[0] == INCOMPLETE:
                continue
            if self._rehash_matches(os.path.join(self.root, existing), sf.size, checksum):
                return existing
        return None

    def _rehash_matches(self, path: str, size: int, checksum: str) -> bool:
        """The existing file must still hold the same bytes, checked now."""
        try:
            fd = os.open(path, _OPEN_TARGET_READ | os.O_NONBLOCK)
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size != size:
                return False
            _advise(fd, os.POSIX_FADV_DONTNEED)
            hasher = _new_hasher(self.algorithm)
            total = self._hash_fd(fd, hasher, self._buf)
            return total == size and hasher.hexdigest() == checksum
        except (OSError, _Stopped):
            return False
        finally:
            os.close(fd)

    def _hash_fd(self, fd: int, hasher: Any, buf: bytearray, count_verified: bool = False) -> int:
        view = memoryview(buf)
        total = 0
        while True:
            if self.stop.is_set() or self.cancel.cancelled:
                raise _Stopped()
            n = os.readv(fd, (buf,))
            if n == 0:
                return total
            hasher.update(view if n == len(buf) else view[:n])
            total += n
            if count_verified:
                self.progress.bytes_verified += n
                self._tick()

    # ----- verifier thread -----

    def _put(self, item: tuple[SourceFile, str, str] | None) -> None:
        while True:
            try:
                self.queue.put(item, timeout=0.2)
                return
            except queue.Full:
                self._check()
                if not self.verifier.is_alive():
                    raise _Finish(Outcome("failed", self.verifier_error or "Verification stopped."))

    def _verify_loop(self) -> None:
        # Held for the whole job, so that write-back errors in between are reported.
        sync_fd = -1
        try:
            sync_fd = os.open(self.incomplete, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            self._syncfs_reliable = _filesystem_magic(sync_fd) in SYNCFS_RELIABLE
            done = False
            while not done:
                batch, done = self._next_batch()
                if self.stop.is_set() or self.cancel.cancelled:
                    return
                if batch:
                    self._verify_batch(sync_fd, batch)
        except _Stopped:
            return
        except BaseException as exc:
            log.exception("verifier crashed")
            self.verifier_error = f"Verification stopped unexpectedly: {type(exc).__name__}: {exc}"
            self.stop.set()
        finally:
            if sync_fd >= 0:
                os.close(sync_fd)

    def _next_batch(self) -> tuple[list[tuple[SourceFile, str, str]], bool]:
        """Waits for a file, then takes what else is queued. The flag is True after the last."""
        while True:
            try:
                item = self.queue.get(timeout=0.2)
                break
            except queue.Empty:
                if self.stop.is_set() or self.cancel.cancelled:
                    return [], True
        batch: list[tuple[SourceFile, str, str]] = []
        while item is not None:
            batch.append(item)
            if len(batch) >= VERIFY_QUEUE_DEPTH:
                return batch, False
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                return batch, False
        return batch, True

    def _verify_batch(self, sync_fd: int, batch: list[tuple[SourceFile, str, str]]) -> None:
        """Flushes the batch to the target, then reads every file back from there.

        One syncfs per batch writes out the data at once: a flush per file costs a disk cache
        flush each, which is slow for thousands of small files. On ext2/3/4, xfs, btrfs and zfs
        a successful syncfs is enough. On any other file system (FUSE, network, unknown) it may
        return 0 without reaching the data, so the fsync of each file stays. The same holds when
        syncfs is not available.
        """
        flush_error: str | None = None
        self._fsync_each = not self._syncfs_reliable
        try:
            _sync_filesystem(sync_fd)
        except OSError as exc:
            # No syncfs, or not supported here: the fsync of every file below does the work.
            self._fsync_each = True
            if exc.errno not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                flush_error = f"could not be flushed to the target: {_reason(exc)}"
        for sf, dest, checksum in batch:
            if self.stop.is_set() or self.cancel.cancelled:
                return
            self._verify_one(sf, dest, checksum, flush_error)

    def _verify_one(self, sf: SourceFile, dest: str, checksum: str, error: str | None) -> None:
        if error is None:
            error = self._read_back(sf, dest, checksum)
        if error is None:
            self._add_entry(
                ManifestEntry(sf.path, sf.size, sf.mtime_ns, self.algorithm, checksum)
            )
        else:
            log.error("verification failed for %s: %s", sf.path, error)
            self._add_entry(
                ManifestEntry(
                    sf.path, sf.size, sf.mtime_ns, self.algorithm, checksum, "failed", error=error
                )
            )

    def _read_back(self, sf: SourceFile, dest: str, checksum: str) -> str | None:
        """Returns what is wrong with the target file, or None if it is right."""
        try:
            fd = os.open(dest, _OPEN_TARGET_READ)
        except OSError as exc:
            return f"cannot be read back: {_reason(exc)}"
        try:
            if self._fsync_each:
                try:
                    os.fsync(fd)
                except OSError as exc:
                    return f"could not be flushed to the target: {_reason(exc)}"
            # Drop the cached pages, so that the read below comes from the target
            # and not from memory.
            _advise(fd, os.POSIX_FADV_DONTNEED)
            hasher = _new_hasher(self.algorithm)
            total = self._hash_fd(fd, hasher, self._vbuf, count_verified=True)
            if total != sf.size:
                return f"size {total} bytes, expected {sf.size}"
            if hasher.hexdigest() != checksum:
                return "content differs from the source"
            # The name must still lead to the file that was just checked.
            opened, named = os.fstat(fd), os.stat(dest, follow_symlinks=False)
            if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
                return "was replaced after it was written"
            return None
        except OSError as exc:
            return f"cannot be read back: {_reason(exc)}"
        finally:
            os.close(fd)

    # ----- manifest -----

    def _add_entry(self, entry: ManifestEntry) -> None:
        with self.manifest_lock:
            self.manifest.append(entry)
            self.manifest_total += 1
            if entry.status == "failed":
                self.failed_files.append(entry.path)
            batch = None
            if len(self.manifest) >= MANIFEST_BATCH:
                batch, self.manifest = self.manifest, []
        if batch:
            self.store.add_files(self.record.id, batch)

    def _flush_manifest(self) -> None:
        with self.manifest_lock:
            batch, self.manifest = self.manifest, []
        if batch:
            self.store.add_files(self.record.id, batch)

    # ----- progress -----

    def _tick(self) -> None:
        p = self.progress
        if not p.bytes_total:
            return
        percent = min(99, (p.bytes_done + p.bytes_verified) * 100 // (2 * p.bytes_total))
        if percent > self.last_percent:
            with self.progress_lock:
                if percent <= self.last_percent:
                    return
                self.last_percent = percent
            self._emit("progress", percent=percent)

    # ----- finalising -----

    def _finalize(self) -> None:
        rec = self.record
        stored = sum(1 for _ in self.store.files(rec.id))
        expected = len(self.files) - self.skipped
        if stored != expected or self.manifest_total != expected:
            raise _Finish(
                Outcome(
                    "failed",
                    f"The manifest has {stored} entries but {expected} files were expected.",
                )
            )
        if self.cancel.cancelled or not devices.present(self.importer.paths, self.disk):
            self.cancel.cancel("removed")
            raise _Finish(self._cancel_outcome())

        if self.copied == 0:
            rec.warnings.append(
                f"All {len(self.files)} files were already in the target; no folder was created."
            )
            return
        self._set(state="finalizing")
        if self.cfg.target.owner:
            self._chown()
        self._fsync_tree()
        self._rename_into_place()

    def _chown(self) -> None:
        owner = self.cfg.target.owner
        try:
            uid, gid = _parse_owner(owner)
        except ValueError as exc:
            self.record.warnings.append(f"Owner {owner!r} is not valid, ownership not changed.")
            log.warning("invalid owner %r: %s", owner, exc)
            return
        failures = 0
        first = ""
        paths = [self.incomplete]
        for dirpath, dirnames, filenames in os.walk(self.incomplete, followlinks=False):
            paths.extend(os.path.join(dirpath, name) for name in (*dirnames, *filenames))
        for path in paths:
            try:
                os.chown(path, uid, gid, follow_symlinks=False)
            except (OSError, OverflowError) as exc:
                failures += 1
                first = first or (_reason(exc) if isinstance(exc, OSError) else str(exc))
        if failures:
            self.record.warnings.append(
                f"Ownership could not be set on {failures} item(s): {first}"
            )

    def _fsync_tree(self) -> None:
        try:
            for dirpath, _, _ in os.walk(self.incomplete, followlinks=False):
                _fsync_dir(dirpath)
        except OSError as exc:
            raise _Finish(
                Outcome("failed", f"Cannot flush the target folders: {_reason(exc)}")
            ) from exc

    def _rename_into_place(self) -> None:
        rec = self.record
        cfg = self.cfg
        root = os.path.normpath(self.root)

        def exists(rel: str) -> bool:
            return os.path.lexists(os.path.join(root, rel)) or self.store.target_name_used(rel)

        with _NAME_LOCK:
            name = naming.pick_name(
                cfg.target.template,
                cfg.target.date_format,
                exists=exists,
                when=rec.started_at.astimezone(),
                label=rec.label,
                serial=rec.serial,
                camera=rec.camera,
            )
            final = os.path.normpath(os.path.join(root, name))
            if final == root or os.path.commonpath([final, root]) != root:
                raise _Finish(Outcome("failed", f"The target name {name!r} is outside the target folder."))
            parent = os.path.dirname(final)
            claimed = False
            try:
                os.makedirs(parent, exist_ok=True)
                # mkdir claims the name; the rename then replaces this empty folder.
                os.mkdir(final)
                claimed = True
                self._set(target_path=final)
                os.rename(self.incomplete, final)
                self.committed = True
            except Exception as exc:
                if claimed:
                    try:
                        os.rmdir(final)
                        self._set(target_path=None)
                    except Exception:
                        log.exception("could not undo the claim on %s", final)
                if isinstance(exc, OSError):
                    raise _Finish(
                        Outcome("failed", f"Cannot move the finished copy into place: {_reason(exc)}")
                    ) from exc
                raise
        rec.incomplete_path = None
        for directory in (parent, os.path.dirname(self.incomplete)):
            try:
                _fsync_dir(directory)
            except OSError as exc:
                log.warning("fsync of %s failed: %s", directory, exc)
                rec.warnings.append(f"Could not flush {directory}: {_reason(exc)}")


# ----- recovery -----


def _target_is_complete(store: Any, rec: ImportRecord) -> bool:
    """After a crash in the last step: is every copied file in the final folder?"""
    if not rec.target_path or not os.path.isdir(rec.target_path):
        return False
    copied = [e for e in store.files(rec.id) if e.status == "verified"]
    return bool(copied) and all(_has_size(os.path.join(rec.target_path, e.path), e.size) for e in copied)


def recover(store: Any, root: str | os.PathLike[str]) -> list[ImportRecord]:
    """Settles records left over by a crash or restart. Deletes nothing."""
    root_s = os.fspath(root)
    incomplete_root = os.path.join(root_s, INCOMPLETE)
    changed: list[ImportRecord] = []
    now = _now()

    for rec in store.running():
        # The record knows where its own work folder is, whatever the target root is now.
        folder = rec.incomplete_path or os.path.join(incomplete_root, rec.id)
        folder_exists = os.path.isdir(folder)
        if rec.state == "finalizing" and not folder_exists and _target_is_complete(store, rec):
            fields: dict[str, Any] = dict(
                state="finished", result="verified", finished_at=now, incomplete_path=None
            )
        else:
            fields = dict(
                state="finished",
                result="interrupted",
                finished_at=now,
                error="The service stopped before the import finished.",
                incomplete_path=folder if folder_exists else None,
            )
        store.update(rec.id, **fields)
        for key, value in fields.items():
            setattr(rec, key, value)
        changed.append(rec)

    try:
        names = sorted(os.listdir(incomplete_root))
    except OSError:
        names = []
    for name in names:
        folder = os.path.join(incomplete_root, name)
        if not os.path.isdir(folder) or os.path.islink(folder) or store.get(name) is not None:
            continue
        try:
            started = datetime.fromtimestamp(os.stat(folder).st_mtime, timezone.utc).astimezone()
        except OSError:
            started = now
        rec = ImportRecord(
            id=name,
            started_at=started,
            device="unknown",
            state="finished",
            result="interrupted",
            finished_at=now,
            error="Found a partial copy without a record; the service stopped before it finished.",
            incomplete_path=folder,
        )
        store.create(rec)
        changed.append(rec)
    if changed:
        log.info("recovered %d unfinished import(s)", len(changed))
    return changed
