"""Types shared between modules. See docs/design.md."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime

RESULTS = ("verified", "failed", "aborted", "already_imported", "interrupted")
RUNNING_STATES = ("queued", "preparing", "copying", "verifying", "finalizing")


@dataclass(frozen=True)
class Partition:
    name: str  # kernel name, e.g. "sdb1"
    path: str  # device node, e.g. "/dev/sdb1"
    number: int | None  # None if the file system covers the whole disk
    size: int  # bytes
    fs_type: str | None = None
    label: str | None = None
    uuid: str | None = None


@dataclass(frozen=True)
class Disk:
    name: str
    path: str
    size: int
    bus: str
    removable: bool
    diskseq: int | None
    serial: str | None
    partitions: tuple[Partition, ...] = ()

    @property
    def identity(self) -> tuple[str, int | None, int]:
        return (self.name, self.diskseq, self.size)


@dataclass(frozen=True)
class SourceFile:
    path: str  # relative to the medium root, surrogateescape
    size: int
    mtime_ns: int


@dataclass
class ManifestEntry:
    path: str
    size: int
    mtime_ns: int
    algorithm: str
    checksum: str | None = None
    status: str = "verified"  # verified | deduplicated | failed
    existing_path: str | None = None  # relative to target root, for deduplicated files
    error: str | None = None


@dataclass
class ImportRecord:
    id: str
    started_at: datetime  # always timezone-aware
    device: str  # e.g. "/dev/sdb"
    state: str = "queued"  # one of RUNNING_STATES, or "finished"
    result: str | None = None  # one of RESULTS once finished
    finished_at: datetime | None = None
    label: str | None = None
    serial: str | None = None
    camera: str | None = None
    fs_type: str | None = None
    fingerprint: str | None = None
    files: int = 0
    bytes: int = 0
    excluded: int = 0
    target_path: str | None = None  # absolute
    incomplete_path: str | None = None  # absolute, only while the folder exists
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Event:
    kind: str  # started | progress | verified | failed | aborted | already_imported | interrupted
    record: ImportRecord  # a copy, safe to read from other threads
    percent: int | None = None
    failed_files: tuple[str, ...] = ()


@dataclass
class Progress:
    files_total: int = 0
    files_done: int = 0
    bytes_total: int = 0
    bytes_done: int = 0
    bytes_verified: int = 0


class CancelToken:
    """Set once, from any thread. The first reason wins."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self.reason: str | None = None  # removed | cancelled | shutdown
        self.progress = Progress()

    def cancel(self, reason: str) -> None:
        with self._lock:
            if not self._event.is_set():
                self.reason = reason
                self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout)
