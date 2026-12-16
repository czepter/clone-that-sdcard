"""Target folder names from the naming template."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable
from datetime import datetime

PLACEHOLDERS = {"date", "time", "label", "serial", "camera", "seq"}

MAX_VALUE_CHARS = 80
MAX_COMPONENT_BYTES = 255
MAX_SEQ = 100_000

_TOKEN = re.compile(r"(\{[^{}]*\})")


def validate_template(t: str) -> str | None:
    """Return an error text, or None if the template is usable."""
    if not isinstance(t, str) or not t.strip():
        return "The template is empty."
    if any(not ch.isprintable() for ch in t):
        return "The template contains control or unprintable characters."
    for index, token in enumerate(_TOKEN.split(t)):
        if index % 2:
            name = token[1:-1]
            if name not in PLACEHOLDERS:
                known = ", ".join("{" + p + "}" for p in sorted(PLACEHOLDERS))
                return f"Unknown placeholder {token}. Known placeholders: {known}."
        elif "{" in token or "}" in token:
            return "The template has unbalanced braces."
    if t.startswith("/"):
        return "The template must be a relative path."
    components = [c for c in t.split("/") if c]
    if not components:
        return "The template is empty."
    if any(c in (".", "..") for c in components):
        return "The template must not contain '.' or '..' components."
    if components[0].startswith("."):
        return "The first component of the template must not start with a dot."
    return None


def sanitize(value: object) -> str:
    """Make a value safe as one path component."""
    text = "" if value is None else str(value)
    # isprintable() is false for control characters, NUL, line separators and
    # the surrogates that undecodable bytes turn into.
    text = "".join(ch if ch.isprintable() and ch != "/" else "_" for ch in text)
    text = text.strip().lstrip(".").strip()
    text = text[:MAX_VALUE_CHARS].strip()
    return text or "unknown"


def _bytes(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def _cut(text: str, limit: int) -> str:
    while _bytes(text) > limit:
        text = text[:-1]
    return text


def _fit(parts: list[tuple[str, bool]]) -> str:
    """Join parts to at most 255 bytes, shortening substituted values first.

    Cutting the end instead would drop a trailing {seq} and break uniqueness.
    """
    parts = list(parts)
    while sum(_bytes(text) for text, _ in parts) > MAX_COMPONENT_BYTES:
        shrinkable = [i for i, (text, is_value) in enumerate(parts) if is_value and len(text) > 1]
        if not shrinkable:
            break
        longest = max(shrinkable, key=lambda i: _bytes(parts[i][0]))
        parts[longest] = (parts[longest][0][:-1], True)
    return _cut("".join(text for text, _ in parts), MAX_COMPONENT_BYTES)


def render(
    template: str,
    date_format: str,
    *,
    when: datetime,
    label: str | None,
    serial: str | None,
    camera: str | None,
    seq: int,
) -> str:
    values = {
        "date": sanitize(when.strftime(date_format)),
        "time": when.strftime("%H%M%S"),
        "label": sanitize(label),
        "serial": sanitize(serial),
        "camera": sanitize(camera),
        "seq": f"{seq:03d}",
    }
    components = []
    for component in template.split("/"):
        if not component:
            continue
        parts = [
            (values[token[1:-1]], True) if index % 2 else (token, False)
            for index, token in enumerate(_TOKEN.split(component))
            if token
        ]
        components.append(_fit(parts))
    return "/".join(components)


def _with_suffix(name: str, suffix: str) -> str:
    parent, slash, last = name.rpartition("/")
    return parent + slash + _cut(last, MAX_COMPONENT_BYTES - _bytes(suffix)) + suffix


def pick_name(
    template: str,
    date_format: str,
    *,
    exists: Callable[[str], bool],
    **values,
) -> str:
    """Return the first name that is not taken.

    With {seq} the lowest free number from 1 is used. Without it, _2, _3 and
    so on are appended to the last component.
    """
    if "{seq}" in template:
        for seq in range(1, MAX_SEQ + 1):
            name = render(template, date_format, seq=seq, **values)
            if not exists(name):
                return name
        raise RuntimeError("No free target name found.")
    name = render(template, date_format, seq=1, **values)
    if not exists(name):
        return name
    for n in itertools.count(2):
        candidate = _with_suffix(name, f"_{n}")
        if not exists(candidate):
            return candidate
        if n > MAX_SEQ:
            break
    raise RuntimeError("No free target name found.")
