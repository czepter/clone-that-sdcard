"""File tree helpers for the end-to-end run. Runs inside the helper container.

  tree.py generate <profile> <dir>     write the files of a test card
  tree.py manifest <dir> <out.json>    path -> [size, sha256, mtime_ns] of everything under dir
  tree.py compare <manifest.json> <dir> [--default-excludes]
                                       exit 1 unless dir holds exactly the manifest's files
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sys

# 2024-05-17 08:00:00 UTC plus whole even seconds, because FAT-family time stamps have limited resolution.
BASE = 1715932800

def small(tag: str) -> dict[str, int]:
    return {
        f"DCIM/100{tag}/IMG_0001.CR3": 3_000_001,
        f"DCIM/100{tag}/IMG_0002.CR3": 3_000_017,
        f"DCIM/100{tag}/IMG_0003.JPG": 1_048_576,
        f"DCIM/100{tag}/IMG_0004.MP4": 2_097_153,
        "PRIVATE/M4ROOT/CLIP/C0001.MP4": 1_000_000,
        "Pr\u00fcfung \u00e4.txt": 4097,
        "zero.bin": 0,
        # Excluded by the default patterns:
        ".hidden": 100,
        "DCIM/.thumbnails/t1.jpg": 100,
        "System Volume Information/IndexerVolumeGuid": 76,
    }


def big(tag: str) -> dict[str, int]:
    return {f"DCIM/101{tag}/BIG_{i:04d}.MP4": 25 * 1024 * 1024 for i in range(8)}


# Every card has its own folder names, so that no two cards share a fingerprint by accident.
PROFILES = {
    "start": small("START"),
    "live": small("LIVE"),
    "live2": {**small("LIVE"), "DCIM/100LIVE/IMG_0005.CR3": 2_500_000},
    "decoy": small("DECOY"),
    "big": big("ABORT"),
    "big2": big("KILL"),
    "big3": big("CANCEL"),
}


def excluded(rel: str) -> bool:
    parts = rel.split("/")
    return any(p.startswith(".") for p in parts) or parts[0] in ("System Volume Information", "$RECYCLE.BIN")


def generate(profile: str, root: str) -> None:
    rng = random.Random(profile)
    for i, (rel, size) in enumerate(sorted(PROFILES[profile].items())):
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            left = size
            while left:
                n = min(left, 1 << 20)
                f.write(rng.randbytes(n))
                left -= n
        t = BASE + 2 * (i + 1) * 3600
        os.utime(path, (t, t))


def walk(root: str) -> dict[str, list]:
    out: dict[str, list] = {}
    for base, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root)
            st = os.stat(path)
            digest = hashlib.sha256()
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    digest.update(chunk)
            out[rel] = [st.st_size, digest.hexdigest(), st.st_mtime_ns]
    return out


def compare(manifest: str, root: str, default_excludes: bool) -> int:
    with open(manifest) as f:
        want = json.load(f)
    if default_excludes:
        want = {k: v for k, v in want.items() if not excluded(k)}
    got = walk(root)
    bad = 0
    for rel in sorted(set(want) | set(got)):
        if rel not in got:
            print(f"missing: {rel}")
        elif rel not in want:
            print(f"unexpected: {rel}")
        elif got[rel] != want[rel]:
            print(f"different: {rel} want {want[rel]} got {got[rel]}")
        else:
            continue
        bad += 1
    print(f"compared {len(want)} files, {bad} problems")
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    if argv[0] == "generate":
        generate(argv[1], argv[2])
    elif argv[0] == "manifest":
        with open(argv[2], "w") as f:
            json.dump(walk(argv[1]), f)
    elif argv[0] == "compare":
        return compare(argv[1], argv[2], "--default-excludes" in argv)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
