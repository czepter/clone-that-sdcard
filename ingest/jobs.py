"""Queue of imports and the worker threads that run them."""

from __future__ import annotations

import dataclasses
import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from .devices import HostInUse
from .models import CancelToken, Disk, Event, ImportRecord

log = logging.getLogger(__name__)

MEMORY = 100  # media whose newest import is remembered


@dataclasses.dataclass
class _Job:
    record: ImportRecord
    disk: Disk
    token: CancelToken = dataclasses.field(default_factory=CancelToken)
    thread: threading.Thread | None = None
    started: float | None = None  # monotonic, when the job left the queue


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _new_id() -> str:
    return f"{_now():%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"


class JobManager:
    def __init__(
        self,
        config_store: Any,
        store: Any,
        importer: Any,
        emit: Callable[[Event], None],
        in_use: Callable[[Disk], bool] | None = None,
    ) -> None:
        self._config_store = config_store
        self._store = store
        self._importer = importer
        self._emit = emit
        self._in_use = in_use  # True if the host has the disk open
        self._lock = threading.Lock()
        self._pending: deque[_Job] = deque()
        self._running: list[_Job] = []
        self._closed = False
        # By medium identity: the newest import of it, and why one could not be created.
        self._imports: dict[tuple, str] = {}
        self._start_errors: dict[tuple, str] = {}
        # Finished records that the history could not store yet: the page shows them, and they are written later.
        self._unsaved: dict[str, ImportRecord] = {}
        self._host_use: dict[tuple, bool] = {}  # media the host is using: not imported, checked again later
        self.retry_every = 3.0  # seconds between the retries that the page polls trigger
        self._last_try = float("-inf")
        self._failed_logged: set[str] = set()

    # ----- entry points for the watcher and the web UI -----

    def on_insert(self, disk: Disk) -> None:
        """Queues the import of a medium. Raises if no record can be made, so that the watcher tries again."""
        self._write_unsaved(force=True)
        with self._lock:
            if self._closed:
                return
            if any(self._same_medium(job.disk, disk) for job in (*self._pending, *self._running)):
                log.info("%s is already queued or running", disk.path)
                return
        if self._host_is_using(disk):
            # No import and no failure: the watcher asks again, and the import starts once the host lets go.
            raise HostInUse(disk.path)
        with self._lock:
            if self._closed:
                return
        record = ImportRecord(
            id=_new_id(),
            started_at=_now(),
            device=disk.path,
            serial=disk.serial,
        )
        # The history write waits for the disk. It must not run under the lock: the status page needs the lock
        # on every poll, and a commit during a heavy copy can take seconds. Only the watcher thread gets here.
        try:
            self._store.create(record)
        except Exception as exc:
            with self._lock:
                first = disk.identity not in self._start_errors
                reason = f"{type(exc).__name__}: {exc}"
                message = (
                    "The import could not be started because the history cannot be written "
                    f"({reason}). It is tried again every few seconds."
                )
                self._start_errors[disk.identity] = message
            if first:
                log.exception("could not create the record for %s", disk.path)
                record.state, record.result, record.error = "finished", "failed", message
                record.finished_at = _now()
                self._send("failed", record)
            raise
        job = _Job(record, disk)
        with self._lock:
            closed = self._closed
            if not closed:
                self._start_errors.pop(disk.identity, None)
                self._imports[disk.identity] = record.id
                while len(self._imports) > MEMORY:
                    del self._imports[next(iter(self._imports))]
                self._pending.append(job)
        if closed:
            self._finish_unstarted(job, "interrupted", "The service stopped before the import started.")
            return
        self._schedule()

    def _host_is_using(self, disk: Disk) -> bool:
        busy = False
        if self._in_use is not None:
            try:
                busy = bool(self._in_use(disk))
            except Exception:
                log.exception("could not check whether the host uses %s", disk.path)
        with self._lock:
            known = disk.identity in self._host_use
            if busy:
                self._host_use[disk.identity] = True
                while len(self._host_use) > MEMORY:
                    del self._host_use[next(iter(self._host_use))]
            else:
                self._host_use.pop(disk.identity, None)
        if busy and not known:
            log.warning("%s is in use by the host (mounted, or part of a pool or RAID), so it is not imported", disk.path)
        return busy

    def host_use(self, disk: Disk) -> bool:
        """True while the host uses this disk and it has not been imported."""
        with self._lock:
            return disk.identity in self._host_use

    def unsaved_record(self, disk: Disk) -> ImportRecord | None:
        """The finished record of the newest import of this medium if the history still lacks its result."""
        self._write_unsaved()
        with self._lock:
            import_id = self._imports.get(disk.identity)
            record = self._unsaved.get(import_id) if import_id else None
            return dataclasses.replace(record, warnings=list(record.warnings)) if record else None

    def medium_info(self, disk: Disk) -> tuple[str | None, str | None]:
        """The id of the newest import of this medium, and the reason one could not be started."""
        self._write_unsaved()
        with self._lock:
            return self._imports.get(disk.identity), self._start_errors.get(disk.identity)

    def on_remove(self, disk: Disk) -> None:
        dropped: list[_Job] = []
        with self._lock:
            for job in list(self._pending):
                if self._same_medium(job.disk, disk):
                    self._pending.remove(job)
                    dropped.append(job)
            for job in self._running:
                if self._same_medium(job.disk, disk):
                    job.token.cancel("removed")
        for job in dropped:
            self._finish_unstarted(job, "aborted", "The medium was removed before the import started.")

    def cancel(self, import_id: str) -> bool:
        """Stops a queued or running import. False if there is none with this id."""
        dropped: _Job | None = None
        with self._lock:
            for job in self._pending:
                if job.record.id == import_id:
                    self._pending.remove(job)
                    dropped = job
                    break
            else:
                for job in self._running:
                    if job.record.id == import_id:
                        job.token.cancel("cancelled")
                        return True
                return False
        self._finish_unstarted(dropped, "aborted", "The import was cancelled.")
        return True

    def status(self) -> dict[str, Any]:
        self._write_unsaved()
        with self._lock:
            jobs = [*self._running, *self._pending]
        items = [self._describe(job) for job in jobs]
        if not items:
            return {"jobs": []}  # no state: the caller knows idle from error
        states = {item["state"] for item in items}
        return {"state": "verifying" if states == {"verifying"} else "copying", "jobs": items}

    def shutdown(self, timeout: float = 8.0) -> None:
        """Stops all jobs. Their records end as interrupted."""
        try:
            self._shutdown(timeout)
        finally:
            self._write_unsaved(force=True)

    def _shutdown(self, timeout: float) -> None:
        with self._lock:
            self._closed = True
            dropped = list(self._pending)
            self._pending.clear()
            running = list(self._running)
            for job in running:
                job.token.cancel("shutdown")
        for job in dropped:
            self._finish_unstarted(job, "interrupted", "The service stopped before the import started.")
        deadline = time.monotonic() + timeout
        for job in running:
            if job.thread is not None:
                job.thread.join(max(0.0, deadline - time.monotonic()))
                if job.thread.is_alive():
                    log.error("import %s did not stop in time", job.record.id)

    # ----- scheduling -----

    @staticmethod
    def _same_medium(a: Disk, b: Disk) -> bool:
        return a.name == b.name and a.diskseq == b.diskseq

    def _schedule(self) -> None:
        while True:
            with self._lock:
                limit = max(1, self._config_store.current.queue.parallel)
                if self._closed or not self._pending or len(self._running) >= limit:
                    return
                job = self._pending.popleft()
                job.started = time.monotonic()
                self._running.append(job)
                job.thread = threading.Thread(
                    target=self._work, args=(job,), name=f"import-{job.record.id}", daemon=True
                )
                job.thread.start()

    def _work(self, job: _Job) -> None:
        try:
            # The job keeps the settings it starts with.
            cfg = self._config_store.current
            self._importer.run(job.record, job.disk, cfg, job.token)
        except BaseException as exc:
            log.exception("import %s raised", job.record.id)
            self._record_crash(job, exc)
        finally:
            self._check_stored(job.record)
            with self._lock:
                self._running.remove(job)
            self._schedule()

    def _check_stored(self, record: ImportRecord) -> None:
        """The importer ends each job with a result. If the history lacks it, keep it here and retry."""
        if record.result is None:
            self._write_unsaved(force=True)
            return
        try:
            stored = self._store.get(record.id)
            if stored is not None and stored.result is not None:
                self._write_unsaved(force=True)
                return
        except Exception:
            log.exception("could not read the stored record of %s", record.id)
        with self._lock:
            self._unsaved[record.id] = record
        self._write_unsaved(force=True)

    def _write_unsaved(self, force: bool = False) -> None:
        """Try to store the results that are still missing. A poll retries at most every `retry_every` seconds."""
        with self._lock:
            now = time.monotonic()
            if not self._unsaved or (not force and now - self._last_try < self.retry_every):
                return
            self._last_try = now
            waiting = list(self._unsaved.values())
        for record in waiting:
            fields = {f.name: getattr(record, f.name) for f in dataclasses.fields(record) if f.name != "id"}
            try:
                self._store.update(record.id, **fields)
            except Exception:
                with self._lock:
                    first = record.id not in self._failed_logged
                    self._failed_logged.add(record.id)
                if first:
                    log.warning("could not write the result of %s to the history yet", record.id, exc_info=True)
                else:
                    log.debug("still cannot write the result of %s to the history", record.id, exc_info=True)
                continue
            with self._lock:
                self._unsaved.pop(record.id, None)
                self._failed_logged.discard(record.id)
            log.info("the result of %s is now in the history", record.id)

    def _record_crash(self, job: _Job, exc: BaseException) -> None:
        """The importer should never raise. If it does, the job still gets a result."""
        record = job.record
        if record.result is None:
            record.state = "finished"
            record.result = "failed"
            record.finished_at = _now()
            record.error = f"Unexpected error: {type(exc).__name__}: {exc}"
            self._persist(
                record, state=record.state, result=record.result,
                finished_at=record.finished_at, error=record.error,
            )
            self._send("failed", record)

    def _finish_unstarted(self, job: _Job, result: str, error: str) -> None:
        record = job.record
        record.state = "finished"
        record.result = result
        record.finished_at = _now()
        record.error = error
        self._persist(
            record, state=record.state, result=result, finished_at=record.finished_at, error=error
        )
        self._send(result, record)

    def _persist(self, record: ImportRecord, **fields: Any) -> None:
        try:
            self._store.update(record.id, **fields)
        except Exception:
            log.exception("could not record the result of %s", record.id)
            if record.result is not None:
                with self._lock:
                    self._unsaved[record.id] = record

    def _send(self, kind: str, record: ImportRecord) -> None:
        try:
            self._emit(Event(kind, dataclasses.replace(record, warnings=list(record.warnings))))
        except Exception:
            log.exception("emit failed")

    # ----- status -----

    @staticmethod
    def _describe(job: _Job) -> dict[str, Any]:
        record = job.record
        p = job.token.progress
        eta: int | None = None
        if job.started is not None and p.bytes_total:
            fraction = (p.bytes_done + p.bytes_verified) / (2 * p.bytes_total)
            if 0 < fraction < 1:
                elapsed = time.monotonic() - job.started
                eta = round(elapsed * (1 - fraction) / fraction)
        return {
            "id": record.id,
            "state": record.state,
            "device": record.device,
            "label": record.label,
            "serial": record.serial,
            "files_total": p.files_total,
            "files_done": p.files_done,
            "bytes_total": p.bytes_total,
            "bytes_done": p.bytes_done,
            "bytes_verified": p.bytes_verified,
            "eta_seconds": eta,
            "started_at": record.started_at.isoformat(),
        }
