"""Checks that an API response has every field the UI reads, with a usable type.

  audit.py <kind>     reads the JSON response from stdin

The field lists are not copied here. They are read from the interfaces in ui/src/lib/types.ts, which
the decoders of the UI fill, and from the setting paths in ui/src/views/settings.tsx, so a field that
the UI starts to read is checked from the next run on. Exit code 1 if anything is missing or has the
wrong type.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

UI = Path(__file__).resolve().parents[2] / "ui" / "src"
NoneType = type(None)

problems: list[str] = []


def interfaces() -> dict[str, dict[str, str]]:
    """name -> {field: TypeScript type}, with `extends` resolved."""
    source = (UI / "lib" / "types.ts").read_text()
    found: dict[str, tuple[str | None, dict[str, str]]] = {}
    for m in re.finditer(r"export interface (\w+)(?:<\w+>)?(?: extends (\w+))? \{\n(.*?)\n\}", source, re.S):
        fields = {}
        for line in m.group(3).splitlines():
            line = line.split("//")[0].strip()
            fm = re.fullmatch(r"(\w+)(\?)?: (.+)", line)
            if fm:
                fields[fm.group(1) + ("?" if fm.group(2) else "")] = fm.group(3).strip()
        found[m.group(1)] = (m.group(2), fields)

    def resolve(name: str) -> dict[str, str]:
        parent, fields = found[name]
        return {**(resolve(parent) if parent else {}), **fields}

    return {name: resolve(name) for name in found}


TYPES = interfaces()


def check_value(where: str, value: object, ts: str) -> None:
    """Checks one value against a TypeScript type such as `string | null` or `Job[]`."""
    nullable = ts.endswith("| null")
    base = ts.removesuffix("| null").strip()
    if value is None:
        if not nullable:
            problems.append(f"{where} is null")
        return
    if base == "string":
        ok = isinstance(value, str)
    elif base == "number":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif base == "boolean":
        ok = isinstance(value, bool)
    elif base == "string[]":
        ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
    elif base == "JsonObject":
        ok = isinstance(value, dict)
    elif base.endswith("[]") and base[:-2] in TYPES:
        if not isinstance(value, list):
            problems.append(f"{where} has type {type(value).__name__}, expected a list")
            return
        for i, item in enumerate(value):
            check_object(f"{where}.{i}", item, base[:-2])
        return
    elif base in TYPES:
        check_object(where, value, base)
        return
    else:
        return  # a type the audit has no rule for
    if not ok:
        problems.append(f"{where} has type {type(value).__name__}, the UI expects {ts}")


def check_object(where: str, obj: object, interface: str, optional: set[str] = frozenset()) -> None:
    if not isinstance(obj, dict):
        problems.append(f"{where}: expected an object, got {type(obj).__name__}")
        return
    for name, ts in TYPES[interface].items():
        key = name.removesuffix("?")
        if key not in obj:
            if not name.endswith("?") and key not in optional:
                problems.append(f"{where}.{key} is missing")
            continue
        check_value(f"{where}.{key}", obj[key], ts)


# Channel fields as the settings form shows them, by type of channel.
CHANNELS = {
    "webhook": {"type": str, "url": str, "token": str},
    "ntfy": {"type": str, "url": str, "topic": str, "token": str},
    "smtp": {"type": str, "host": str, "port": int, "security": str, "username": str, "password": str, "from": str, "to": str},
}


def settings_paths() -> list[str]:
    """Setting paths that settings.tsx reads, written out in the source as plain strings."""
    text = "".join(p.read_text() for p in (UI / "views").glob("settings*.tsx"))
    paths = set(re.findall(r'path="([a-z_]+(?:\.[a-z_]+)*)"', text))
    paths |= set(re.findall(r'getIn\(\w+(?:\.\w+)?, "([a-z_]+(?:\.[a-z_]+)+)"\)', text))
    paths |= set(re.findall(r'items\(\w+(?:\.\w+)?, "([a-z_]+(?:\.[a-z_]+)+)"\)', text))
    return sorted(paths)


def check_settings(data: object) -> None:
    check_object("settings", data, "SettingsPayload")
    if not isinstance(data, dict) or not isinstance(data.get("config"), dict):
        return
    config = data["config"]
    paths = settings_paths()
    if len(paths) < 15:
        problems.append(f"settings: only {len(paths)} setting paths found in settings.tsx, the audit cannot read them")
    for path in paths:
        node: object = config
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                problems.append(f"settings.config.{path} is missing")
                break
            node = node[part]
    if "password_hash" in json.dumps(data):
        problems.append("settings: the password hash is in the response")
    for i, rule in enumerate(config.get("source", {}).get("allow", [])):
        if not isinstance(rule, dict) or not set(rule) <= {"path", "bus", "serial"}:
            problems.append(f"settings.source.allow.{i} has keys the UI does not know: {rule}")
    for i, ch in enumerate(config.get("notify", {}).get("channels", [])):
        spec = CHANNELS.get(ch.get("type")) if isinstance(ch, dict) else None
        if spec is None:
            problems.append(f"settings.channels.{i} has an unknown type")
            continue
        for key, kind in spec.items():
            if key not in ch:
                problems.append(f"settings.channels.{i}.{key} is missing")
            elif not isinstance(ch[key], kind) or isinstance(ch[key], bool):
                problems.append(f"settings.channels.{i}.{key} has type {type(ch[key]).__name__}")


def main() -> int:
    kind = sys.argv[1]
    data = json.load(sys.stdin)
    if kind == "session":
        check_object(kind, data, "Session")
        if isinstance(data, dict) and not isinstance(data.get("version"), str):
            problems.append("session.version is missing")
    elif kind == "status":
        check_object(kind, data, "Status")
    elif kind == "job":
        check_object(kind, data, "Job")
    elif kind == "imports":
        check_object(kind, data, "Page", optional={"items"})
        if isinstance(data, dict):
            check_value("imports.items", data.get("items"), "ImportRecord[]")
    elif kind == "import":
        check_object(kind, data, "ImportDetail")
    elif kind == "devices":
        if not isinstance(data, dict):
            problems.append("devices: expected an object")
        else:
            check_value("devices.items", data.get("items"), "Device[]")
    elif kind == "settings":
        check_settings(data)
    elif kind == "preview":
        # Either a name for the folder, or the reason there is none.
        check_object(kind, data, "PreviewResult", optional={"name", "based_on", "error"})
        if isinstance(data, dict) and not isinstance(data.get("name"), str) and not isinstance(data.get("error"), str):
            problems.append("preview has neither name nor error")
    elif kind == "test-target":
        check_object(kind, data, "TestResult")
    else:
        problems.append(f"unknown kind {kind}")
    for p in problems:
        print(p)
    return 1 if problems else 0


sys.exit(main())
