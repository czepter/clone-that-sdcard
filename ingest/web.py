"""JSON API and static UI."""

from __future__ import annotations

import base64
import copy
import dataclasses
import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, request, send_from_directory, session
from werkzeug.exceptions import HTTPException
from werkzeug.routing import PathConverter

from . import __version__, config, devices, naming, notify
from .models import RESULTS, ImportRecord
from .notify import import_dict, text

log = logging.getLogger("ingest.web")

# The built web interface (ui/, built by the Dockerfile). INGEST_STATIC points the service at another folder.
STATIC_DIR = Path(__file__).parent / "static"
ASSET_CACHE = "public, max-age=31536000, immutable"  # file names under assets/ carry a hash of their content
MIN_PASSWORD = 8
MAX_PASSWORD = 1024
SCAN_STUCK_SECONDS = 60  # /healthz fails when the device scan has not finished for this long
SUPPORTED_FS = {"exfat", "vfat", "ntfs", "ntfs3", "ext2", "ext3", "ext4"}
PUBLIC_ENDPOINTS = {"api_session", "api_setup", "api_login"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MESSAGES = {
    400: "Bad request.",
    401: "Login required.",
    403: "Forbidden.",
    404: "Not found.",
    405: "Method not allowed.",
    413: "The request is too large.",
    415: "Send JSON with Content-Type: application/json.",
    429: "Too many requests.",
    500: "Internal error.",
}


BAD_RESULTS = ("failed", "aborted", "interrupted")


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


# ------------------------------------------------------------------- passwords

_SCRYPT = (2**14, 8, 1)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    n, r, p = _SCRYPT
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024)
    return "scrypt${}${}${}${}${}".format(n, r, p, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def check_password(password: str, stored: str | None) -> bool:
    try:
        scheme, n, r, p, salt, digest = (stored or "").split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
            maxmem=128 * 1024 * 1024, dklen=len(expected),
        )
    except (ValueError, UnicodeEncodeError):
        return False
    return hmac.compare_digest(actual, expected)


class LoginLimiter:
    """Per client delay after repeated failures. It grows to a cap and fades out, so nobody is locked out for good."""

    FREE_TRIES = 5
    BASE_DELAY = 30.0
    MAX_DELAY = 900.0
    FORGET_AFTER = 3600.0
    MAX_CLIENTS = 1024

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, tuple[int, float, float]] = {}  # fails, locked until, last failure

    def wait_time(self, key: str) -> float:
        with self._lock:
            entry = self._state.get(key)
            return max(0.0, entry[1] - self.clock()) if entry else 0.0

    def failed(self, key: str) -> None:
        with self._lock:
            now = self.clock()
            fails, _, last = self._state.get(key, (0, 0.0, now))
            if now - last > self.FORGET_AFTER:
                fails = 0
            fails += 1
            locked = 0.0
            if fails >= self.FREE_TRIES:
                locked = now + min(self.MAX_DELAY, self.BASE_DELAY * 2 ** (fails - self.FREE_TRIES))
            self._state[key] = (fails, locked, now)
            if len(self._state) > self.MAX_CLIENTS:
                oldest = sorted(self._state, key=lambda k: self._state[k][2])[: len(self._state) // 2]
                for k in oldest:
                    del self._state[k]

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._state.pop(key, None)


# ----------------------------------------------------------------------- JSON


def clean(value: Any) -> Any:
    """Make a structure safe for JSON: valid Unicode, ISO dates, lists instead of tuples."""
    if isinstance(value, str):
        return text(value)
    if isinstance(value, dict):
        return {text(str(k)): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def reply(data: Any, status: int = 200) -> Response:
    response = jsonify(clean(data))
    response.status_code = status
    return response


def entry_dict(entry: Any) -> dict[str, Any]:
    return {
        "path": text(entry.path),
        "size": entry.size,
        "mtime_ns": entry.mtime_ns,
        "algorithm": entry.algorithm,
        "checksum": entry.checksum,
        "status": entry.status,
        "existing_path": None if entry.existing_path is None else text(entry.existing_path),
        "error": None if entry.error is None else text(entry.error),
    }


def file_error_dict(item: Any) -> dict[str, str | None]:
    if isinstance(item, dict):
        path, error = item.get("path"), item.get("error")
    elif isinstance(item, (tuple, list)):
        path, error = item[0], item[1]
    else:
        path, error = item.path, item.error
    return {"path": text(str(path)), "error": None if error is None else text(str(error))}


def manifest_stream(record: ImportRecord, entries: Callable[[], Iterable[Any]]) -> Iterator[bytes]:
    """Write the manifest in chunks so a card with hundreds of thousands of files never sits in memory."""

    def dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    try:
        yield f'{{"import":{dump(import_dict(record))},"files":['.encode()
        chunk: list[str] = []
        first = True
        for entry in entries():
            chunk.append(dump(entry_dict(entry)))
            if len(chunk) >= 500:
                yield (("" if first else ",") + ",".join(chunk)).encode()
                first, chunk = False, []
        if chunk:
            yield (("" if first else ",") + ",".join(chunk)).encode()
        yield b"]}"
    except Exception:
        # The response has started, so the status cannot change. The cut-off JSON tells the client.
        log.exception("manifest stream for %s failed", record.id)
        raise


# ------------------------------------------------------------------------ app


class _NotApi(PathConverter):
    """A path that does not start with api/, so unknown /api URLs stay 404 for every method."""

    regex = r"(?!api(?:/|$))[^/].*?"


def _load_secret(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        key = path.read_bytes()
        if len(key) >= 32:
            return key
        raise RuntimeError(f"{path} is too short to be a session key. Delete it to create a new one.") from None
    with os.fdopen(fd, "wb") as handle:
        key = os.urandom(32)
        handle.write(key)
    return key


def _positive_int(name: str, default: int, maximum: int | None = None, minimum: int = 0) -> int:
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(400, f"{name} must be a number.") from None
    if value < minimum or (maximum is not None and value > maximum):
        raise ApiError(400, f"{name} is out of range.")
    return value


def _json_body() -> dict[str, Any]:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "The body must be a JSON object.")
    return data


def _password_field(data: dict[str, Any], name: str, *, check_length: bool) -> str:
    value = data.get(name)
    if not isinstance(value, str):
        raise ApiError(400, f"{name} must be a string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(400, f"{name} is not valid text.") from None
    if check_length and len(value) < MIN_PASSWORD:
        raise ApiError(422, f"The password needs at least {MIN_PASSWORD} characters.")
    if len(value) > MAX_PASSWORD:
        raise ApiError(400, f"{name} is too long.")
    return value


def allow_rule(disk: Any) -> dict[str, str]:
    """The rule that the Devices button adds for a disk. The serial of a card in a built-in slot is the card's
    own, so it would allow only this card; the slot is allowed by its path instead."""
    return {"serial": disk.serial} if disk.serial and disk.bus != "mmc" else {"path": disk.path}


def create_app(config_store: Any, store: Any, jobs: Any, watcher: Any, notifier: Any, data_dir: str | os.PathLike[str]) -> Flask:
    static_dir = Path(os.environ.get("INGEST_STATIC") or STATIC_DIR)
    app = Flask(__name__, static_folder=None)
    app.url_map.converters["page"] = _NotApi
    app.secret_key = _load_secret(Path(data_dir) / "session.key")
    config.set_ref_key(app.secret_key)
    app.config.update(
        SESSION_COOKIE_NAME="ingest_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        MAX_CONTENT_LENGTH=1024 * 1024,
        JSON_SORT_KEYS=False,
    )
    limiter = LoginLimiter()
    app.extensions["login_limiter"] = limiter
    started = config_store.current
    # The server is bound once; the log level is applied while running.
    started_with = {"ui.port": started.ui.port, "ui.enabled": started.ui.enabled}

    def current_fingerprint() -> str | None:
        stored = config_store.current.ui.password_hash
        if not stored:
            return None
        return hmac.new(app.secret_key, stored.encode(), hashlib.sha256).hexdigest()

    def authenticated() -> bool:
        expected = current_fingerprint()
        got = session.get("pw")
        return expected is not None and isinstance(got, str) and hmac.compare_digest(got, expected)

    def log_in() -> None:
        session.clear()
        session.permanent = True
        session["pw"] = current_fingerprint()

    def session_info() -> dict[str, Any]:
        return {"setup_required": current_fingerprint() is None, "authenticated": authenticated(), "version": __version__}

    def throttled(key: str) -> None:
        wait = limiter.wait_time(key)
        if wait > 0:
            seconds = math.ceil(wait)
            raise ApiError(429, f"Too many wrong passwords. Try again in {seconds} seconds.", retry_after=seconds)

    # ---- request rules

    @app.before_request
    def guard() -> None:
        if request.endpoint is None:
            return  # unknown URL or method: let the 404 or 405 handler answer
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != request.host.lower():
                raise ApiError(403, "The request comes from another site.")
            if request.mimetype != "application/json":
                raise ApiError(415, MESSAGES[415])
        if request.path.startswith("/api/") and request.endpoint not in PUBLIC_ENDPOINTS and not authenticated():
            raise ApiError(401, MESSAGES[401])

    @app.after_request
    def add_headers(response: Response) -> Response:
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(ApiError)
    def on_api_error(exc: ApiError) -> Response:
        extra = dict(exc.extra)
        retry_after = extra.pop("retry_after", None)
        response = reply({"error": exc.message, **extra}, exc.status)
        if retry_after is not None:
            response.headers["Retry-After"] = str(retry_after)
        return response

    @app.errorhandler(HTTPException)
    def on_http_error(exc: HTTPException) -> Any:
        if not request.path.startswith("/api/"):
            return exc
        status = exc.code or 500
        response = reply({"error": MESSAGES.get(status, exc.name)}, status)
        if status == 405 and getattr(exc, "valid_methods", None):
            response.headers["Allow"] = ", ".join(exc.valid_methods)
        return response

    @app.errorhandler(Exception)
    def on_crash(exc: Exception) -> Any:
        log.exception("unhandled error on %s %s", request.method, request.path)
        if request.path.startswith("/api/"):
            return reply({"error": MESSAGES[500]}, 500)
        return Response("Internal error.\n", 500, mimetype="text/plain")

    # ---- static files

    @app.get("/healthz")
    def healthz() -> Response:
        # A scan that has not finished for a minute means the service cannot see its readers: the container is
        # reported unhealthy, so that a supervisor can restart it.
        age = watcher.scan_age()
        if age > SCAN_STUCK_SECONDS:
            return reply({"ok": False, "error": "The device scan is stuck."}, 503)
        return reply({"ok": True})

    @app.get("/", defaults={"filename": "index.html"})
    @app.get("/<page:filename>")
    def static_file(filename: str) -> Response:
        if not (static_dir / "index.html").is_file():
            return Response(f"The web interface is not built: {static_dir}/index.html is missing.\n", 404, mimetype="text/plain")
        response = send_from_directory(static_dir, filename)
        # A hashed file never changes under its name. Everything else, above all index.html, is checked on every
        # load, so that a new version reaches the browser at once.
        response.headers["Cache-Control"] = ASSET_CACHE if filename.startswith("assets/") else "no-cache"
        return response

    # ---- session

    @app.get("/api/session")
    def api_session() -> Response:
        return reply(session_info())

    @app.post("/api/setup")
    def api_setup() -> Response:
        password = _password_field(_json_body(), "password", check_length=True)
        hashed = hash_password(password)

        def set_password(raw: dict[str, Any]) -> dict[str, Any]:
            if raw["ui"].get("password_hash"):  # checked under the config lock
                raise ApiError(409, "A password is already set.")
            raw["ui"]["password_hash"] = hashed
            return raw

        config_store.update(set_password)
        log_in()
        return reply(session_info())

    @app.post("/api/login")
    def api_login() -> Response:
        client = request.remote_addr or "?"
        throttled(client)
        password = _password_field(_json_body(), "password", check_length=False)
        stored = config_store.current.ui.password_hash
        if not stored:
            raise ApiError(409, "No password is set yet.")
        if not check_password(password, stored):
            limiter.failed(client)
            raise ApiError(401, "Wrong password.")
        limiter.succeeded(client)
        log_in()
        return reply(session_info())

    @app.post("/api/logout")
    def api_logout() -> Response:
        session.clear()
        return reply({"ok": True})

    @app.post("/api/password")
    def api_password() -> Response:
        client = request.remote_addr or "?"
        throttled(client)
        data = _json_body()
        current = _password_field(data, "current", check_length=False)
        new = _password_field(data, "new", check_length=True)
        hashed = hash_password(new)

        def change(raw: dict[str, Any]) -> dict[str, Any]:
            if not check_password(current, raw["ui"].get("password_hash")):
                raise ApiError(401, "The current password is wrong.")
            raw["ui"]["password_hash"] = hashed
            return raw

        try:
            config_store.update(change)
        except ApiError:
            limiter.failed(client)
            raise
        limiter.succeeded(client)
        log_in()  # the new hash invalidates every other session; this one gets a fresh cookie
        return reply({"ok": True})

    # ---- status and history

    def media_status() -> list[dict[str, Any]]:
        """The media that are in now, and what became of each: the page tells the person which card is safe."""
        rules = config_store.current.source.allow
        items = []
        for disk in watcher.snapshot():
            allowed = devices.matches(disk, rules)
            if not (allowed or disk.removable or disk.bus in ("usb", "mmc")):
                continue  # the host's own disks
            record, error = None, None
            in_use = allowed and jobs.host_use(disk)
            if allowed and not in_use:
                import_id, error = jobs.medium_info(disk)
                record = store.get(import_id) if import_id else None
                if import_id and (record is None or record.result is None):
                    # The history could not store the end of this import; the service still knows it.
                    record = jobs.unsaved_record(disk) or record
            items.append(
                {
                    "device": disk.path,
                    "label": next((p.label for p in disk.partitions if p.label), None),
                    "serial": disk.serial,
                    "allowed": allowed,
                    "import": import_dict(record) if record else None,
                    "error": error,
                    "in_use": in_use,
                }
            )
        return items

    @app.get("/api/status")
    def api_status() -> Response:
        snapshot = jobs.status()
        running = list(snapshot.get("jobs", []))
        items, _ = store.list(limit=10)
        last = next((r for r in items if r.result), None)
        media = media_status()
        state = snapshot.get("state")
        if not state:
            if running:
                states = {j.get("state") for j in running}
                state = "verifying" if "verifying" in states else "copying" if "copying" in states else running[0].get("state")
            else:
                bad = any(m["error"] or (m["import"] and m["import"]["result"] in BAD_RESULTS) for m in media)
                state = "error" if bad or (last is not None and last.result == "failed") else "idle"
        return reply(
            {
                "state": state,
                "jobs": running,
                "last": import_dict(last) if last else None,
                "media": media,
                "config_error": config_store.error,
                # How old the device list behind "media" is. A scan that hangs leaves the list as it was, and the
                # page must not call a card that may be gone safe to remove.
                "scan_age_s": round(watcher.scan_age(), 1),
                # The clock of the service, so that the page can say how long ago an import ended without
                # trusting the clock of the phone.
                "now": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        )

    @app.post("/api/imports/<import_id>/cancel")
    def api_cancel(import_id: str) -> Response:
        if store.get(import_id) is None:
            raise ApiError(404, "No such import.")
        if not jobs.cancel(import_id):
            raise ApiError(409, "This import is not running.")
        return reply({"ok": True}, 202)

    @app.get("/api/imports")
    def api_imports() -> Response:
        result = request.args.get("result") or None
        if result is not None and result not in RESULTS:
            raise ApiError(400, "Unknown result filter.")
        limit = _positive_int("limit", 50, maximum=500, minimum=1)
        offset = _positive_int("offset", 0)
        items, total = store.list(result=result, limit=limit, offset=offset)
        return reply({"items": [import_dict(r) for r in items], "total": total})

    @app.get("/api/imports/<import_id>")
    def api_import(import_id: str) -> Response:
        record = store.get(import_id)
        if record is None:
            raise ApiError(404, "No such import.")
        return reply(
            {
                **import_dict(record),
                "manifest_entries": store.count_files(import_id),
                "file_errors": [file_error_dict(e) for e in store.file_errors(import_id)],
            }
        )

    @app.get("/api/imports/<import_id>/manifest")
    def api_manifest(import_id: str) -> Response:
        record = store.get(import_id)
        if record is None:
            raise ApiError(404, "No such import.")
        filename = "manifest-" + re.sub(r"[^A-Za-z0-9._-]", "_", record.id) + ".json"
        return Response(
            manifest_stream(record, lambda: store.files(import_id)),
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # ---- settings

    def restart_for() -> list[str]:
        now = config_store.current
        current = {"ui.port": now.ui.port, "ui.enabled": now.ui.enabled}
        return [key for key, value in current.items() if value != started_with[key]]

    def revision_of(raw: dict[str, Any]) -> str:
        """A keyed hash of the stored settings. The password hash is left out: changing the password in the same
        page must not make the page's own settings look out of date."""
        body = copy.deepcopy(raw)
        if isinstance(body.get("ui"), dict):
            body["ui"].pop("password_hash", None)
        text = json.dumps(body, sort_keys=True, default=str).encode()
        return hmac.new(app.secret_key, b"settings-revision" + text, hashlib.sha256).hexdigest()[:24]

    def settings_view() -> dict[str, Any]:
        waiting = restart_for()
        raw = config_store.raw()
        return {"config": config.mask(raw), "revision": revision_of(raw), "restart_required": bool(waiting), "restart_for": waiting}

    @app.get("/api/settings")
    def api_settings() -> Response:
        return reply(settings_view())

    @app.put("/api/settings")
    def api_save_settings() -> Response:
        body = _json_body()
        submitted = body.get("config")
        if not isinstance(submitted, dict):
            raise ApiError(400, "config must be a JSON object.")
        revision = body.get("revision")
        if not isinstance(revision, str):
            raise ApiError(400, "revision must be the revision that GET /api/settings returned.")

        def check_revision(raw: dict[str, Any]) -> None:
            if not hmac.compare_digest(revision, revision_of(raw)):
                raise ApiError(
                    409,
                    "The settings were changed since this page loaded them, for example by a device that was added to the allow-list "
                    "or by an edit of the config file. Nothing was saved.",
                )

        def validate(raw: dict[str, Any]) -> tuple[dict[str, Any], Any]:
            try:
                merged = config.unmask(submitted, raw)
                return merged, config.parse(merged)
            except config.ConfigError as exc:
                raise ApiError(422, "The settings are not valid.", errors=exc.errors) from None

        # Checking the target touches the disk, which can be slow on a busy NAS. Do it before the config lock is
        # taken: the watcher polls the config under that lock, and a wait there stops the scan for new cards.
        stored = config_store.raw()
        check_revision(stored)
        _, first = validate(stored)
        problems = config.check_target(first)
        if problems:
            raise ApiError(422, "The settings are not valid.", errors=problems)
        checked = first.target.root

        def apply(raw: dict[str, Any]) -> dict[str, Any]:
            check_revision(raw)
            merged, cfg = validate(raw)
            if cfg.target.root != checked:  # the stored settings changed meanwhile
                problems = config.check_target(cfg)
                if problems:
                    raise ApiError(422, "The settings are not valid.", errors=problems)
            raw.clear()
            raw.update(merged)
            return raw

        config_store.update(apply)
        return reply(settings_view())

    @app.post("/api/settings/preview")
    def api_preview() -> Response:
        data = _json_body()
        template, date_format = data.get("template"), data.get("date_format")
        if not isinstance(template, str) or not isinstance(date_format, str):
            raise ApiError(400, "template and date_format must be strings.")
        problem = naming.validate_template(template)
        if problem:
            return reply({"error": problem})
        last = store.last_medium()
        label, serial, camera = ("SDCARD", "0123456789", "Camera") if last is None else (last.label, last.serial, last.camera)
        root = Path(config_store.current.target.root)
        try:
            name = naming.pick_name(
                template, date_format,
                exists=lambda rel: store.target_name_used(rel) or (root / rel).exists(),
                when=datetime.now().astimezone(), label=label, serial=serial, camera=camera,
            )
        except (ValueError, RuntimeError) as exc:
            return reply({"error": f"The date format does not work: {exc}" if isinstance(exc, ValueError) else str(exc)})
        return reply({"name": name, "based_on": "sample values" if last is None else "the last medium"})

    @app.post("/api/settings/test-target")
    def api_test_target() -> Response:
        root = _json_body().get("root")
        if not isinstance(root, str) or not root.strip():
            raise ApiError(400, "root must be a path.")
        current = config_store.current
        probe = dataclasses.replace(current, target=dataclasses.replace(current.target, root=root))
        problems = config.check_target(probe)
        if problems:
            return reply({"ok": False, "free_bytes": None, "error": next(iter(problems.values()))})
        stat = os.statvfs(root)
        return reply({"ok": True, "free_bytes": stat.f_bavail * stat.f_frsize, "error": None})

    @app.post("/api/settings/test-channel")
    def api_test_channel() -> Response:
        data = _json_body()
        channel, index = data.get("channel"), data.get("index")
        if not isinstance(channel, dict) or not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise ApiError(400, "channel must be an object and index a number.")
        old = config_store.raw()
        channels = list(old["notify"]["channels"])
        if index < len(channels):
            channels[index] = channel
        else:
            channels.append(channel)
            index = len(channels) - 1
        try:
            restored = config.unmask({**old, "notify": {**old["notify"], "channels": channels}}, old)
        except config.ConfigError as exc:
            return reply({"ok": False, "error": next(iter(exc.errors.values()))})
        try:
            notify.test_channel(restored["notify"]["channels"][index])
        except notify.ChannelError as exc:
            return reply({"ok": False, "error": str(exc)})
        except Exception as exc:
            log.warning("channel test crashed: %s", type(exc).__name__)
            return reply({"ok": False, "error": "The test failed unexpectedly."})
        return reply({"ok": True, "error": None})

    # ---- devices

    @app.get("/api/devices")
    def api_devices() -> Response:
        rules = config_store.current.source.allow
        busy = {r.device for r in store.running()}
        items = [
            {
                "name": d.name,
                "path": d.path,
                "size": d.size,
                "bus": d.bus,
                "removable": d.removable,
                "serial": d.serial,
                "allowed": devices.matches(d, rules),
                "rule": allow_rule(d),
                "in_use_by_import": d.path in busy,
                "partitions": [
                    {"path": p.path, "size": p.size, "fs_type": p.fs_type, "label": p.label, "supported": p.fs_type in SUPPORTED_FS}
                    for p in d.partitions
                ],
            }
            for d in watcher.snapshot()
        ]
        return reply({"items": items})

    @app.post("/api/devices/allow")
    def api_allow() -> Response:
        name = _json_body().get("name")
        disk = next((d for d in watcher.snapshot() if d.name == name), None)
        if disk is None:
            raise ApiError(404, "That device is not present any more.")
        rule = allow_rule(disk)

        def add(raw: dict[str, Any]) -> dict[str, Any]:
            if rule not in raw["source"]["allow"]:
                raw["source"]["allow"].append(dict(rule))
            return raw

        config_store.update(add)
        return reply(rule)

    return app
