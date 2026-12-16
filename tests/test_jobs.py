"""JobManager tests: scheduling, removal, cancel, shutdown, and one run with the real importer."""

import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ingest import config, devices, importer, jobs
from ingest.importer import Importer
from ingest.jobs import JobManager
from ingest.models import Disk
from ingest.store import Store


def make_disk(name="sdb", seq=1, serial=None):
    return Disk(name, f"/dev/{name}", 1000, "usb", True, seq, serial or f"S-{name}")


def wait_for(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.005)
    return False


class FakeConfigStore:
    def __init__(self, parallel=1):
        self.current = SimpleNamespace(queue=SimpleNamespace(parallel=parallel), tag=0)


class FakeImporter:
    """Blocks each job on its own gate until released, like a long copy."""

    def __init__(self, store):
        self.store = store
        self.started: list[str] = []
        self.configs: dict[str, object] = {}
        self.tokens = {}
        self.gates: dict[str, threading.Event] = {}
        self.auto_release = False
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.raise_for: set[str] = set()
        self.ignore_cancel = False

    def gate(self, device):
        return self.gates.setdefault(device, threading.Event())

    def run(self, record, disk, cfg, cancel):
        with self.lock:
            self.started.append(disk.name)
            self.configs[disk.name] = cfg
            self.tokens[disk.name] = cancel
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            record.state = "copying"
            self.store.update(record.id, state="copying")
            if disk.name in self.raise_for:
                raise RuntimeError("importer bug")
            gate = self.gate(disk.name)
            while not (self.auto_release or gate.is_set()):
                if cancel.cancelled and not self.ignore_cancel:
                    break
                time.sleep(0.002)
            result = {"removed": "aborted", "cancelled": "aborted", "shutdown": "interrupted"}.get(
                cancel.reason, "verified"
            )
            record.state, record.result = "finished", result
            record.finished_at = datetime.now(timezone.utc)
            self.store.update(record.id, state="finished", result=result, finished_at=record.finished_at)
            return record
        finally:
            with self.lock:
                self.active -= 1


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / "h.db")
    cfg = FakeConfigStore()
    imp = FakeImporter(store)
    events = []
    manager = JobManager(cfg, store, imp, events.append)
    yield SimpleNamespace(store=store, cfg=cfg, imp=imp, events=events, manager=manager)
    imp.auto_release = True
    manager.shutdown(timeout=2)


def records(store):
    return {r.device: r for r in store.list(limit=100)[0]}


def test_insert_creates_a_queued_record_and_runs_the_job(setup):
    s = setup
    s.manager.on_insert(make_disk("sdb", serial="SER9"))
    assert wait_for(lambda: s.imp.started == ["sdb"])
    # The fake importer records "started" before it writes the state, and a read no longer waits for a write.
    assert wait_for(lambda: records(s.store)["/dev/sdb"].state == "copying")
    rec = records(s.store)["/dev/sdb"]
    assert rec.serial == "SER9" and rec.started_at.tzinfo is not None and rec.id
    s.imp.gate("sdb").set()
    assert wait_for(lambda: s.store.get(rec.id).result == "verified")
    assert wait_for(lambda: s.manager.status() == {"jobs": []})


def test_the_record_exists_before_the_job_starts(setup):
    s = setup
    seen = []
    real_run = s.imp.run

    def run(record, disk, cfg, cancel):
        stored = s.store.get(record.id)
        seen.append((stored.state, stored.device))
        return real_run(record, disk, cfg, cancel)

    s.imp.run = run
    s.imp.auto_release = True
    s.manager.on_insert(make_disk())
    assert wait_for(lambda: seen)
    assert seen == [("queued", "/dev/sdb")]


def test_one_at_a_time_in_order(setup):
    s = setup
    for name in ("sda", "sdb", "sdc"):
        s.manager.on_insert(make_disk(name))
    assert wait_for(lambda: s.imp.started == ["sda"])
    time.sleep(0.05)
    assert s.imp.started == ["sda"]
    status = s.manager.status()
    assert [(j["device"], j["state"]) for j in status["jobs"]] == [
        ("/dev/sda", "copying"), ("/dev/sdb", "queued"), ("/dev/sdc", "queued"),
    ]
    s.imp.gate("sda").set()
    assert wait_for(lambda: s.imp.started == ["sda", "sdb"])
    s.imp.gate("sdb").set()
    s.imp.gate("sdc").set()
    assert wait_for(lambda: s.imp.started == ["sda", "sdb", "sdc"])
    assert wait_for(lambda: s.manager.status()["jobs"] == [])
    assert s.imp.max_active == 1


def test_parallel_limit(setup):
    s = setup
    s.cfg.current.queue.parallel = 2
    for name in ("sda", "sdb", "sdc", "sdd"):
        s.manager.on_insert(make_disk(name))
    assert wait_for(lambda: len(s.imp.started) == 2)
    time.sleep(0.05)
    assert len(s.imp.started) == 2
    s.imp.gate(s.imp.started[0]).set()
    assert wait_for(lambda: len(s.imp.started) == 3)
    s.imp.auto_release = True
    assert wait_for(lambda: s.manager.status()["jobs"] == [])
    assert s.imp.max_active == 2


def test_a_changed_limit_applies_to_the_next_job(setup):
    s = setup
    s.manager.on_insert(make_disk("sda"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    s.cfg.current.queue.parallel = 2  # raised while sda runs
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: s.imp.started == ["sda", "sdb"])  # starts at once, sda keeps running
    s.cfg.current.queue.parallel = 1  # lowered with two running
    s.manager.on_insert(make_disk("sdc"))
    time.sleep(0.05)
    assert s.imp.started == ["sda", "sdb"]
    s.imp.gate("sda").set()
    time.sleep(0.05)
    assert s.imp.started == ["sda", "sdb"]  # one still running, limit is one
    s.imp.gate("sdb").set()
    assert wait_for(lambda: s.imp.started == ["sda", "sdb", "sdc"])


def test_a_job_keeps_the_config_it_started_with(setup):
    s = setup
    s.manager.on_insert(make_disk("sda"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    first = s.cfg.current
    s.cfg.current = SimpleNamespace(queue=SimpleNamespace(parallel=1), tag=1)  # settings saved mid-import
    assert s.imp.configs["sda"] is first
    s.imp.gate("sda").set()
    assert wait_for(lambda: "sdb" in s.imp.configs)
    assert s.imp.configs["sdb"].tag == 1  # queued jobs take the settings current at their start


def test_the_same_medium_is_not_queued_twice(setup):
    s = setup
    s.manager.on_insert(make_disk("sda", seq=3))
    s.manager.on_insert(make_disk("sda", seq=3))
    assert wait_for(lambda: s.imp.started == ["sda"])
    assert s.store.list(limit=10)[1] == 1
    s.manager.on_insert(make_disk("sda", seq=4))  # a new card in the same reader
    assert s.store.list(limit=10)[1] == 2


def test_removal_cancels_a_running_job(setup):
    s = setup
    s.manager.on_insert(make_disk("sda", seq=5))
    s.manager.on_insert(make_disk("sdb", seq=6))
    assert wait_for(lambda: s.imp.started == ["sda"])
    s.manager.on_remove(make_disk("sdb", seq=99))  # another medium: nothing happens
    s.manager.on_remove(make_disk("sda", seq=99))  # same name, other card: nothing happens
    time.sleep(0.03)
    assert not s.imp.tokens["sda"].cancelled
    s.manager.on_remove(make_disk("sda", seq=5))
    assert s.imp.tokens["sda"].cancelled and s.imp.tokens["sda"].reason == "removed"
    assert wait_for(lambda: records(s.store)["/dev/sda"].result == "aborted")


def test_removal_drops_a_queued_job_as_aborted(setup):
    s = setup
    s.manager.on_insert(make_disk("sda"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    s.manager.on_remove(make_disk("sdb"))
    rec = records(s.store)["/dev/sdb"]
    assert (rec.state, rec.result) == ("finished", "aborted") and rec.finished_at and rec.error
    assert [e.kind for e in s.events] == ["aborted"] and s.events[0].record.id == rec.id
    s.imp.auto_release = True
    assert wait_for(lambda: s.manager.status()["jobs"] == [])
    assert s.imp.started == ["sda"]  # sdb never ran


def test_cancel(setup):
    s = setup
    s.manager.on_insert(make_disk("sda"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    ids = {r.device: r.id for r in s.store.list(limit=10)[0]}
    assert s.manager.cancel("nope") is False
    assert s.manager.cancel(ids["/dev/sdb"]) is True  # queued
    assert s.store.get(ids["/dev/sdb"]).result == "aborted"
    assert s.manager.cancel(ids["/dev/sdb"]) is False  # already gone
    assert s.manager.cancel(ids["/dev/sda"]) is True  # running
    assert s.imp.tokens["sda"].reason == "cancelled"
    assert wait_for(lambda: s.store.get(ids["/dev/sda"]).result == "aborted")
    assert wait_for(lambda: s.manager.status()["jobs"] == [])
    assert s.manager.cancel(ids["/dev/sda"]) is False  # finished


def test_shutdown_interrupts_running_and_queued_jobs(setup):
    s = setup
    s.manager.on_insert(make_disk("sda"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    started = time.monotonic()
    s.manager.shutdown()
    assert time.monotonic() - started < 3
    recs = records(s.store)
    assert recs["/dev/sda"].result == "interrupted"
    assert recs["/dev/sdb"].result == "interrupted" and recs["/dev/sdb"].state == "finished"
    assert s.imp.started == ["sda"]
    assert s.imp.tokens["sda"].reason == "shutdown"
    s.manager.on_insert(make_disk("sdc"))  # nothing starts after shutdown
    time.sleep(0.05)
    assert s.imp.started == ["sda"] and s.store.list(limit=10)[1] == 2
    assert s.manager.status() == {"jobs": []}


def test_shutdown_does_not_wait_forever_for_a_stuck_job(setup):
    s = setup
    s.imp.ignore_cancel = True
    s.manager.on_insert(make_disk("sda"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    started = time.monotonic()
    s.manager.shutdown(timeout=0.3)
    assert 0.25 < time.monotonic() - started < 2
    # The record is still unfinished, so the next start marks it interrupted.
    assert records(s.store)["/dev/sda"].result is None


def test_an_importer_that_raises_still_leaves_a_result_and_a_free_slot(setup):
    s = setup
    s.imp.raise_for = {"sda"}
    s.manager.on_insert(make_disk("sda"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: records(s.store).get("/dev/sda") and records(s.store)["/dev/sda"].result == "failed")
    rec = records(s.store)["/dev/sda"]
    assert "importer bug" in rec.error and rec.state == "finished"
    assert s.events[0].kind == "failed" and s.events[0].record.id == rec.id
    assert wait_for(lambda: s.imp.started == ["sda", "sdb"])  # the queue moves on
    s.imp.auto_release = True


def test_store_failure_on_insert_is_reported_once_and_retried(setup, monkeypatch):
    s = setup
    disk = make_disk("sda")
    real_create = s.store.create
    attempts = []

    def broken(record):
        attempts.append(record.id)
        raise RuntimeError("disk full")

    monkeypatch.setattr(s.store, "create", broken)
    for _ in range(3):
        with pytest.raises(RuntimeError):  # the watcher sees this and tries again later
            s.manager.on_insert(disk)
    assert s.manager.status() == {"jobs": []} and s.imp.started == []
    # The person is told, once, that this card is not being imported.
    assert [e.kind for e in s.events] == ["failed"]
    failed = s.events[0].record
    assert failed.device == "/dev/sda" and "history cannot be written" in failed.error and "disk full" in failed.error
    assert s.manager.medium_info(disk) == (None, failed.error)

    monkeypatch.setattr(s.store, "create", real_create)
    s.manager.on_insert(disk)
    assert wait_for(lambda: s.imp.started == ["sda"])
    import_id, error = s.manager.medium_info(disk)
    assert error is None and import_id == records(s.store)["/dev/sda"].id
    assert [e.kind for e in s.events] == ["failed"]  # no second message for the retries


def test_medium_info_follows_the_medium_not_the_device_name(setup):
    s = setup
    s.imp.auto_release = True
    first, second = make_disk("sda", seq=1), make_disk("sda", seq=2)
    s.manager.on_insert(first)
    assert wait_for(lambda: s.manager.medium_info(first)[0] is not None)
    assert s.manager.medium_info(second) == (None, None)
    s.manager.on_insert(second)
    assert s.manager.medium_info(first)[0] != s.manager.medium_info(second)[0]


def test_emit_failure_does_not_stop_the_queue(setup):
    s = setup

    def broken(event):
        raise RuntimeError("listener")

    s.manager._emit = broken
    s.manager.on_insert(make_disk("sda"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    s.manager.on_remove(make_disk("sdb"))  # emits "aborted" into the broken listener
    assert records(s.store)["/dev/sdb"].result == "aborted"


def test_status_describes_jobs(setup):
    s = setup
    s.manager.on_insert(make_disk("sda", serial="SER1"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: s.imp.started == ["sda"])
    token = s.imp.tokens["sda"]
    token.progress.files_total, token.progress.files_done = 10, 4
    token.progress.bytes_total, token.progress.bytes_done, token.progress.bytes_verified = 1000, 500, 300
    status = s.manager.status()
    assert status["state"] == "copying"
    job, queued = status["jobs"]
    assert set(job) == {
        "id", "state", "device", "label", "serial", "files_total", "files_done",
        "bytes_total", "bytes_done", "bytes_verified", "eta_seconds", "started_at",
    }
    assert job["serial"] == "SER1" and job["files_total"] == 10 and job["bytes_verified"] == 300
    assert isinstance(job["eta_seconds"], int) and job["eta_seconds"] >= 0
    assert datetime.fromisoformat(job["started_at"]).utcoffset() is not None
    assert queued["state"] == "queued" and queued["eta_seconds"] is None and queued["files_total"] == 0


def test_status_state_follows_the_jobs(setup):
    s = setup
    s.cfg.current.queue.parallel = 2
    assert "state" not in s.manager.status()
    s.manager.on_insert(make_disk("sda"))
    s.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: len(s.imp.started) == 2)
    for job in list(s.manager._running):
        job.record.state = "verifying"
    assert s.manager.status()["state"] == "verifying"
    next(iter(s.manager._running)).record.state = "copying"
    assert s.manager.status()["state"] == "copying"


def test_many_inserts_and_removals_do_not_deadlock_or_exceed_the_limit(setup):
    s = setup
    s.cfg.current.queue.parallel = 3
    s.imp.auto_release = True
    disks = [make_disk(f"sd{i}", seq=i) for i in range(40)]

    def insert_all(chunk):
        for disk in chunk:
            s.manager.on_insert(disk)

    threads = [threading.Thread(target=insert_all, args=(disks[i::4],)) for i in range(4)]
    remover = threading.Thread(target=lambda: [s.manager.on_remove(d) for d in disks[::5]])
    for t in threads:
        t.start()
    remover.start()
    for t in (*threads, remover):
        t.join(10)
    assert wait_for(lambda: s.manager.status()["jobs"] == [], 15)
    assert s.imp.max_active <= 3
    recs, total = s.store.list(limit=100)
    assert total == 40 and all(r.state == "finished" and r.result for r in recs)


# ----- with the real importer -----


class DirMounter:
    def __init__(self, paths):
        self.paths = paths

    @contextmanager
    def mounted(self, disk):
        yield SimpleNamespace(path=self.paths[disk.name], partition=None, fs_type="exfat", label=disk.name, uuid=None)


@pytest.fixture
def real(tmp_path, monkeypatch):
    present = {"sda": True, "sdb": True}
    monkeypatch.setattr(devices, "present", lambda paths, disk: present[disk.name])
    store = Store(tmp_path / "h.db")
    target = tmp_path / "target"
    target.mkdir()
    media = {}
    for name in present:
        media[name] = tmp_path / name
        (media[name] / "DCIM").mkdir(parents=True)
        for i in range(3):
            (media[name] / "DCIM" / f"{name}_{i}.bin").write_bytes(os.urandom(100_000) + bytes([i]))
    raw = {"target": {"root": str(target), "reserve_gb": 0}, "queue": {"parallel": 2}}
    cfg = SimpleNamespace(current=config.parse(raw))
    events = []
    imp = Importer(store, DirMounter(media), None, events.append)
    manager = JobManager(cfg, store, imp, events.append)
    yield SimpleNamespace(store=store, target=target, media=media, manager=manager, events=events, present=present)
    manager.shutdown(timeout=5)


def test_two_real_imports_in_parallel(real):
    real.manager.on_insert(make_disk("sda"))
    real.manager.on_insert(make_disk("sdb"))
    assert wait_for(lambda: real.manager.status()["jobs"] == [] and real.store.list()[1] == 2, 20)
    recs = real.store.list()[0]
    assert [r.result for r in recs] == ["verified", "verified"]
    assert len({r.target_path for r in recs}) == 2
    for rec in recs:
        name = rec.label
        copied = sorted(os.listdir(os.path.join(rec.target_path, "DCIM")))
        assert copied == [f"{name}_{i}.bin" for i in range(3)]
        for f in copied:
            assert (real.media[name] / "DCIM" / f).read_bytes() == open(os.path.join(rec.target_path, "DCIM", f), "rb").read()
    assert [e.kind for e in real.events].count("verified") == 2


def test_real_import_removed_mid_copy_is_aborted_and_cleaned(real, monkeypatch):
    seen = threading.Event()
    release = threading.Event()
    real_readv = os.readv

    def slow(fd, bufs):
        if os.readlink(f"/proc/self/fd/{fd}").startswith(str(real.media["sda"])):
            seen.set()
            release.wait(10)
        return real_readv(fd, bufs)

    monkeypatch.setattr(os, "readv", slow)
    disk = make_disk("sda")
    real.manager.on_insert(disk)
    assert seen.wait(10)
    real.present["sda"] = False
    real.manager.on_remove(disk)
    release.set()
    assert wait_for(lambda: real.manager.status()["jobs"] == [], 20)
    rec = real.store.list()[0][0]
    assert rec.result == "aborted" and rec.incomplete_path is None
    assert os.listdir(real.target / ".incomplete") == []


def test_real_shutdown_leaves_an_interrupted_record_and_the_partial_copy(real, monkeypatch):
    seen = threading.Event()
    release = threading.Event()
    real_readv = os.readv

    def slow(fd, bufs):
        if os.readlink(f"/proc/self/fd/{fd}").startswith(str(real.media["sda"])):
            seen.set()
            release.wait(10)
        return real_readv(fd, bufs)

    monkeypatch.setattr(os, "readv", slow)
    real.manager.on_insert(make_disk("sda"))
    assert seen.wait(10)
    threading.Timer(0.1, release.set).start()
    real.manager.shutdown(timeout=10)
    rec = real.store.list()[0][0]
    assert rec.result == "interrupted" and rec.state == "finished"
    assert os.path.isdir(rec.incomplete_path)
    # Start-up afterwards finds nothing left to fix.
    assert importer.recover(real.store, real.target) == []


def test_a_disk_the_host_uses_is_not_imported_and_is_picked_up_once_it_is_free(setup, caplog):
    s = setup
    busy = {"now": True}
    manager = JobManager(s.cfg, s.store, s.imp, s.events.append, in_use=lambda disk: busy["now"])
    disk = make_disk("sda")
    with caplog.at_level("WARNING", logger="ingest.jobs"):
        for _ in range(3):
            with pytest.raises(devices.HostInUse):
                manager.on_insert(disk)
    assert len([r for r in caplog.records if "in use by the host" in r.getMessage()]) == 1  # logged once
    assert s.store.list(limit=10)[0] == [] and s.events == [] and s.imp.started == []
    assert manager.host_use(disk) is True and manager.medium_info(disk) == (None, None)
    busy["now"] = False
    s.imp.auto_release = True
    manager.on_insert(disk)
    assert wait_for(lambda: s.imp.started == ["sda"])
    assert manager.host_use(disk) is False
    manager.shutdown(timeout=2)


def test_a_result_the_history_could_not_store_is_kept_shown_and_written_later(setup, monkeypatch):
    s = setup
    s.imp.auto_release = True
    disk = make_disk("sdb")
    real_update = s.store.update
    broken = {"now": False}

    def update(id, **fields):
        if broken["now"]:
            raise RuntimeError("database or disk is full")
        return real_update(id, **fields)

    # The history works until the job has started, then the disk is full when the result is written.

    def run(record, disk_, cfg, cancel):
        real_update(record.id, state="copying")
        broken["now"] = True
        record.state, record.result = "finished", "verified"
        record.finished_at = datetime.now(timezone.utc)
        return record

    monkeypatch.setattr(s.store, "update", update)
    s.imp.run = run
    s.manager.on_insert(disk)
    assert wait_for(lambda: not s.manager.status()["jobs"])
    stored = s.store.get(s.manager.medium_info(disk)[0])
    assert stored.result is None  # the history lacks the end
    kept = s.manager.unsaved_record(disk)
    assert kept is not None and kept.result == "verified"
    broken["now"] = False  # space is freed
    s.manager.retry_every = 0
    assert s.manager.unsaved_record(disk) is None  # written on this look
    assert s.store.get(stored.id).result == "verified"


def _full_history(s, monkeypatch, result="already_imported"):
    """The first import ends while the history is full; returns the switch that frees the space."""
    real_update = s.store.update
    broken = {"now": False}

    def update(id, **fields):
        if broken["now"]:
            raise RuntimeError("database or disk is full")
        return real_update(id, **fields)

    def run(record, disk_, cfg, cancel):
        real_update(record.id, state="copying")
        if disk_.name == "sdb":
            broken["now"] = True
        record.state, record.result = "finished", result if disk_.name == "sdb" else "verified"
        record.finished_at = datetime.now(timezone.utc)
        return record

    monkeypatch.setattr(s.store, "update", update)
    s.imp.run = run
    return broken


def test_an_unsaved_result_is_written_when_the_next_card_is_inserted_without_a_page(setup, monkeypatch):
    s = setup
    first = make_disk("sdb", seq=1)
    broken = _full_history(s, monkeypatch)
    s.manager.on_insert(first)
    assert wait_for(lambda: len(s.manager._unsaved) == 1 and not s.manager._running)
    first_id = s.manager._imports[first.identity]
    assert s.store.get(first_id).result is None
    broken["now"] = False  # space is freed; nobody calls status()
    s.manager.on_insert(make_disk("sdc", seq=2))
    assert s.store.get(first_id).result == "already_imported"
    assert first_id not in s.manager._unsaved


def test_shutdown_writes_a_result_that_is_still_unsaved(setup, monkeypatch):
    s = setup
    disk = make_disk("sdb")
    broken = _full_history(s, monkeypatch, result="failed")
    s.manager.on_insert(disk)
    assert wait_for(lambda: len(s.manager._unsaved) == 1 and not s.manager._running)
    record_id = s.manager._imports[disk.identity]
    broken["now"] = False
    s.manager.shutdown(timeout=2)
    assert s.store.get(record_id).result == "failed"


def test_a_result_that_cannot_be_stored_logs_one_traceback_and_one_try_per_poll(setup, monkeypatch, caplog):
    import logging

    s = setup
    disk = make_disk("sdb")
    _full_history(s, monkeypatch)
    with caplog.at_level(logging.DEBUG, logger="ingest.jobs"):
        s.manager.on_insert(disk)
        assert wait_for(lambda: len(s.manager._unsaved) == 1 and not s.manager._running)
        caplog.clear()
        s.manager.retry_every = 0.2
        time.sleep(0.25)
        for _ in range(3):  # three page polls
            s.manager.status()
            s.manager.medium_info(disk)
            s.manager.unsaved_record(disk)
    attempts = [r for r in caplog.records if "write the result" in r.getMessage()]
    assert len(attempts) == 1  # one status poll makes one try
    assert all(r.exc_info is None or r.levelno == logging.DEBUG for r in attempts)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.exc_info]


# ------------------------------------------------------------ the status page must not wait for the disk


def test_the_status_answers_while_the_history_write_of_an_insert_waits(tmp_path):
    """A commit during a heavy copy can take seconds. status(), host_use() and medium_info() need the manager's lock."""
    real = Store(tmp_path / "h.db")
    gate, entered = threading.Event(), threading.Event()

    class SlowStore:
        def __getattr__(self, name):
            return getattr(real, name)

        def create(self, record):
            entered.set()
            gate.wait(10)
            real.create(record)

    imp = FakeImporter(real)
    imp.auto_release = True
    manager = JobManager(FakeConfigStore(), SlowStore(), imp, lambda e: None)
    disk = make_disk("sdb")
    inserting = threading.Thread(target=manager.on_insert, args=(disk,), daemon=True)
    inserting.start()
    try:
        assert entered.wait(5)
        started = time.monotonic()
        answers = []
        asking = threading.Thread(
            target=lambda: answers.append((manager.status(), manager.host_use(disk), manager.medium_info(disk))), daemon=True
        )
        asking.start()
        asking.join(2)
        assert not asking.is_alive(), "the status waited for the history write"
        assert time.monotonic() - started < 1.5
        assert answers[0][0] == {"jobs": []}
    finally:
        gate.set()
        inserting.join(5)
    assert wait_for(lambda: imp.started == ["sdb"])
    manager.shutdown(timeout=2)
    real.close()


def test_a_service_that_stops_during_the_history_write_still_records_the_import(tmp_path):
    real = Store(tmp_path / "h.db")
    gate, entered = threading.Event(), threading.Event()

    class SlowStore:
        def __getattr__(self, name):
            return getattr(real, name)

        def create(self, record):
            entered.set()
            gate.wait(10)
            real.create(record)

    imp = FakeImporter(real)
    manager = JobManager(FakeConfigStore(), SlowStore(), imp, lambda e: None)
    inserting = threading.Thread(target=manager.on_insert, args=(make_disk("sdb"),), daemon=True)
    inserting.start()
    assert entered.wait(5)
    manager.shutdown(timeout=2)
    gate.set()
    inserting.join(5)
    (record,) = real.list()[0]
    assert record.result == "interrupted" and imp.started == []
    real.close()
