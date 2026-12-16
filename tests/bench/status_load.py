"""Latency of GET /api/status while a large import runs.

Runs inside the dev container, started by status.sh. It needs no devices: the card is a folder of
generated files that a stand-in mounter hands to the real importer. Everything else is the real
service: store, job manager, web app and the waitress server with the settings of __main__.

  python status_load.py [--files 20000] [--big 3] [--pollers 3] [--hammer 4] [--seconds 0]
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import shutil
import statistics
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from waitress.server import create_server

from ingest import config, devices
from ingest.__main__ import MAX_BODY_BYTES, WEB_THREADS
from ingest.config import ConfigStore
from ingest.importer import Importer
from ingest.jobs import JobManager
from ingest.models import Disk
from ingest.store import Store
from ingest.web import create_app

PASSWORD = "load-test-1"


class FolderMounter:
    """Hands out a folder as if it were the mounted card."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    @contextmanager
    def mounted(self, disk):
        yield SimpleNamespace(path=self.folder, partition=None, fs_type="exfat", label="LOAD", uuid="U", skipped=())

    def in_use(self, disk) -> bool:
        return False


class OneDisk:
    def __init__(self, disk: Disk) -> None:
        self.disk = disk

    def snapshot(self):
        return [self.disk]


def make_card(folder: Path, files: int, big: int, big_mb: int) -> None:
    rng = random.Random(1)
    blob = rng.randbytes(64 * 1024)
    for i in range(files):
        d = folder / "DCIM" / f"{i // 200:04d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"IMG_{i:06d}.JPG").write_bytes(blob[: 1024 + (i * 37) % (60 * 1024)])
    for i in range(big):
        with open(folder / "DCIM" / f"BIG_{i}.MP4", "wb") as f:
            for _ in range(big_mb):
                f.write(rng.randbytes(1024 * 1024))


class Client:
    """One keep-alive connection, like one connection of a browser."""

    def __init__(self, port: int, cookie: str | None = None) -> None:
        self.port = port
        self.cookie = cookie
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)

    def get(self, path: str) -> tuple[int, bytes]:
        headers = {"Cookie": self.cookie} if self.cookie else {}
        self.conn.request("GET", path, headers=headers)
        res = self.conn.getresponse()
        return res.status, res.read()

    def login(self) -> None:
        body = json.dumps({"password": PASSWORD})
        self.conn.request("POST", "/api/setup", body=body, headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
        res = self.conn.getresponse()
        res.read()
        assert res.status == 200, res.status
        self.cookie = res.getheader("Set-Cookie", "").split(";")[0]


class TimedLock:
    """Wraps a lock and records how long each outermost hold lasted."""

    def __init__(self, inner, sink: list[float]) -> None:
        self.inner, self.sink, self.local = inner, sink, threading.local()

    def __enter__(self):
        self.inner.acquire()
        depth = getattr(self.local, "depth", 0)
        if depth == 0:
            self.local.since = time.monotonic()
        self.local.depth = depth + 1
        return self

    def __exit__(self, *exc):
        self.local.depth -= 1
        if self.local.depth == 0:
            self.sink.append(time.monotonic() - self.local.since)
        self.inner.release()

    def acquire(self, *a, **k):
        return self.inner.acquire(*a, **k)

    def release(self):
        self.inner.release()


def probe_locks(store, config_store, holds) -> None:
    store._lock = TimedLock(store._lock, holds["store"])
    config_store._lock = TimedLock(config_store._lock, holds["config"])


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * p))] if ordered else float("nan")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", type=int, default=20000)
    ap.add_argument("--big", type=int, default=3)
    ap.add_argument("--big-mb", type=int, default=100)
    ap.add_argument("--pollers", type=int, default=3, help="browser tabs that poll once a second")
    ap.add_argument("--hammer", type=int, default=4, help="clients that ask again as soon as they have an answer")
    ap.add_argument("--idle-connections", type=int, default=12, help="keep-alive connections that stay open and idle")
    ap.add_argument("--work", default=os.environ.get("WORK", "/work"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--sync-storm", action="store_true", help="a thread that calls sync() all the time, as a busy NAS pool does to every fsync")
    ap.add_argument("--probe-locks", action="store_true", help="also report the longest time each lock was held")
    args = ap.parse_args()

    root = Path(tempfile.mkdtemp(prefix="status-load-", dir=args.work))
    try:
        return run(args, root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run(args: argparse.Namespace, root: Path) -> int:
    card, target, data = root / "card", root / "target", root / "data"
    for d in (card, target, data):
        d.mkdir()
    t = time.monotonic()
    make_card(card, args.files, args.big, args.big_mb)
    print(f"card: {args.files} small files and {args.big} x {args.big_mb} MB, made in {time.monotonic() - t:.1f} s", flush=True)

    config_store = ConfigStore(data / "config.yaml")
    config_store.load()

    def configure(raw: dict) -> None:
        raw["target"].update(root=str(target), reserve_gb=0)
        raw["source"].update(allow=[{"path": "/dev/sdb"}])

    config_store.update(configure)
    store = Store(data / "history.db")
    holds: dict[str, list[float]] = {"store": [], "jobs": [], "config": []}
    if args.probe_locks:
        probe_locks(store, config_store, holds)
    disk = Disk("sdb", "/dev/sdb", 64_000_000_000, "usb", True, 7, "SER")
    devices.present = lambda paths, d: True  # the card never leaves
    importer = Importer(store, FolderMounter(card), None, lambda event: None)
    jobs = JobManager(config_store, store, importer, lambda event: None)
    if args.probe_locks:
        jobs._lock = TimedLock(jobs._lock, holds["jobs"])
    app = create_app(config_store, store, jobs, OneDisk(disk), None, data)
    server = create_server(app, host="127.0.0.1", port=0, threads=WEB_THREADS, ident="ingest", max_request_body_size=MAX_BODY_BYTES)
    port = server.effective_port
    threading.Thread(target=server.run, daemon=True).start()

    boss = Client(port)
    boss.login()
    status, body = boss.get("/api/status")
    assert status == 200, body

    samples: list[tuple[float, float, int]] = []  # (time since start, seconds, http status)
    stop = threading.Event()
    lock = threading.Lock()
    t0 = time.monotonic()

    def timed(client: Client) -> None:
        a = time.monotonic()
        try:
            status, _ = client.get("/api/status")
        except Exception:
            status = 0
            client.conn.close()
            client.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        b = time.monotonic()
        with lock:
            samples.append((a - t0, b - a, status))

    def poller() -> None:
        c = Client(port, boss.cookie)
        while not stop.is_set():
            timed(c)
            stop.wait(1.0)

    def hammer() -> None:
        c = Client(port, boss.cookie)
        while not stop.is_set():
            timed(c)

    idle = []
    for _ in range(args.idle_connections):  # tabs and keep-alive connections that wait, as a browser leaves them
        c = Client(port, boss.cookie)
        c.get("/healthz")
        idle.append(c)

    def storm() -> None:
        while not stop.is_set():
            os.sync()

    workers = [threading.Thread(target=storm, daemon=True)] if args.sync_storm else []
    workers += [threading.Thread(target=poller, daemon=True) for _ in range(args.pollers)]
    workers += [threading.Thread(target=hammer, daemon=True) for _ in range(args.hammer)]
    for w in workers:
        w.start()
    time.sleep(1.0)
    quiet = len(samples)

    started = time.monotonic()
    jobs.on_insert(disk)
    busy_from = time.monotonic() - t0
    while True:
        with lock:
            pass
        snap = jobs.status()
        if not snap.get("jobs"):
            break
        time.sleep(0.2)
    took = time.monotonic() - started
    time.sleep(1.0)
    stop.set()
    for w in workers:
        w.join(5)

    record = store.list(limit=1)[0][0]
    during = [s for s in samples[quiet:] if busy_from <= s[0] <= busy_from + took]
    before = [s[1] for s in samples[:quiet]]
    d = [s[1] * 1000 for s in during]
    ok = sum(1 for s in during if s[2] == 200)
    result = {
        "import": record.result,
        "import_seconds": round(took, 1),
        "requests_before": len(before),
        "requests_during": len(d),
        "errors": len(d) - ok,
        "p50_ms": round(statistics.median(d), 1) if d else None,
        "p99_ms": round(percentile(d, 0.99), 1),
        "max_ms": round(max(d), 1) if d else None,
        "over_200ms": sum(1 for x in d if x > 200),
    }
    for name, sink in holds.items():
        if sink:
            result[f"{name}_lock_max_ms"] = round(max(sink) * 1000, 1)
    print(json.dumps(result) if args.json else "\n".join(f"  {k:18} {v}" for k, v in result.items()), flush=True)
    server.close()
    store.close()
    return 0 if record.result == "verified" and result["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
