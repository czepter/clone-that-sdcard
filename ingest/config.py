"""The config model: parsing, validation, masking of secrets and the file-backed store."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import shlex
import stat
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

from .naming import validate_template

SCHEMA = 1
MASK = "********"
ID_MAX = 2**32 - 2  # the largest user or group id the kernel accepts
BUSES = ("usb", "mmc", "nvme", "ata", "scsi", "virtio", "loop", "other")
ALGORITHMS = ("xxh64", "blake3")
SECURITIES = ("starttls", "tls", "none")
LOG_LEVELS = ("debug", "info", "warning", "error", "critical")

# Schema upgrades: MIGRATIONS[n] turns a version n file into version n + 1.
MIGRATIONS: dict[int, Callable[[dict], dict]] = {}

CHANNEL_DEFAULTS: dict[str, dict[str, Any]] = {
    "webhook": {"type": "webhook", "url": "", "token": ""},
    "ntfy": {"type": "ntfy", "url": "", "topic": "", "token": ""},
    "smtp": {
        "type": "smtp",
        "host": "",
        "port": 587,
        "security": "starttls",
        "username": "",
        "password": "",
        "from": "",
        "to": "",
    },
}

DEFAULTS: dict[str, Any] = {
    "schema": SCHEMA,
    "source": {
        "allow": [{"path": "/dev/mmcblk*"}, {"bus": "usb"}],
        "subfolders": [],
        "include": ["**/*"],
        "exclude": ["**/.*", "System Volume Information/**", "$RECYCLE.BIN/**"],
    },
    "target": {
        "root": "/target",
        "template": "{date}_{label}_{seq}",
        "date_format": "%Y-%m-%d",
        "reserve_gb": 50,
        "owner": None,
    },
    "verify": {"algorithm": "xxh64", "dedup_media": True, "dedup_files": False},
    "queue": {"parallel": 1},
    "notify": {
        "progress_step_pct": 25,
        "channels": [copy.deepcopy(CHANNEL_DEFAULTS[t]) for t in ("webhook", "ntfy", "smtp")],
    },
    "hooks": {"on_state": None},
    "ui": {"enabled": True, "port": 8080, "password_hash": None},
    "log_level": "info",
}


class ConfigError(Exception):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{k}: {v}" if k else v for k, v in errors.items()))
        self.errors = errors


@dataclass(frozen=True)
class AllowRule:
    path: str | None = None
    bus: str | None = None
    serial: str | None = None


@dataclass(frozen=True)
class SourceConfig:
    allow: tuple[AllowRule, ...]
    subfolders: tuple[str, ...]
    include: tuple[str, ...]
    exclude: tuple[str, ...]


@dataclass(frozen=True)
class TargetConfig:
    root: str
    template: str
    date_format: str
    reserve_gb: float
    owner: str | None


@dataclass(frozen=True)
class VerifyConfig:
    algorithm: str
    dedup_media: bool
    dedup_files: bool


@dataclass(frozen=True)
class QueueConfig:
    parallel: int


@dataclass(frozen=True)
class NotifyConfig:
    progress_step_pct: int
    channels: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class HooksConfig:
    on_state: str | None


@dataclass(frozen=True)
class UiConfig:
    enabled: bool
    port: int
    password_hash: str | None


@dataclass(frozen=True)
class Config:
    schema: int
    source: SourceConfig
    target: TargetConfig
    verify: VerifyConfig
    queue: QueueConfig
    notify: NotifyConfig
    hooks: HooksConfig
    ui: UiConfig
    log_level: str


# ---------------------------------------------------------------- parsing


def _str(value: Any, path: str, errors: dict[str, str], *, required: bool = False) -> str:
    if not isinstance(value, str):
        errors[path] = "Must be text."
        return ""
    if required and not value.strip():
        errors[path] = "Must not be empty."
    return value


def _opt_str(value: Any, path: str, errors: dict[str, str]) -> str | None:
    """Text, or None. An empty string counts as None so that forms can clear a field."""
    if value is None:
        return None
    text = _str(value, path, errors)
    return text if text.strip() else None


def _int(value: Any, path: str, errors: dict[str, str], lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        errors[path] = "Must be a whole number."
        return lo
    if not lo <= value <= hi:
        errors[path] = f"Must be between {lo} and {hi}."
    return value


def _bool(value: Any, path: str, errors: dict[str, str]) -> bool:
    if not isinstance(value, bool):
        errors[path] = "Must be true or false."
        return False
    return value


def _choice(value: Any, path: str, errors: dict[str, str], choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        errors[path] = "Must be one of: " + ", ".join(choices) + "."
        return choices[0]
    return value


def _list(value: Any, path: str, errors: dict[str, str]) -> list:
    if not isinstance(value, list):
        errors[path] = "Must be a list."
        return []
    return value


def _str_list(value: Any, path: str, errors: dict[str, str]) -> tuple[str, ...]:
    items = _list(value, path, errors)
    for i, item in enumerate(items):
        if not isinstance(item, str) or not item.strip():
            errors[f"{path}.{i}"] = "Must be non-empty text."
    return tuple(i for i in items if isinstance(i, str))


def _mapping(raw: dict, name: str, defaults: dict, errors: dict[str, str]) -> dict:
    """The section `name` with missing keys filled in. Unknown keys are errors."""
    value = raw.get(name, defaults)
    if not isinstance(value, dict):
        errors[name] = "Must be a mapping."
        return copy.deepcopy(defaults)
    for key in value:
        if key not in defaults:
            errors[f"{name}.{key}"] = "Unknown setting."
    return {**copy.deepcopy(defaults), **{k: v for k, v in value.items() if k in defaults}}


def _http_url(value: str, path: str, errors: dict[str, str]) -> None:
    try:
        parts = urlsplit(value)
        parts.port  # raises ValueError for a bad port
        ok = parts.scheme in ("http", "https") and bool(parts.hostname) and not re.search(r"\s", value)
    except ValueError:
        ok = False
    if not ok:
        errors[path] = "Must be a URL starting with http:// or https://."


def _allow_rule(item: Any, path: str, errors: dict[str, str]) -> AllowRule:
    if not isinstance(item, dict):
        errors[path] = "Must be a mapping with path, bus or serial."
        return AllowRule()
    for key in item:
        if key not in ("path", "bus", "serial"):
            errors[f"{path}.{key}"] = "Unknown setting."
    values: dict[str, str | None] = {}
    for key in ("path", "bus", "serial"):
        values[key] = _opt_str(item.get(key), f"{path}.{key}", errors)
    if values["path"] is not None and not values["path"].startswith("/"):
        errors[f"{path}.path"] = "Must be an absolute device path such as /dev/sdb or /dev/mmcblk*."
    if values["bus"] is not None and values["bus"] not in BUSES:
        errors[f"{path}.bus"] = "Must be one of: " + ", ".join(BUSES) + "."
    if not any(values.values()) and not any(f"{path}.{k}" in errors for k in values):
        errors[path] = "Needs at least one of path, bus or serial."
    return AllowRule(**values)


def _is_masked_url(url: str) -> bool:
    try:
        return urlsplit(url).path == "/" + MASK
    except ValueError:
        return False


def _channel(item: Any, path: str, errors: dict[str, str]) -> dict[str, Any]:
    if not isinstance(item, dict):
        errors[path] = "Must be a mapping."
        return {}
    kind = item.get("type")
    if not isinstance(kind, str) or kind not in CHANNEL_DEFAULTS:
        errors[f"{path}.type"] = "Must be one of: " + ", ".join(CHANNEL_DEFAULTS) + "."
        return {}
    defaults = CHANNEL_DEFAULTS[kind]
    for key in item:
        if key not in defaults:
            errors[f"{path}.{key}"] = "Unknown setting."
    ch = {**defaults, **{k: v for k, v in item.items() if k in defaults}}
    for key, value in ch.items():
        if key == "port":
            _int(value, f"{path}.port", errors, 1, 65535)
        elif key == "security":
            _choice(value, f"{path}.security", errors, SECURITIES)
        elif key != "type":
            _str(value, f"{path}.{key}", errors)
    # A mask must have been resolved by unmask(); storing it would replace a secret with asterisks.
    for key in ("token", "password"):
        if ch.get(key) == MASK:
            errors[f"{path}.{key}"] = "Enter the value again."
    if kind in ("webhook", "ntfy") and isinstance(ch["url"], str) and ch["url"]:
        if kind == "webhook" and _is_masked_url(ch["url"]):
            errors[f"{path}.url"] = "Enter the full URL again."
        else:
            _http_url(ch["url"], f"{path}.url", errors)
        if kind == "ntfy" and not str(ch["topic"]).strip():
            errors[f"{path}.topic"] = "Must not be empty."
    if kind == "smtp" and isinstance(ch["host"], str) and ch["host"].strip():
        if re.search(r"\s", ch["host"]):
            errors[f"{path}.host"] = "Must not contain spaces."
        recipients = [a.strip() for a in str(ch["to"]).split(",")]
        if not all("@" in a for a in recipients):
            errors[f"{path}.to"] = "Must be one or more email addresses, separated by commas."
        if ch["from"] and "@" not in str(ch["from"]):
            errors[f"{path}.from"] = "Must be an email address."
    return ch


def parse(raw: dict) -> Config:
    errors: dict[str, str] = {}
    if not isinstance(raw, dict):
        raise ConfigError({"": "The config must be a mapping."})
    for key in raw:
        if key not in DEFAULTS:
            errors[str(key)] = "Unknown setting."

    schema = raw.get("schema", SCHEMA)
    if isinstance(schema, bool) or schema != SCHEMA:
        errors["schema"] = f"Unsupported schema version. This service reads version {SCHEMA}."

    s = _mapping(raw, "source", DEFAULTS["source"], errors)
    allow = tuple(
        _allow_rule(item, f"source.allow.{i}", errors)
        for i, item in enumerate(_list(s["allow"], "source.allow", errors))
    )
    subfolders = _str_list(s["subfolders"], "source.subfolders", errors)
    for i, sub in enumerate(subfolders):
        parts = sub.split("/")
        if sub.startswith("/") or ".." in parts:
            errors[f"source.subfolders.{i}"] = "Must be a folder inside the medium, without '..'."
    source = SourceConfig(
        allow,
        subfolders,
        _str_list(s["include"], "source.include", errors),
        _str_list(s["exclude"], "source.exclude", errors),
    )

    t = _mapping(raw, "target", DEFAULTS["target"], errors)
    root = _str(t["root"], "target.root", errors, required=True)
    if root.strip() and not os.path.isabs(root):
        errors["target.root"] = "Must be an absolute path."
    template = _str(t["template"], "target.template", errors)
    if isinstance(t["template"], str) and (problem := validate_template(template)):
        errors["target.template"] = problem
    date_format = _str(t["date_format"], "target.date_format", errors, required=True)
    if date_format.strip():
        try:
            if not datetime(2000, 1, 2, 3, 4, 5).strftime(date_format).strip():
                errors["target.date_format"] = "Produces an empty text."
        except (ValueError, UnicodeError):
            errors["target.date_format"] = "Is not a valid date format."
    reserve = t["reserve_gb"]
    if isinstance(reserve, bool) or not isinstance(reserve, (int, float)) or reserve < 0 or reserve != reserve:
        errors["target.reserve_gb"] = "Must be a number of GB, zero or more."
        reserve = 0
    owner = _opt_str(t["owner"], "target.owner", errors)
    if owner is not None and not re.fullmatch(r"\d+(:\d+)?", owner):
        errors["target.owner"] = "Must look like 1000:1000 (numeric user and group)."
    elif owner is not None and any(int(part) > ID_MAX for part in owner.split(":")):
        errors["target.owner"] = f"User and group ids must not be larger than {ID_MAX}."
    target = TargetConfig(root, template, date_format, reserve, owner)

    v = _mapping(raw, "verify", DEFAULTS["verify"], errors)
    verify = VerifyConfig(
        _choice(v["algorithm"], "verify.algorithm", errors, ALGORITHMS),
        _bool(v["dedup_media"], "verify.dedup_media", errors),
        _bool(v["dedup_files"], "verify.dedup_files", errors),
    )

    q = _mapping(raw, "queue", DEFAULTS["queue"], errors)
    queue = QueueConfig(_int(q["parallel"], "queue.parallel", errors, 1, 16))

    n = _mapping(raw, "notify", DEFAULTS["notify"], errors)
    channels = tuple(
        _channel(item, f"notify.channels.{i}", errors)
        for i, item in enumerate(_list(n["channels"], "notify.channels", errors))
    )
    notify = NotifyConfig(_int(n["progress_step_pct"], "notify.progress_step_pct", errors, 0, 100), channels)

    h = _mapping(raw, "hooks", DEFAULTS["hooks"], errors)
    on_state = _opt_str(h["on_state"], "hooks.on_state", errors)
    if on_state is not None:
        try:
            shlex.split(on_state)
        except ValueError:
            errors["hooks.on_state"] = "Has an unclosed quote."
    hooks = HooksConfig(on_state)

    u = _mapping(raw, "ui", DEFAULTS["ui"], errors)
    password_hash = u["password_hash"]
    if password_hash is not None:
        password_hash = _str(password_hash, "ui.password_hash", errors, required=True)
    ui = UiConfig(
        _bool(u["enabled"], "ui.enabled", errors),
        _int(u["port"], "ui.port", errors, 1, 65535),
        password_hash,
    )

    log_level = _choice(raw.get("log_level", DEFAULTS["log_level"]), "log_level", errors, LOG_LEVELS)

    if errors:
        raise ConfigError(errors)
    return Config(SCHEMA, source, target, verify, queue, notify, hooks, ui, log_level)


def migrate(raw: dict) -> tuple[dict, bool]:
    """Bring a file's content to the current schema. Returns the content and whether it changed."""
    version = raw.get("schema", SCHEMA)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ConfigError({"schema": "Must be a whole number of 1 or more."})
    if version > SCHEMA:
        raise ConfigError({"schema": f"Version {version} is newer than this service understands ({SCHEMA})."})
    changed = False
    while version < SCHEMA:
        raw = MIGRATIONS[version](copy.deepcopy(raw))
        version += 1
        raw["schema"] = version
        changed = True
    return raw, changed


def to_dict(cfg: Config) -> dict:
    return {
        "schema": cfg.schema,
        "source": {
            "allow": [
                {k: v for k, v in (("path", r.path), ("bus", r.bus), ("serial", r.serial)) if v is not None}
                for r in cfg.source.allow
            ],
            "subfolders": list(cfg.source.subfolders),
            "include": list(cfg.source.include),
            "exclude": list(cfg.source.exclude),
        },
        "target": {
            "root": cfg.target.root,
            "template": cfg.target.template,
            "date_format": cfg.target.date_format,
            "reserve_gb": cfg.target.reserve_gb,
            "owner": cfg.target.owner,
        },
        "verify": {
            "algorithm": cfg.verify.algorithm,
            "dedup_media": cfg.verify.dedup_media,
            "dedup_files": cfg.verify.dedup_files,
        },
        "queue": {"parallel": cfg.queue.parallel},
        "notify": {
            "progress_step_pct": cfg.notify.progress_step_pct,
            "channels": [copy.deepcopy(c) for c in cfg.notify.channels],
        },
        "hooks": {"on_state": cfg.hooks.on_state},
        "ui": {
            "enabled": cfg.ui.enabled,
            "port": cfg.ui.port,
            "password_hash": cfg.ui.password_hash,
        },
        "log_level": cfg.log_level,
    }


def check_target(cfg: Config) -> dict[str, str]:
    """Check that the target root exists and can be written to."""
    root = cfg.target.root
    try:
        mode = os.stat(root).st_mode
    except FileNotFoundError:
        return {"target.root": "The folder does not exist."}
    except OSError as e:
        return {"target.root": f"The folder cannot be read: {e.strerror}."}
    if not stat.S_ISDIR(mode):
        return {"target.root": "This is not a folder."}
    try:
        fd, name = tempfile.mkstemp(prefix=".ingest-write-test-", dir=root)
        os.close(fd)
        os.unlink(name)
    except OSError as e:
        return {"target.root": f"The folder is not writable: {e.strerror}."}
    return {}


# ---------------------------------------------------------------- secrets


def _mask_plain(value: Any) -> Any:
    return MASK if value not in ("", None) else value


def _mask_webhook_url(value: Any) -> Any:
    if value in ("", None):
        return value
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except (ValueError, AttributeError):
        return MASK
    if not parts.scheme or not host:
        return MASK
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}/{MASK}"


def _strip_credentials(value: Any) -> Any:
    """An ntfy server URL is shown as is, minus any user:password part."""
    if not isinstance(value, str) or "@" not in value:
        return value
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return MASK
    if not host:
        return MASK
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


_SECRET_FIELDS: dict[str, dict[str, Callable[[Any], Any]]] = {
    "webhook": {"url": _mask_webhook_url, "token": _mask_plain},
    "ntfy": {"url": _strip_credentials, "token": _mask_plain},
    "smtp": {"password": _mask_plain},
}


def _secret_fields(ch: dict) -> dict[str, Callable[[Any], Any]]:
    kind = ch.get("type")
    return _SECRET_FIELDS.get(kind, {}) if isinstance(kind, str) else {}


def _channels(raw: Any) -> list:
    notify = raw.get("notify") if isinstance(raw, dict) else None
    channels = notify.get("channels") if isinstance(notify, dict) else None
    return channels if isinstance(channels, list) else []


_REF_KEY = os.urandom(16)  # replaced by set_ref_key() so that a ref survives a restart


def set_ref_key(key: bytes) -> None:
    """Derive the ref key from something persistent, so a page loaded before a restart still saves."""
    global _REF_KEY
    _REF_KEY = hmac.new(key, b"channel-ref", hashlib.sha256).digest()


def _ref(index: int, channel: Any) -> str:
    """The place of a stored channel plus a tag of its whole content, secrets included.

    The tag shows that the list still holds the same channel at that place, and reveals nothing of it.
    """
    body = json.dumps(channel, sort_keys=True, default=str).encode()
    return f"{index}.{hmac.new(_REF_KEY, body, hashlib.sha256).hexdigest()[:16]}"


def mask(raw: dict) -> dict:
    """A copy of the config that is safe to show: secrets hidden, password hash left out."""
    out = copy.deepcopy(raw)
    if isinstance(out.get("ui"), dict):
        out["ui"].pop("password_hash", None)
    for i, (ch, original) in enumerate(zip(_channels(out), _channels(raw))):
        if isinstance(ch, dict):
            for field, fn in _secret_fields(ch).items():
                if field in ch:
                    ch[field] = fn(ch[field])
            # Where the channel is in the stored list. Two channels can have the same mask.
            ch["ref"] = _ref(i, original)
    return out


def _host_key(ch: dict) -> tuple[str, int | None] | None:
    """Where the channel sends its data, to refuse moving a secret to another host."""
    try:
        if ch.get("type") == "smtp":
            host = ch.get("host")
            return (host.strip().lower(), None) if isinstance(host, str) and host.strip() else None
        parts = urlsplit(ch.get("url"))
        return (parts.hostname.lower(), parts.port) if parts.hostname else None
    except (ValueError, AttributeError, TypeError):
        return None


def unmask(new: dict, old: dict) -> dict:
    """Put the stored secrets back into a config that came from the UI.

    A submitted value that equals the mask of an old value of a channel of the
    same type and host is replaced by the old value. The channel's `ref` (its
    place in the stored list when the settings were read, with a tag of its content)
    says which old channel that is, wherever it is now. If that channel is gone, a masked
    value has to be entered again. Without a ref all old channels are searched, and
    if they would give different secrets, the value has to be entered again. The password hash
    always comes from `old`.
    """
    out = copy.deepcopy(new)

    old_ui = old.get("ui") if isinstance(old.get("ui"), dict) else {}
    if out.get("ui") is None:
        out["ui"] = {}
    if isinstance(out["ui"], dict):
        out["ui"].pop("password_hash", None)
        if old_ui.get("password_hash") is not None:
            out["ui"]["password_hash"] = old_ui["password_hash"]

    old_channels = _channels(old)
    errors: dict[str, str] = {}
    for i, ch in enumerate(_channels(out)):
        if not isinstance(ch, dict):
            continue
        ref = ch.pop("ref", None)
        key = _host_key(ch)
        sources = old_channels
        stale = False
        if isinstance(ref, str):
            # With a ref, only the channel with the same content tag can give its secrets, wherever it is
            # now. If the stored list lost that channel, no other one may stand in for it.
            _, _, tag = ref.partition(".")
            sources = [
                oc for j, oc in enumerate(old_channels)
                if hmac.compare_digest(tag, _ref(j, oc).partition(".")[2])
            ][:1]
            stale = not sources
        if key is None:
            # No URL or host: the channel is inactive and sends nothing, so a secret cannot go to another place.
            # Clearing the URL is how a person turns a channel off, and it must not cost the saved secret.
            if isinstance(ref, str) and not stale:
                for field, fn in _secret_fields(ch).items():
                    submitted = ch.get(field)
                    if not isinstance(submitted, str) or not submitted:
                        continue
                    for oc in sources:
                        if (
                            isinstance(oc, dict)
                            and oc.get("type") == ch["type"]
                            and isinstance(oc.get(field), str)
                            and oc[field]
                            and fn(oc[field]) == submitted
                        ):
                            ch[field] = oc[field]
            continue
        for field, fn in _secret_fields(ch).items():
            submitted = ch.get(field)
            if not isinstance(submitted, str) or not submitted:
                continue
            if stale:
                if submitted == MASK or _is_masked_url(submitted):
                    errors[f"notify.channels.{i}.{field}"] = "The saved channels changed. Enter the value again."
                continue
            found = {
                oc[field]
                for oc in sources
                if isinstance(oc, dict)
                and oc.get("type") == ch["type"]
                and _host_key(oc) == key
                and isinstance(oc.get(field), str)
                and oc[field]
                and fn(oc[field]) == submitted
            }
            if len(found) == 1:
                ch[field] = found.pop()
            elif found:
                errors[f"notify.channels.{i}.{field}"] = "Two saved channels look the same here. Enter the value again."
    if errors:
        raise ConfigError(errors)
    return out


# ---------------------------------------------------------------- store


def _signature(st: os.stat_result) -> tuple[int, int, int]:
    return (st.st_mtime_ns, st.st_size, st.st_ino)


class ConfigStore:
    """The YAML file and the last good config parsed from it. Thread-safe."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self.error: str | None = None
        self._lock = threading.RLock()
        self._cfg: Config | None = None
        self._sig: tuple[int, int, int] | None = None

    def load(self) -> Config:
        with self._lock:
            try:
                if not self.path.exists():
                    cfg = parse({})
                    self._write(cfg)
                else:
                    raw, _ = self._read()
                    raw, migrated = migrate(raw)
                    cfg = parse(raw)
                    if migrated:
                        self._write(cfg)
                    self._tighten()
            except ConfigError as e:
                self.error = str(e)
                raise
            self._cfg = cfg
            self._sig = _signature(self.path.stat())
            self.error = None
            return cfg

    @property
    def current(self) -> Config:
        # No lock: save() and poll() hold it while they fsync, and every request and the watcher read this.
        # Reading a reference is atomic, and a Config is immutable.
        cfg = self._cfg
        if cfg is not None:
            return cfg
        with self._lock:
            return self._cfg if self._cfg is not None else self.load()

    def raw(self) -> dict:
        return to_dict(self.current)

    def save(self, raw: dict) -> Config:
        with self._lock:
            cfg = parse(raw)
            self._write(cfg)
            self._cfg = cfg
            self._sig = _signature(self.path.stat())
            self.error = None
            return cfg

    def update(self, fn: Callable[[dict], dict | None]) -> Config:
        """Read, change and save under one lock. `fn` edits the dict in place or returns a new one."""
        with self._lock:
            self.poll()
            raw = self.raw()
            result = fn(raw)
            return self.save(raw if result is None else result)

    def poll(self) -> bool:
        """Reload if the file changed. True if the config is now different.

        A broken file keeps the last good config and sets `error`.
        """
        with self._lock:
            if self._cfg is None:
                self.load()
                return True
            try:
                sig = _signature(self.path.stat())
            except OSError as e:
                self.error = f"The config file cannot be read: {e.strerror}. Keeping the last good settings."
                return False
            if sig == self._sig:
                return False
            try:
                raw, (before, after) = self._read()
                if before != after:
                    return False  # still being written; look again on the next poll
                raw, migrated = migrate(raw)
                cfg = parse(raw)
            except ConfigError as e:
                self._sig = sig
                self.error = f"The config file is invalid. Keeping the last good settings. {e}"
                return False
            if migrated:
                self._write(cfg)
                sig = _signature(self.path.stat())
            self._tighten()
            changed = cfg != self._cfg
            self._cfg, self._sig, self.error = cfg, sig, None
            return changed

    def _read(self) -> tuple[dict, tuple[tuple, tuple]]:
        """Parse the file. Error texts never contain file content, which may hold secrets."""
        try:
            with open(self.path, "rb") as f:
                before = _signature(os.fstat(f.fileno()))
                data = f.read()
                after = _signature(os.fstat(f.fileno()))
            raw = yaml.safe_load(data.decode("utf-8"))
        except UnicodeDecodeError:
            raise ConfigError({"file": "The file is not valid UTF-8."}) from None
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            where = f" near line {mark.line + 1}" if mark is not None else ""
            raise ConfigError({"file": f"The file is not valid YAML{where}."}) from None
        if raw is None:
            # An editor may have truncated the file; defaults would drop the password.
            raise ConfigError({"file": "The file is empty."})
        if not isinstance(raw, dict):
            raise ConfigError({"file": "The file must contain a mapping."})
        return raw, (before, after)

    def _tighten(self) -> None:
        """Hand edits may leave the file readable by others."""
        try:
            if self.path.stat().st_mode & 0o077:
                os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _write(self, cfg: Config) -> None:
        data = yaml.safe_dump(to_dict(cfg), sort_keys=False, allow_unicode=True).encode("utf-8")
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".config-", suffix=".tmp")  # created with mode 0600
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        dir_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
