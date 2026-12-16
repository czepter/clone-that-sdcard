"""Notifications: channels, the queues that feed them and the state hook."""

from __future__ import annotations

import http.client
import json
import logging
import queue
import shlex
import smtplib
import ssl
import subprocess
import threading
import unicodedata
from collections.abc import Callable
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid
from typing import Any
from urllib.parse import urlsplit

from .models import Event, ImportRecord

log = logging.getLogger("ingest.notify")

TIMEOUT = 10.0  # seconds, per connection and per hook run
BACKOFF = (1.0, 4.0)  # pause before the 2nd and 3rd attempt
ATTEMPTS = len(BACKOFF) + 1
QUEUE_LIMIT = 100  # per channel; a dead channel must not grow memory
MAX_LISTED_FILES = 20
MAX_LISTED_WARNINGS = 3

CHANNELS: dict[str, type[Channel]] = {}


class ChannelError(Exception):
    """A send failed. The text is meant for people and never holds a secret."""


# ---------------------------------------------------------------- text helpers


def text(value: str) -> str:
    """Make a string valid Unicode. Undecodable file name bytes become U+FFFD."""
    try:
        raw = value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raw = value.encode("utf-8", "replace")
    return raw.decode("utf-8", "replace")


def one_line(value: str, limit: int = 120) -> str:
    """Single line without control characters, safe for mail subjects and titles."""
    cleaned = []
    for ch in text(value):
        category = unicodedata.category(ch)
        if category == "Cf":
            continue
        cleaned.append(" " if category in ("Cc", "Zl", "Zp") else ch)
    line = " ".join("".join(cleaned).split())
    return line if len(line) <= limit else line[: limit - 3] + "..."


def human_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _notes(r: ImportRecord) -> str:
    """Files left out by the filters and the warnings, as sentences to put after a success."""
    parts = []
    if r.excluded:
        parts.append(
            f"{_count(r.excluded, 'file')} on the medium {'was' if r.excluded == 1 else 'were'} "
            "left out by the source filters and not copied."
        )
    if r.warnings:
        shown = [one_line(w, 200) for w in r.warnings[:MAX_LISTED_WARNINGS]]
        more = len(r.warnings) - len(shown)
        parts.append(f"Warnings ({len(r.warnings)}): " + " ".join(shown) + (f" and {more} more." if more > 0 else ""))
    return " ".join(parts)


def import_dict(r: ImportRecord) -> dict[str, Any]:
    """The Import object of the API and of webhook bodies."""

    def opt(value: str | None) -> str | None:
        return None if value is None else text(value)

    duration = None
    if r.finished_at is not None:
        duration = round((r.finished_at - r.started_at).total_seconds(), 1)
    return {
        "id": text(r.id),
        "started_at": r.started_at.isoformat(),
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "device": text(r.device),
        "label": opt(r.label),
        "serial": opt(r.serial),
        "camera": opt(r.camera),
        "fs_type": opt(r.fs_type),
        "files": r.files,
        "bytes": r.bytes,
        "duration_s": duration,
        "state": r.state,
        "result": r.result,
        "target_path": opt(r.target_path),
        "incomplete_path": opt(r.incomplete_path),
        "error": opt(r.error),
        "warnings": [text(w) for w in r.warnings],
        "excluded": r.excluded,
    }


def describe(event: Event) -> tuple[str, str]:
    """Short title and a message a person can act on."""
    r = event.record
    if event.kind == "test":
        return (
            "Test message",
            "This is a test message from the ingest service. If you can read it, this channel works.",
        )
    name = one_line(r.label or "") or one_line(r.device) or "medium"
    if event.kind == "started":
        return (
            f"Import started: {name}",
            f"Started importing {name} from {one_line(r.device)}. "
            "Do not remove the medium until the result is reported.",
        )
    if event.kind == "progress":
        pct = "" if event.percent is None else f" {event.percent}%"
        return f"Importing {name}:{pct}".rstrip(":"), f"{name}: import{pct} done. Do not remove the medium yet."
    if event.kind == "verified":
        copied = (
            f"Copied {_count(r.files, 'file')} ({human_bytes(r.bytes)}) to {text(r.target_path)} "
            "and checked every copied file against the medium."
            if r.target_path
            else f"All {_count(r.files, 'file')} ({human_bytes(r.bytes)}) were already in the target, "
            "and each was checked against the medium. Nothing new was copied."
        )
        notes = _notes(r)
        title = f"Import verified with warnings: {name}" if r.warnings else f"Import verified: {name}"
        message = f"{copied} All files are verified. {notes} You can remove the medium now."
        return title, " ".join(message.split())
    if event.kind == "failed":
        lines = [f"The import of {name} failed: {one_line(r.error or 'unknown error', 300)}"]
        files = event.failed_files
        if files:
            lines.append(f"Files with errors ({len(files)}):")
            lines += [f"- {one_line(f, 200)}" for f in files[:MAX_LISTED_FILES]]
            if len(files) > MAX_LISTED_FILES:
                lines.append(f"and {len(files) - MAX_LISTED_FILES} more.")
        lines.append("The medium was not changed. Keep it until the import has worked.")
        return f"Import failed: {name}", "\n".join(lines)
    if event.kind == "already_imported":
        earlier = text(r.target_path or "an earlier folder")
        message = (
            f"{name} was imported before. Earlier folder: {earlier}. Nothing was copied. "
            "The medium was recognised by its file names, sizes and times; its content was not compared. "
            f"{_notes(r)} You can remove the medium."
        )
        return f"Already imported: {name}", " ".join(message.split())
    if event.kind == "aborted":
        reason = one_line(r.error or "The import was stopped before it finished.", 300)
        return (
            f"Import aborted: {name}",
            f"{reason} The partial copy was deleted. Insert the medium again to import it.",
        )
    if event.kind == "interrupted":
        return (
            f"Import interrupted: {name}",
            f"The service stopped while importing {name}. Insert the medium again to import it.",
        )
    return f"Import event: {event.kind}", f"{name}: {event.kind}"


# -------------------------------------------------------------------- channels


class Channel:
    """One destination. `send` raises ChannelError (or anything else) on failure."""

    required_key = "url"  # the field that must be filled for the channel to count as active
    secret_keys: tuple[str, ...] = ()

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    @property
    def active(self) -> bool:
        return bool(str(self.config.get(self.required_key) or "").strip())

    def send(self, event: Event) -> None:
        raise NotImplementedError

    def scrub(self, message: str) -> str:
        for key in self.secret_keys:
            secret = str(self.config.get(key) or "")
            if secret:
                message = message.replace(secret, "***")
        return message


def _reason(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "the TLS certificate was not accepted"
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return type(exc).__name__


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> None:
    """POST without following redirects, so a token never travels to another host."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise ChannelError("The URL is not valid.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ChannelError("The URL must start with http:// or https:// and name a host.")
    shown = parts.hostname + (f":{port}" if port else "")  # no user info, path or query
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    conn_class = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_class(parts.hostname, port, timeout=TIMEOUT)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        conn.request("POST", target, body, {"Content-Type": "application/json", **headers})
        response = conn.getresponse()
        response.read(65536)
        status = response.status
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise ChannelError(f"Could not reach {shown}: {_reason(exc)}.") from None
    finally:
        conn.close()
    if 300 <= status < 400:
        raise ChannelError(f"{shown} answered with a redirect (HTTP {status}). Redirects are not followed. Use the final URL.")
    if status >= 400:
        raise ChannelError(f"{shown} answered HTTP {status}.")


class WebhookChannel(Channel):
    secret_keys = ("token", "url")

    def send(self, event: Event) -> None:
        title, message = describe(event)
        payload = {
            "event": event.kind,
            "title": title,
            "message": message,
            "percent": event.percent,
            "import": import_dict(event.record),
        }
        headers = {}
        if self.config.get("token"):
            headers["Authorization"] = f"Bearer {self.config['token']}"
        _post_json(self.config["url"], payload, headers)


class NtfyChannel(Channel):
    secret_keys = ("token", "url")
    priorities = {"progress": 2, "failed": 4, "interrupted": 4}
    tags = {
        "verified": "white_check_mark",
        "already_imported": "information_source",
        "failed": "x",
        "aborted": "warning",
        "interrupted": "warning",
    }

    def send(self, event: Event) -> None:
        topic = str(self.config.get("topic") or "").strip()
        if not topic:
            raise ChannelError("The ntfy channel needs a topic.")
        title, message = describe(event)
        # JSON publishing keeps non-ASCII titles out of HTTP headers.
        payload: dict[str, Any] = {
            "topic": topic,
            "title": title,
            "message": message,
            "priority": self.priorities.get(event.kind, 3),
        }
        if event.kind in self.tags:
            payload["tags"] = [self.tags[event.kind]]
        headers = {}
        if self.config.get("token"):
            headers["Authorization"] = f"Bearer {self.config['token']}"
        _post_json(self.config["url"], payload, headers)


class SmtpChannel(Channel):
    required_key = "host"
    secret_keys = ("password",)
    default_ports = {"tls": 465, "starttls": 587, "none": 25}

    def send(self, event: Event) -> None:
        cfg = self.config
        sender = str(cfg.get("from") or "").strip() or "ingest@localhost"
        recipients_field = str(cfg.get("to") or "")
        if any(c in sender + recipients_field for c in "\r\n"):
            raise ChannelError("An address contains a line break.")
        recipients = [addr for _, addr in getaddresses([recipients_field]) if "@" in addr]
        if not recipients:
            raise ChannelError("The mail channel has no valid recipient address.")
        security = str(cfg.get("security") or "starttls")
        if security not in self.default_ports:
            raise ChannelError("Security must be starttls, tls or none.")
        port = int(cfg.get("port") or self.default_ports[security])
        host = str(cfg["host"]).strip()

        title, message = describe(event)
        mail = EmailMessage()
        mail["Subject"] = one_line(title, 200)  # the label comes from the medium, so it is untrusted
        mail["From"] = sender
        mail["To"] = ", ".join(recipients)
        mail["Date"] = formatdate(localtime=True)
        mail["Message-ID"] = make_msgid(domain="ingest.local")
        mail.set_content(message + "\n")

        try:
            context = ssl.create_default_context()
            if security == "tls":
                client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, "localhost", timeout=TIMEOUT, context=context)
            else:
                client = smtplib.SMTP(host, port, "localhost", timeout=TIMEOUT)
            with client:
                if security == "starttls":
                    client.starttls(context=context)
                if cfg.get("username"):
                    client.login(str(cfg["username"]), str(cfg.get("password") or ""))
                client.send_message(mail, sender, recipients)
        except smtplib.SMTPAuthenticationError:
            raise ChannelError(f"{host} rejected the login.") from None
        except smtplib.SMTPResponseException as exc:
            detail = exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
            raise ChannelError(f"{host} answered {exc.smtp_code}: {one_line(detail, 200)}") from None
        except smtplib.SMTPRecipientsRefused:
            raise ChannelError(f"{host} refused the recipient address.") from None
        except (OSError, smtplib.SMTPException, ValueError) as exc:
            raise ChannelError(f"Could not send mail through {host}: {_reason(exc)}.") from None


CHANNELS.update(webhook=WebhookChannel, ntfy=NtfyChannel, smtp=SmtpChannel)


def test_channel(config: dict[str, Any]) -> None:
    """Send a test message. Raises ChannelError with a text that holds no secret."""
    cls = CHANNELS.get(str(config.get("type")))
    if cls is None:
        raise ChannelError("Unknown channel type.")
    channel = cls(config)
    if not channel.active:
        raise ChannelError(f"Fill in the {channel.required_key} first.")
    record = ImportRecord(id="test", started_at=datetime.now(timezone.utc), device="test")
    try:
        channel.send(Event("test", record))
    except ChannelError as exc:
        raise ChannelError(channel.scrub(str(exc))) from None
    except Exception as exc:
        raise ChannelError(channel.scrub(f"{type(exc).__name__}: {exc}")) from None


# -------------------------------------------------------------------- notifier

_STOP = object()
_HOOK_STATE_BY_KIND = {"verified": "done", "already_imported": "done"}


class _Lane:
    """A queue with its own thread, so a slow destination delays only itself."""

    def __init__(self, name: str, handle: Callable[[Any], None]) -> None:
        self._queue: queue.Queue[Any] = queue.Queue(QUEUE_LIMIT)
        self._handle = handle
        self.name = name
        self.thread = threading.Thread(target=self._run, name=f"notify-{name}", daemon=True)
        self.thread.start()

    def put(self, item: Any) -> None:
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            log.warning("notification queue for %s is full, dropping a message", self.name)

    def stop(self) -> None:
        self._queue.put(_STOP)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            try:
                self._handle(item)
            except Exception:
                log.exception("notification worker %s failed", self.name)


class Notifier:
    def __init__(self, get_config: Callable[[], Any]) -> None:
        self._get_config = get_config
        self._lock = threading.Lock()
        self._lanes: dict[tuple[Any, ...], _Lane] = {}
        self._closing = threading.Event()
        self._progress_bucket: dict[str, int] = {}
        self._job_states: dict[str, str] = {}
        self._hook_state: str | None = None

    def emit(self, event: Event) -> None:
        """Queue the event. Never blocks and never raises."""
        try:
            self._emit(event)
        except Exception:
            log.exception("could not queue notification")

    def close(self, timeout: float = 5.0) -> None:
        """Stop after the queued messages are sent, waiting at most `timeout` seconds."""
        with self._lock:
            lanes = list(self._lanes.values())
        for lane in lanes:
            lane.stop()
        deadline = threading.Event()
        timer = threading.Timer(timeout, deadline.set)
        timer.start()
        try:
            for lane in lanes:
                while lane.thread.is_alive() and not deadline.is_set():
                    lane.thread.join(0.05)
        finally:
            timer.cancel()
            self._closing.set()

    def _lane(self, key: tuple[Any, ...], handle: Callable[[Any], None]) -> _Lane:
        with self._lock:
            lane = self._lanes.get(key)
            if lane is None:
                lane = self._lanes[key] = _Lane(":".join(map(str, key)), handle)
            return lane

    def _emit(self, event: Event) -> None:
        cfg = self._get_config()
        hook_state = self._track_state(event)
        if hook_state is not None and cfg.hooks.on_state:
            self._lane(("hook",), self._run_hook).put((cfg.hooks.on_state, hook_state))
        if not self._due(event, cfg.notify.progress_step_pct):
            return
        for index, raw in enumerate(cfg.notify.channels):
            cls = CHANNELS.get(str(raw.get("type")))
            if cls is None:
                log.warning("notification channel %d has unknown type %r", index, raw.get("type"))
                continue
            channel = cls(raw)
            if channel.active:
                self._lane(("channel", index, raw["type"]), self._deliver).put((channel, event))

    def _due(self, event: Event, step: int) -> bool:
        """Progress events go out once per step; everything else always."""
        with self._lock:
            rid = event.record.id
            if event.kind != "progress":
                self._progress_bucket.pop(rid, None)
                return True
            if step <= 0 or event.percent is None or event.percent >= 100:
                return False
            bucket = event.percent // step
            if bucket <= self._progress_bucket.get(rid, 0):
                return False
            self._progress_bucket[rid] = bucket
            return True

    def _track_state(self, event: Event) -> str | None:
        """Return the new aggregated hook state, or None if it did not change."""
        with self._lock:
            jobs = self._job_states
            rid = event.record.id
            if event.kind == "started":
                if "copying" not in jobs.values():
                    jobs.clear()  # old results are shown only until the next run begins
                jobs[rid] = "copying"
            elif event.kind == "progress":
                if jobs.get(rid) not in ("done", "error"):
                    jobs[rid] = "copying"
            elif event.kind == "aborted":
                jobs.pop(rid, None)
            elif event.kind != "test":
                if rid not in jobs and "copying" not in jobs.values():
                    # A result that never had a start (mount error, nothing to copy, already imported).
                    jobs.clear()
                jobs[rid] = _HOOK_STATE_BY_KIND.get(event.kind, "error")
            states = set(jobs.values())
            state = next((s for s in ("error", "copying", "done") if s in states), "idle")
            if state == self._hook_state:
                return None
            self._hook_state = state
            return state

    def _deliver(self, item: tuple[Channel, Event]) -> None:
        channel, event = item
        name = channel.config.get("type")
        for attempt in range(ATTEMPTS):
            try:
                channel.send(event)
                return
            except Exception as exc:
                log.warning("%s notification failed (attempt %d of %d): %s", name, attempt + 1, ATTEMPTS, channel.scrub(str(exc)))
            if attempt + 1 < ATTEMPTS and self._closing.wait(BACKOFF[attempt]):
                return
        log.error("giving up on a %s notification for %s", name, event.kind)

    def _run_hook(self, item: tuple[str, str]) -> None:
        command, state = item
        try:
            args = [part.replace("{state}", state) for part in shlex.split(command)]
            result = subprocess.run(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=TIMEOUT, check=False
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("state hook failed for state %s: %s", state, _reason(exc))
            return
        if result.returncode != 0:
            tail = one_line(result.stderr.decode("utf-8", "replace"), 200)
            log.warning("state hook exited with %d for state %s: %s", result.returncode, state, tail)
