"""Import history in SQLite: records, manifests and the lookups for dedup."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from .models import RESULTS, RUNNING_STATES, ImportRecord, ManifestEntry

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CHUNK = 1000
_MAX_FILE_MATCHES = 10

# Each entry upgrades the database by one version. Statements run in one
# transaction together with the version number.
_MIGRATIONS: list[list[str]] = [
    [
        """CREATE TABLE imports (
            id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            started_us INTEGER NOT NULL,
            device BLOB NOT NULL,
            state TEXT NOT NULL,
            result TEXT,
            finished_at TEXT,
            label BLOB, serial BLOB, camera BLOB, fs_type BLOB,
            fingerprint TEXT,
            files INTEGER NOT NULL,
            bytes INTEGER NOT NULL,
            excluded INTEGER NOT NULL,
            target_path BLOB,
            incomplete_path BLOB,
            error BLOB,
            warnings BLOB NOT NULL
        )""",
        "CREATE INDEX imports_started ON imports (started_us)",
        "CREATE INDEX imports_fingerprint ON imports (fingerprint)",
        """CREATE TABLE files (
            id INTEGER PRIMARY KEY,
            import_id TEXT NOT NULL REFERENCES imports (id),
            path BLOB NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            algorithm TEXT NOT NULL,
            checksum TEXT,
            status TEXT NOT NULL,
            existing_path BLOB,
            error BLOB
        )""",
        "CREATE INDEX files_import ON files (import_id, id)",
        "CREATE INDEX files_lookup ON files (checksum, size)",
    ],
]

_BLOB_FIELDS = ("device", "label", "serial", "camera", "fs_type", "target_path", "incomplete_path", "error")
_RECORD_FIELDS = tuple(f.name for f in fields(ImportRecord) if f.name != "id")


class FileError(NamedTuple):
    path: str
    error: str


def _enc(text: str | None) -> bytes | None:
    """Text to bytes so that names that are not valid UTF-8 survive (surrogateescape)."""
    if text is None:
        return None
    try:
        return text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return text.encode("utf-8", "replace")


def _dec(data: bytes | None) -> str | None:
    return None if data is None else bytes(data).decode("utf-8", "surrogateescape")


def _time(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Times must be timezone-aware.")
    return value.isoformat()


def _micros(value: datetime) -> int:
    return (value - _EPOCH) // timedelta(microseconds=1)


def _column(name: str, value: Any) -> Any:
    """Convert a record field to its column value."""
    if name in _BLOB_FIELDS:
        return _enc(value)
    if name in ("started_at", "finished_at"):
        return None if value is None else _time(value)
    if name == "warnings":
        return _enc(json.dumps(list(value), ensure_ascii=False))
    if name == "state" and value not in (*RUNNING_STATES, "finished"):
        raise ValueError(f"Unknown state {value!r}.")
    if name == "result" and value is not None and value not in RESULTS:
        raise ValueError(f"Unknown result {value!r}.")
    return value


def _record(row: sqlite3.Row) -> ImportRecord:
    values: dict[str, Any] = {}
    for name in ("id", *_RECORD_FIELDS):
        value = row[name]
        if name in _BLOB_FIELDS:
            value = _dec(value)
        elif name in ("started_at", "finished_at") and value is not None:
            value = datetime.fromisoformat(value)
        elif name == "warnings":
            value = json.loads(_dec(value))
        values[name] = value
    return ImportRecord(**values)


def _entry(row: sqlite3.Row) -> ManifestEntry:
    return ManifestEntry(
        path=_dec(row["path"]),
        size=row["size"],
        mtime_ns=row["mtime_ns"],
        algorithm=row["algorithm"],
        checksum=row["checksum"],
        status=row["status"],
        existing_path=_dec(row["existing_path"]),
        error=_dec(row["error"]),
    )


_READERS_KEPT = 8  # idle read connections that are kept open


class Store:
    """One write connection shared by all threads, guarded by a lock, and a pool of read connections.

    A commit waits for the disk (synchronous=FULL), and under a heavy copy that can take seconds. Reads
    must not queue behind it, because the status page reads the history on every poll. In WAL mode a
    reader sees the last committed state and never waits for the writer, so reads use their own
    connections and take no part in the write lock.
    """

    def __init__(self, path: str | os.PathLike) -> None:
        self._lock = threading.RLock()
        self._path = os.fspath(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._readers: list[sqlite3.Connection] = []
        self._readers_lock = threading.Lock()
        self._closed = False
        self._migrate()

    def close(self) -> None:
        with self._readers_lock:
            self._closed = True
            readers, self._readers = self._readers, []
        for reader in readers:
            reader.close()
        with self._lock:
            self._db.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """A read-only connection. Do not keep a cursor open after the block."""
        with self._readers_lock:
            db = self._readers.pop() if self._readers else None
        if db is None:
            db = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA query_only=ON")
        try:
            yield db
        except BaseException:
            db.close()
            raise
        with self._readers_lock:
            if not self._closed and len(self._readers) < _READERS_KEPT:
                self._readers.append(db)
                return
        db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _migrate(self) -> None:
        with self._tx() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(_MIGRATIONS):
                raise RuntimeError(
                    f"The history database is version {version}, newer than this service ({len(_MIGRATIONS)})."
                )
            for number in range(version, len(_MIGRATIONS)):
                for statement in _MIGRATIONS[number]:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {number + 1}")

    # ------------------------------------------------------------ records

    def create(self, record: ImportRecord) -> None:
        values = {name: _column(name, getattr(record, name)) for name in ("id", *_RECORD_FIELDS)}
        values["started_us"] = _micros(record.started_at)
        names = ", ".join(values)
        marks = ", ".join(f":{n}" for n in values)
        with self._tx() as db:
            db.execute(f"INSERT INTO imports ({names}) VALUES ({marks})", values)

    def update(self, id: str, **changes: Any) -> None:
        unknown = set(changes) - set(_RECORD_FIELDS)
        if unknown:
            raise TypeError(f"Cannot update {', '.join(sorted(unknown))}.")
        if not changes:
            return
        values = {name: _column(name, value) for name, value in changes.items()}
        if "started_at" in changes:
            values["started_us"] = _micros(changes["started_at"])
        assignments = ", ".join(f"{n} = :{n}" for n in values)
        with self._tx() as db:
            cursor = db.execute(f"UPDATE imports SET {assignments} WHERE id = :_id", {**values, "_id": id})
            if cursor.rowcount == 0:
                raise KeyError(id)

    def get(self, id: str) -> ImportRecord | None:
        with self._read() as db:
            row = db.execute("SELECT * FROM imports WHERE id = ?", (id,)).fetchone()
        return None if row is None else _record(row)

    def list(self, result: str | None = None, limit: int = 50, offset: int = 0) -> tuple[list[ImportRecord], int]:
        """Newest first, with the total number of matches."""
        where, args = ("WHERE result = ?", (result,)) if result is not None else ("", ())
        with self._read() as db:
            total = db.execute(f"SELECT COUNT(*) FROM imports {where}", args).fetchone()[0]
            rows = db.execute(
                f"SELECT * FROM imports {where} ORDER BY started_us DESC, rowid DESC LIMIT ? OFFSET ?",
                (*args, max(limit, 0), max(offset, 0)),
            ).fetchall()
        return [_record(r) for r in rows], total

    def running(self) -> list[ImportRecord]:
        """Records without a result, oldest first."""
        with self._read() as db:
            rows = db.execute(
                "SELECT * FROM imports WHERE result IS NULL ORDER BY started_us, rowid"
            ).fetchall()
        return [_record(r) for r in rows]

    def last_medium(self) -> ImportRecord | None:
        """The newest record of any result."""
        with self._read() as db:
            row = db.execute("SELECT * FROM imports ORDER BY started_us DESC, rowid DESC LIMIT 1").fetchone()
        return None if row is None else _record(row)

    def find_verified_by_fingerprint(self, fp: str) -> ImportRecord | None:
        with self._read() as db:
            row = db.execute(
                "SELECT * FROM imports WHERE result = 'verified' AND fingerprint = ? "
                "ORDER BY started_us DESC, rowid DESC LIMIT 1",
                (fp,),
            ).fetchone()
        return None if row is None else _record(row)

    def target_name_used(self, rel: str) -> bool:
        """True if an import has, or is about to have, a target folder with this name.

        The name is compared with the end of each stored target path, so it
        works without knowing the target root. A false positive only costs a
        higher sequence number.
        """
        tail = _enc(rel.strip("/"))
        if not tail:
            return False
        suffix = b"/" + tail
        with self._read() as db:
            row = db.execute(
                "SELECT 1 FROM imports WHERE target_path = ? OR substr(target_path, -?) = ? LIMIT 1",
                (tail, len(suffix), suffix),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------ manifest

    def add_files(self, import_id: str, entries: list[ManifestEntry]) -> None:
        rows = [
            (
                import_id,
                _enc(e.path),
                e.size,
                e.mtime_ns,
                e.algorithm,
                e.checksum,
                e.status,
                _enc(e.existing_path),
                _enc(e.error),
            )
            for e in entries
        ]
        with self._tx() as db:
            db.executemany(
                "INSERT INTO files (import_id, path, size, mtime_ns, algorithm, checksum, status, existing_path, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def files(self, import_id: str) -> Iterator[ManifestEntry]:
        """All entries in insertion order. Reads in chunks so a slow consumer does not block writers."""
        last = 0
        while True:
            with self._read() as db:
                rows = db.execute(
                    "SELECT * FROM files WHERE import_id = ? AND id > ? ORDER BY id LIMIT ?",
                    (import_id, last, _CHUNK),
                ).fetchall()
            for row in rows:
                yield _entry(row)
            if len(rows) < _CHUNK:
                return
            last = rows[-1]["id"]

    def count_files(self, import_id: str) -> int:
        with self._read() as db:
            return db.execute("SELECT COUNT(*) FROM files WHERE import_id = ?", (import_id,)).fetchone()[0]

    def file_errors(self, import_id: str) -> list[FileError]:
        with self._read() as db:
            rows = db.execute(
                "SELECT path, error FROM files WHERE import_id = ? AND status = 'failed' ORDER BY id",
                (import_id,),
            ).fetchall()
        return [FileError(_dec(r["path"]), _dec(r["error"]) or "") for r in rows]

    def find_file(
        self, algorithm: str, checksum: str, size: int, *, root: str | os.PathLike | None = None
    ) -> list[str]:
        """Locations of files with this checksum in verified imports, newest import first.

        With `root`, only imports below it count and the paths are relative to
        it. Without, the paths are absolute. At most a few are returned.
        """
        prefix = b""
        if root is not None:
            prefix = (_enc(os.fspath(root)).rstrip(b"/")) + b"/"
        with self._read() as db:
            rows = db.execute(
                "SELECT i.target_path AS target, f.path AS path FROM files f JOIN imports i ON i.id = f.import_id "
                "WHERE f.checksum = ? AND f.size = ? AND f.algorithm = ? AND f.status = 'verified' "
                "AND i.result = 'verified' AND i.target_path IS NOT NULL "
                "AND substr(i.target_path, 1, ?) = ? "
                "ORDER BY i.started_us DESC, f.id DESC LIMIT ?",
                (checksum, size, algorithm, len(prefix), prefix, _MAX_FILE_MATCHES),
            ).fetchall()
        found = []
        for row in rows:
            target = bytes(row["target"])
            if root is not None:
                target = target[len(prefix) :]
            found.append(_dec(target + b"/" + bytes(row["path"])))
        return found
