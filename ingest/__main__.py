"""Entry point: `python -m ingest` runs the service, `python -m ingest healthcheck` probes it."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import yaml
from waitress.server import create_server

from . import __version__
from .config import Config, ConfigError, ConfigStore
from .devices import HostPaths, Mounter, Watcher
from .importer import Importer, recover
from .jobs import JobManager
from .notify import Notifier
from .store import Store
from .web import create_app

log = logging.getLogger("ingest")

# Docker waits 10 s by default before it kills the container. Jobs get 6 s to stop and
# record themselves as interrupted, the notifier 2 s to send the last messages.
JOB_STOP_SECONDS = 6.0
NOTIFIER_STOP_SECONDS = 2.0
# Largest request body waitress accepts. Flask's own limit comes too late: waitress has stored the body by then.
MAX_BODY_BYTES = 1024 * 1024
PORT_FILE = "port"
# Threads that answer requests. A request can wait on the disk or the network (manifest download, test message,
# folder test), and the status page must still get an answer. Waiting threads cost no CPU, so there are plenty.
WEB_THREADS = 16


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created)) + f".{int(record.msecs):03d}",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def setup_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # Camera files that are not images are common on a card; exifread warns about each one.
    logging.getLogger("exifread").setLevel(logging.ERROR)


def health_only_app(environ: dict[str, Any], start_response: Any) -> list[bytes]:
    """Served when ui.enabled is false."""
    if environ.get("PATH_INFO") == "/healthz":
        body = b'{"ok": true}'
        start_response("200 OK", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    else:
        body = b'{"error": "The web interface is switched off."}'
        start_response("404 Not Found", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    return [body]


def healthcheck(data_dir: Path, run_dir: Path) -> int:
    """Exit code 0 if the service answers on the port it listens on."""
    port = 8080
    try:
        port = int((run_dir / PORT_FILE).read_text())
    except (OSError, ValueError):
        # Not started yet. The configured port is where it will listen.
        try:
            raw = yaml.safe_load((data_dir / "config.yaml").read_text())
            port = int(raw["ui"]["port"])
        except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError):
            pass  # no config yet: the service uses the default port
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=4) as response:
            return 0 if response.status == 200 else 1
    except OSError:
        return 1


def run(data_dir: Path, run_dir: Path) -> int:
    setup_logging("info")
    config_store = ConfigStore(data_dir / "config.yaml")
    try:
        cfg: Config = config_store.load()
    except ConfigError as exc:
        # Starting with defaults would drop the password hash and show the setup screen to the LAN.
        log.error("config.yaml is invalid, fix it and restart: %s", exc)
        return 2
    setup_logging(cfg.log_level)
    log.info("starting ingest %s, data in %s, target %s", __version__, data_dir, cfg.target.root)
    if not os.path.isdir(cfg.target.root):
        log.warning("target root %s does not exist yet; imports fail until it does", cfg.target.root)

    store = Store(data_dir / "history.db")
    for record in recover(store, cfg.target.root):
        log.warning("import %s was left over from a crash: %s", record.id, record.result)

    paths = HostPaths()
    mounter = Mounter(paths, state_file=str(data_dir / "read-only-flags.json"))
    mounter.restore_read_only()  # a medium that is still in may carry the flag of a process that was killed
    notifier = Notifier(lambda: config_store.current)
    importer = Importer(store, mounter, paths, notifier.emit)
    jobs = JobManager(config_store, store, importer, notifier.emit, in_use=mounter.in_use)
    applied = {"level": cfg.log_level, "error": None}

    def current_config() -> Config:
        config_store.poll()
        # Called every few seconds: say something when it changes, not every time.
        if config_store.error != applied["error"]:
            applied["error"] = config_store.error
            if config_store.error:
                log.warning("config.yaml is invalid, keeping the last good settings: %s", config_store.error)
            else:
                log.info("config.yaml is valid again")
        now = config_store.current
        if now.log_level != applied["level"]:
            applied["level"] = now.log_level
            logging.getLogger().setLevel(now.log_level.upper())
            log.info("log level is now %s", now.log_level)
        return now

    watcher = Watcher(paths, current_config, jobs.on_insert, jobs.on_remove)

    if cfg.ui.enabled:
        app: Any = create_app(config_store, store, jobs, watcher, notifier, data_dir)
    else:
        app = health_only_app
    server = create_server(
        app, host="0.0.0.0", port=cfg.ui.port, threads=WEB_THREADS, ident="ingest", max_request_body_size=MAX_BODY_BYTES
    )
    server_thread = threading.Thread(target=server.run, name="http", daemon=True)

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    server_thread.start()
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / PORT_FILE).write_text(str(cfg.ui.port))
    except OSError as exc:
        log.warning("cannot record the port for the health check: %s", exc)
    watcher.start()
    log.info("listening on port %d, web interface %s", cfg.ui.port, "on" if cfg.ui.enabled else "off")

    stop.wait()
    log.info("stopping")
    (run_dir / PORT_FILE).unlink(missing_ok=True)
    watcher.stop()
    jobs.shutdown(JOB_STOP_SECONDS)
    server.close()
    notifier.close(NOTIFIER_STOP_SECONDS)
    store.close()
    log.info("stopped")
    return 0


def main() -> int:
    umask = int(os.environ.get("INGEST_UMASK", "002"), 8)
    os.umask(umask)
    data_dir = Path(os.environ.get("INGEST_DATA", "/data"))
    run_dir = Path(os.environ.get("INGEST_RUN", "/run/ingest"))
    if sys.argv[1:] == ["healthcheck"]:
        return healthcheck(data_dir, run_dir)
    return run(data_dir, run_dir)


if __name__ == "__main__":
    sys.exit(main())
