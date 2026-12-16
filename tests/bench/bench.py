"""Throughput of an import against rsync, on the same loop device and the same target disk.

Runs inside the privileged dev container, started by run.sh. Touches only /dev/loop42.
"""

from __future__ import annotations

import os
import random
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ingest import config
from ingest.devices import HostPaths, Mounter, scan_disks
from ingest.importer import Importer
from ingest.models import CancelToken, ImportRecord
from ingest.store import Store

WORK = Path("/work")
LOOP = "/dev/loop42"
MOUNT = "/mnt/card"
RUNS = int(os.environ.get("BENCH_RUNS", "3"))
DATASETS = {
    "few large files (10 x 50 MiB)": (10, 50 * 1024 * 1024),
    "many small files (3000 x 20 KiB)": (3000, 20 * 1024),
}


def sh(*args: str) -> None:
    subprocess.run(args, check=True, capture_output=True)


def drop_caches() -> None:
    os.sync()
    Path("/proc/sys/vm/drop_caches").write_text("3")


def make_card(count: int, size: int) -> None:
    image = WORK / "card.img"
    with open(image, "wb") as f:
        f.truncate(count * size + 64 * 1024 * 1024)
    if not os.path.exists(LOOP):
        os.mknod(LOOP, 0o660 | 0o060000, os.makedev(7, 42))
    sh("losetup", LOOP, str(image))
    sh("blockdev", "--setrw", LOOP)
    sh("mkfs.exfat", LOOP)
    os.makedirs(MOUNT, exist_ok=True)
    sh("mount", LOOP, MOUNT)
    rng = random.Random(1)
    for i in range(count):
        d = f"{MOUNT}/DCIM/{i // 100:03d}"
        os.makedirs(d, exist_ok=True)
        with open(f"{d}/F{i:05d}.CR3", "wb") as f:
            f.write(rng.randbytes(size))
    sh("umount", MOUNT)
    sh("losetup", "-d", LOOP)


def timed(fn) -> float:
    t = time.monotonic()
    fn()
    return time.monotonic() - t


def clean_target(target: Path) -> None:
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir()
    drop_caches()


def read_back(target: Path) -> None:
    for base, _dirs, names in os.walk(target):
        for name in names:
            with open(os.path.join(base, name), "rb") as f:
                while f.read(1 << 20):
                    pass


def rsync_run(target: Path, mode: str) -> float:
    total = 0.0

    def copy() -> None:
        sh("mount", "-o", "ro", LOOP, MOUNT)
        sh("rsync", "-a", f"{MOUNT}/", f"{target}/")
        sh("umount", MOUNT)

    total += timed(copy)
    if mode in ("sync", "readback"):
        total += timed(os.sync)
    if mode == "readback":
        drop_caches()
        total += timed(lambda: read_back(target))
    return total


def ours_run(target: Path, db: Path) -> float:
    paths = HostPaths()
    disk = next(d for d in scan_disks(paths) if d.path == LOOP)
    cfg = config.parse({"target": {"root": str(target), "reserve_gb": 0}, "verify": {"dedup_media": False}})
    store = Store(db)
    record = ImportRecord(id="bench", started_at=datetime.now(timezone.utc), device=LOOP)
    store.create(record)
    importer = Importer(store, Mounter(paths), paths, lambda event: None)
    t = timed(lambda: importer.run(record, disk, cfg, CancelToken()))
    store.close()
    if record.result != "verified":
        raise SystemExit(f"import ended {record.result}: {record.error}")
    return t


def main() -> None:
    target = WORK / "target"
    for title, (count, size) in DATASETS.items():
        mib = count * size / 2**20
        make_card(count, size)
        results: dict[str, list[float]] = {"rsync -a": [], "rsync -a + sync": [], "rsync -a + sync + read back": [], "ingest (copy, flush, verify)": []}
        for run in range(RUNS):
            for name, fn in (
                ("rsync -a", lambda: rsync_run(target, "plain")),
                ("rsync -a + sync", lambda: rsync_run(target, "sync")),
                ("rsync -a + sync + read back", lambda: rsync_run(target, "readback")),
                ("ingest (copy, flush, verify)", lambda: ours_run(target, WORK / f"b{run}.db")),
            ):
                sh("losetup", LOOP, str(WORK / "card.img"))
                sh("blockdev", "--setrw", LOOP)
                clean_target(target)
                results[name].append(fn())
                sh("losetup", "-d", LOOP)
        print(f"\n{title}, {mib:.0f} MiB, median of {RUNS}")
        plain = statistics.median(results["rsync -a"])
        durable = statistics.median(results["rsync -a + sync + read back"])
        for name, times in results.items():
            m = statistics.median(times)
            print(f"  {name:32s} {m:6.2f} s  {mib / m:7.1f} MiB/s  {plain / m * 100:5.0f} % of plain rsync  {durable / m * 100:5.0f} % of rsync with read back")
        shutil.rmtree(target, ignore_errors=True)
        (WORK / "card.img").unlink()
        for db in WORK.glob("b*.db*"):
            db.unlink()
    sys.stdout.flush()


if __name__ == "__main__":
    main()
