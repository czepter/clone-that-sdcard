"""The entry point, run as a real process: start-up, the health check and the stop."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# A rule that matches no disk: the test must never mount anything of the machine it runs on.
BASE_CONFIG = """\
schema: 1
source:
  allow:
    - path: /dev/no-such-device-for-tests
target:
  root: {target}
  reserve_gb: 0
ui:
  enabled: {enabled}
  port: {port}
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Service:
    def __init__(self, tmp_path: Path, *, enabled: bool = True, config: str | None = None) -> None:
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.target = tmp_path / "target"
        self.target.mkdir()
        self.port = free_port()
        text = config if config is not None else BASE_CONFIG.format(
            target=self.target, enabled=str(enabled).lower(), port=self.port
        )
        (self.data / "config.yaml").write_text(text)
        self.run_dir = tmp_path / "run"
        self.env = {
            **os.environ, "INGEST_DATA": str(self.data), "INGEST_RUN": str(self.run_dir), "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.proc: subprocess.Popen[str] | None = None

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "ingest"], cwd=ROOT, env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def get(self, path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=3) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def wait_ready(self) -> None:
        assert self.proc is not None
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise AssertionError(f"service exited early:\n{self.proc.stdout.read()}")
            try:
                if self.get("/healthz")[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        raise AssertionError("service did not come up")

    def stop(self) -> tuple[int, list[dict]]:
        assert self.proc is not None
        self.proc.send_signal(signal.SIGTERM)
        out, _ = self.proc.communicate(timeout=10)
        return self.proc.returncode, [json.loads(line) for line in out.splitlines() if line.startswith("{")]

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.communicate()

    def healthcheck(self) -> int:
        return subprocess.run(
            [sys.executable, "-m", "ingest", "healthcheck"], cwd=ROOT, env=self.env, timeout=15
        ).returncode


@pytest.fixture
def service(tmp_path: Path):
    svc = Service(tmp_path)
    yield svc
    svc.kill()


def test_starts_serves_the_api_and_stops_on_sigterm(service: Service) -> None:
    service.start()
    service.wait_ready()
    status, body = service.get("/api/session")
    assert status == 200 and json.loads(body)["setup_required"] is True
    assert service.get("/")[0] == 200
    started = time.monotonic()
    code, log = service.stop()
    assert code == 0
    assert time.monotonic() - started < 10
    assert log[-1]["msg"] == "stopped"
    assert all({"ts", "level", "logger", "msg"} <= entry.keys() for entry in log)


def test_health_check_follows_the_configured_port(service: Service) -> None:
    assert service.healthcheck() == 1  # nothing listens yet
    service.start()
    service.wait_ready()
    assert service.healthcheck() == 0


def test_health_check_follows_the_port_in_use_not_the_one_saved_since(service: Service) -> None:
    service.start()
    service.wait_ready()
    old_port = service.port
    # Saving a new port in the UI changes the file, but the server keeps listening where it is.
    config = service.data / "config.yaml"
    config.write_text(config.read_text().replace(f"port: {old_port}", f"port: {free_port()}"))
    time.sleep(2.5)
    assert service.get("/healthz")[0] == 200
    assert service.healthcheck() == 0
    service.stop()
    assert not (service.run_dir / "port").exists()  # a stopped service does not look alive on a stale port
    assert service.healthcheck() == 1


def test_request_body_over_the_limit_is_refused_before_it_is_stored(service: Service) -> None:
    service.start()
    service.wait_ready()
    with socket.create_connection(("127.0.0.1", service.port), timeout=5) as conn:
        conn.sendall(
            b"POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            b"Content-Length: 600000000\r\n\r\n" + b"x" * 1000
        )
        reply = conn.recv(4096)
    assert reply.startswith(b"HTTP/1.1 413")


def test_log_level_applies_while_running_and_a_broken_config_is_logged_once(service: Service) -> None:
    service.start()
    service.wait_ready()
    config = service.data / "config.yaml"
    good = config.read_text()
    config.write_text(good + "log_level: debug\n")
    time.sleep(3)
    config.write_text("this: [is not\n")
    time.sleep(6.5)  # three or more scans of the config
    config.write_text(good + "log_level: debug\n")
    time.sleep(3)
    code, log = service.stop()
    assert code == 0
    messages = [e["msg"] for e in log]
    assert "log level is now debug" in messages
    assert len([m for m in messages if m.startswith("config.yaml is invalid")]) == 1
    assert "config.yaml is valid again" in messages


def test_a_broken_config_stops_the_start_and_does_not_leak_its_content(tmp_path: Path) -> None:
    svc = Service(tmp_path, config="schema: 1\nui:\n  port: secret-token-12345\n")
    svc.start()
    out, _ = svc.proc.communicate(timeout=15)
    assert svc.proc.returncode == 2
    assert "config.yaml is invalid" in out
    assert "secret-token-12345" not in out
    # The file is not replaced by defaults, which would drop the password hash.
    assert "secret-token-12345" in (svc.data / "config.yaml").read_text()


def test_with_the_ui_off_only_healthz_answers(tmp_path: Path) -> None:
    svc = Service(tmp_path, enabled=False)
    try:
        svc.start()
        svc.wait_ready()
        assert svc.get("/healthz")[0] == 200
        assert svc.get("/")[0] == 404
        assert svc.get("/api/session")[0] == 404
        assert svc.healthcheck() == 0
    finally:
        svc.kill()


def test_a_missing_target_does_not_stop_the_service(tmp_path: Path) -> None:
    svc = Service(tmp_path)
    (svc.data / "config.yaml").write_text(
        BASE_CONFIG.format(target=tmp_path / "not-there", enabled="true", port=svc.port)
    )
    try:
        svc.start()
        svc.wait_ready()
        code, log = svc.stop()
        assert code == 0
        assert any("does not exist" in e["msg"] for e in log)
    finally:
        svc.kill()


def test_umask_comes_from_the_environment(tmp_path: Path) -> None:
    svc = Service(tmp_path)
    svc.env["INGEST_UMASK"] = "027"
    try:
        svc.start()
        svc.wait_ready()
        svc.stop()
        mode = (svc.data / "history.db").stat().st_mode & 0o777
        assert mode & 0o007 == 0  # nothing for others under umask 027
    finally:
        svc.kill()
