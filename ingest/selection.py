"""Choosing the files to copy from a mounted medium."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .models import SourceFile

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".tif", ".tiff", ".heic", ".heif",
    ".dng", ".nef", ".cr2", ".cr3", ".arw", ".orf", ".rw2", ".pef",
}  # fmt: skip
CAMERA_PROBE_FILES = 5
MAX_WARNINGS = 20


@dataclass
class ScanResult:
    files: list[SourceFile] = field(default_factory=list)
    total_bytes: int = 0
    # Excluded files plus excluded directories. A pruned directory counts once,
    # its content is not read.
    excluded: int = 0
    warnings: list[str] = field(default_factory=list)


def display_path(path: str) -> str:
    """Text for people and for JSON: undecodable bytes become U+FFFD."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _sort_key(path: str) -> bytes:
    return os.fsencode(path)


class _Glob:
    """A glob relative to the medium root, matched per path component.

    `*` and `?` do not cross `/` and, as in fnmatch, they match a leading dot.
    A `**` component matches any number of directories; at the end of the
    pattern it matches at least one component. Matching ignores case.
    """

    def __init__(self, pattern: str) -> None:
        self.parts: list[re.Pattern[str] | None] = [
            None if seg == "**" else re.compile(fnmatch.translate(seg), re.IGNORECASE)
            for seg in pattern.split("/")
            if seg and seg != "."
        ]

    def matches(self, parts: tuple[str, ...]) -> bool:
        return _match(self.parts, 0, parts, 0)

    def covers_dir(self, parts: tuple[str, ...]) -> bool:
        """True if this is `X/**` and X matches the directory: all of its content is covered."""
        return len(self.parts) > 1 and self.parts[-1] is None and _match(self.parts[:-1], 0, parts, 0)


def _match(pat: list[re.Pattern[str] | None], i: int, parts: tuple[str, ...], j: int) -> bool:
    while True:
        if i == len(pat):
            return j == len(parts)
        p = pat[i]
        if p is None:
            if i == len(pat) - 1:
                return j < len(parts)
            return any(_match(pat, i + 1, parts, k) for k in range(j, len(parts) + 1))
        if j >= len(parts) or p.fullmatch(parts[j]) is None:
            return False
        i += 1
        j += 1


def _subfolder_roots(mount: Path, subfolders: list[str] | tuple[str, ...], warnings: list[str]) -> list[tuple[str, ...]]:
    """Relative start directories that exist. An empty list of subfolders means the whole medium."""
    if not subfolders:
        return [()]
    real_mount = os.path.realpath(mount)
    roots: list[tuple[str, ...]] = []
    for sub in subfolders:
        parts = tuple(p for p in sub.split("/") if p and p != ".")
        if sub.startswith("/") or ".." in parts or not parts:
            raise ValueError(f"Subfolder {display_path(sub)!r} is not a path inside the medium.")
        full = os.path.join(mount, *parts)
        real = os.path.realpath(full)
        if real != real_mount and not real.startswith(real_mount + os.sep):
            raise ValueError(f"Subfolder {display_path(sub)!r} leads out of the medium.")
        if not os.path.lexists(full):
            warnings.append(f"Subfolder {display_path(sub)!r} does not exist on the medium.")
        elif not os.path.isdir(full):
            warnings.append(f"Subfolder {display_path(sub)!r} is not a folder.")
        else:
            roots.append(parts)
    # A subfolder inside another one, or listed twice, would be scanned twice.
    roots = list(dict.fromkeys(roots))
    return [r for r in roots if not any(o != r and r[: len(o)] == o for o in roots)]


def scan(mount: Path, subfolders, include, exclude) -> ScanResult:
    """List the regular files to copy.

    Patterns are relative to the medium root. An empty include list selects
    everything. Symlinks and special files are never followed or copied; they
    are reported as warnings. Raises OSError if a directory or file cannot be
    read, and ValueError if a subfolder leaves the medium.
    """
    mount = Path(mount)
    result = ScanResult()
    includes = [_Glob(p) for p in include]
    excludes = [_Glob(p) for p in exclude]
    skipped: list[str] = []
    found: dict[str, SourceFile] = {}

    stack = _subfolder_roots(mount, subfolders, result.warnings)
    while stack:
        rel_dir = stack.pop()
        with os.scandir(os.path.join(mount, *rel_dir)) as it:
            entries = sorted(it, key=lambda e: _sort_key(e.name))
        for entry in entries:
            parts = rel_dir + (entry.name,)
            rel = "/".join(parts)
            is_dir = entry.is_dir(follow_symlinks=False)
            if is_dir:
                if any(g.matches(parts) or g.covers_dir(parts) for g in excludes):
                    result.excluded += 1
                else:
                    stack.append(parts)
                continue
            if any(g.matches(parts) for g in excludes) or (
                includes and not any(g.matches(parts) for g in includes)
            ):
                result.excluded += 1
            elif entry.is_symlink():
                skipped.append(f"Skipped symbolic link {display_path(rel)!r}.")
            elif not entry.is_file(follow_symlinks=False):
                skipped.append(f"Skipped special file {display_path(rel)!r}.")
            else:
                st = entry.stat(follow_symlinks=False)
                found[rel] = SourceFile(rel, st.st_size, st.st_mtime_ns)

    result.files = sorted(found.values(), key=lambda f: _sort_key(f.path))
    result.total_bytes = sum(f.size for f in result.files)
    result.warnings.extend(skipped[:MAX_WARNINGS])
    if len(skipped) > MAX_WARNINGS:
        result.warnings.append(f"{len(skipped) - MAX_WARNINGS} more entries were skipped.")
    return result


def fingerprint(files) -> str:
    """Identify a file set by path, size and mtime, independent of order."""
    digest = hashlib.sha256()
    for f in sorted(files, key=lambda f: _sort_key(f.path)):
        digest.update(_sort_key(f.path))
        digest.update(f"\0{f.size}:{f.mtime_ns}\n".encode())
    return digest.hexdigest()


def detect_camera(mount: Path, files) -> str | None:
    """EXIF model of the first image that has one. Looks at a few files only; never raises."""
    try:
        import exifread

        probed = 0
        for f in files:
            if os.path.splitext(f.path)[1].lower() not in IMAGE_EXTENSIONS:
                continue
            if probed >= CAMERA_PROBE_FILES:
                break
            probed += 1
            try:
                with open(os.path.join(mount, f.path), "rb") as fh:
                    tags = exifread.process_file(fh, details=False, stop_tag="Image Model")
                model = str(tags["Image Model"]).replace("\0", "").strip() if "Image Model" in tags else ""
            except Exception:
                continue
            if model:
                return model
    except Exception:
        pass
    return None
