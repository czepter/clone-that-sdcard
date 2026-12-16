import base64
import email
import json
import socketserver
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from ingest import notify
from ingest.models import Event, ImportRecord

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


def record(**kw) -> ImportRecord:
    base = dict(id="r1", started_at=T0, device="/dev/sdb", label="EOS_R5", files=3, bytes=2_500_000_000)
    base.update(kw)
    return ImportRecord(**base)


def config(channels=(), step=25, hook=None):
    return SimpleNamespace(
        notify=SimpleNamespace(progress_step_pct=step, channels=tuple(channels)),
        hooks=SimpleNamespace(on_state=hook),
    )


def wait_for(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(notify, "BACKOFF", (0.0, 0.0))


class HttpServer:
    """Answers with the queued (status, headers) pairs, then 200, and records requests."""

    def __init__(self, replies=()):
        self.requests: list[dict] = []
        self.replies = list(replies)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                status, headers = outer.replies.pop(0) if outer.replies else (200, {})
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def http_server():
    servers = []

    def make(replies=()):
        servers.append(HttpServer(replies))
        return servers[-1]

    yield make
    for s in servers:
        s.close()


class SmtpServer:
    def __init__(self, password="pw", mail_reply=None):
        self.messages: list[tuple[str, list[str], bytes]] = []
        self.logins: list[bytes] = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def reply(self, line):
                self.wfile.write(line.encode() + b"\r\n")

            def handle(self):
                self.reply("220 fake")
                sender, rcpts = "", []
                while line := self.rfile.readline():
                    cmd = line.decode().strip()
                    verb = cmd.split(" ")[0].upper()
                    if verb == "EHLO":
                        self.wfile.write(b"250-fake\r\n250 AUTH PLAIN\r\n")
                    elif verb == "AUTH":
                        plain = base64.b64decode(cmd.split(" ")[2])
                        outer.logins.append(plain)
                        ok = plain.split(b"\0")[2].decode() == password
                        self.reply("235 ok" if ok else "535 login failed")
                    elif verb == "MAIL":
                        if mail_reply:
                            self.reply(mail_reply)
                            continue
                        sender = cmd.split(":", 1)[1].strip().strip("<>").split(">")[0]
                        self.reply("250 ok")
                    elif verb == "RCPT":
                        rcpts.append(cmd.split(":", 1)[1].strip().strip("<>"))
                        self.reply("250 ok")
                    elif verb == "DATA":
                        self.reply("354 go")
                        data = b""
                        while (chunk := self.rfile.readline()) != b".\r\n":
                            data += chunk
                        outer.messages.append((sender, rcpts, data))
                        self.reply("250 queued")
                    elif verb == "QUIT":
                        self.reply("221 bye")
                        return
                    else:
                        self.reply("250 ok")

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def smtp_server():
    servers = []

    def make(**kw):
        servers.append(SmtpServer(**kw))
        return servers[-1]

    yield make
    for s in servers:
        s.close()


def smtp_channel(server, **kw):
    return {"type": "smtp", "host": "127.0.0.1", "port": server.port, "security": "none",
            "username": "", "password": "", "from": "ingest@nas.lan", "to": "me@example.com", **kw}


# ------------------------------------------------------------------- messages


def test_failed_lists_at_most_twenty_files_and_counts_the_rest():
    files = tuple(f"DCIM/100/IMG_{i:04}.CR3" for i in range(25))
    title, message = notify.describe(Event("failed", record(error="2 files differ"), failed_files=files))
    assert "failed" in title.lower() and "EOS_R5" in title
    assert "IMG_0019" in message and "IMG_0020" not in message
    assert "and 5 more" in message
    assert "2 files differ" in message


def test_already_imported_names_the_earlier_folder():
    rec = record(target_path="/target/2026-12-01_EOS_R5_001")
    _, message = notify.describe(Event("already_imported", rec))
    assert "/target/2026-12-01_EOS_R5_001" in message


def test_verified_says_the_medium_can_be_removed():
    rec = record(target_path="/target/x")
    _, message = notify.describe(Event("verified", rec))
    assert "remove the medium" in message and "/target/x" in message


def test_verified_with_warnings_says_so_and_lists_them():
    rec = record(target_path="/target/x", warnings=["Folder PRIVATE is missing", "b", "c", "d"])
    title, message = notify.describe(Event("verified", rec))
    assert title == "Import verified with warnings: EOS_R5"
    assert "Warnings (4): Folder PRIVATE is missing b c and 1 more." in message
    assert message.endswith("You can remove the medium now.")
    assert "Warnings" not in notify.describe(Event("verified", record(target_path="/target/x")))[1]


def test_verified_tells_how_many_files_the_filters_left_out():
    _, message = notify.describe(Event("verified", record(target_path="/t", excluded=12)))
    assert "12 files on the medium were left out by the source filters and not copied." in message
    _, message = notify.describe(Event("verified", record(target_path="/t", excluded=1)))
    assert "1 file on the medium was left out" in message
    assert "left out" not in notify.describe(Event("verified", record(target_path="/t")))[1]


def test_verified_without_a_folder_does_not_name_an_empty_path():
    _, message = notify.describe(Event("verified", record(target_path=None, warnings=["w"])))
    assert "were already in the target" in message and "Nothing new was copied" in message
    assert "to  " not in message and " to ." not in message


def test_already_imported_says_how_it_was_recognised_and_lists_notes():
    rec = record(target_path="/target/a", excluded=2, warnings=["Folder PRIVATE is missing"])
    _, message = notify.describe(Event("already_imported", rec))
    assert "names, sizes and times" in message and "content was not compared" in message
    assert "2 files on the medium were left out" in message and "Folder PRIVATE is missing" in message


def test_started_tells_the_user_to_wait():
    _, message = notify.describe(Event("started", record()))
    assert "Do not remove" in message


def test_undecodable_names_and_control_characters_are_made_safe():
    bad = "DCIM/caf\udce9.jpg"  # a latin-1 byte decoded with surrogateescape
    _, message = notify.describe(Event("failed", record(label="a\r\nBcc: x"), failed_files=(bad,)))
    assert "�" in message
    message.encode("utf-8")  # raises on lone surrogates
    title, _ = notify.describe(Event("verified", record(label="a\r\nBcc: x‮"), ))
    assert "\n" not in title and "\r" not in title and "‮" not in title


# -------------------------------------------------------------------- webhook


def test_webhook_body_has_stable_shape_and_bearer_token(http_server):
    srv = http_server()
    rec = record(result="verified", target_path="/target/a", finished_at=T0 + timedelta(seconds=90), warnings=["w"])
    channel = {"type": "webhook", "url": srv.url + "/hook", "token": "s3cret"}
    notify.WebhookChannel(channel).send(Event("verified", rec, percent=100))
    (req,) = srv.requests
    body = json.loads(req["body"])
    assert set(body) == {"event", "title", "message", "percent", "import"}
    assert body["event"] == "verified" and body["percent"] == 100
    assert body["import"]["duration_s"] == 90.0
    assert body["import"]["target_path"] == "/target/a"
    assert body["import"]["started_at"] == "2026-12-16T10:00:00+00:00"
    assert req["headers"]["Authorization"] == "Bearer s3cret"
    assert req["path"] == "/hook"


def test_webhook_does_not_follow_redirect_with_the_token(http_server):
    other = http_server()
    first = http_server([(302, {"Location": other.url + "/steal"})])
    channel = {"type": "webhook", "url": first.url + "/hook?key=abc123", "token": "s3cret"}
    with pytest.raises(notify.ChannelError) as exc:
        notify.WebhookChannel(channel).send(Event("started", record()))
    assert "redirect" in str(exc.value)
    assert other.requests == []
    assert "s3cret" not in str(exc.value) and "abc123" not in str(exc.value)


def test_webhook_rejects_other_schemes_and_http_errors(http_server):
    with pytest.raises(notify.ChannelError, match="http://"):
        notify.WebhookChannel({"type": "webhook", "url": "file:///etc/passwd"}).send(Event("started", record()))
    srv = http_server([(503, {})])
    with pytest.raises(notify.ChannelError, match="HTTP 503"):
        notify.WebhookChannel({"type": "webhook", "url": srv.url}).send(Event("started", record()))


def test_errors_do_not_leak_url_path_or_token():
    channel = {"type": "webhook", "url": "http://127.0.0.1:1/hooks/SECRETPATH", "token": "tok123"}
    with pytest.raises(notify.ChannelError) as exc:
        notify.test_channel(channel)
    assert "SECRETPATH" not in str(exc.value) and "tok123" not in str(exc.value)
    assert "127.0.0.1" in str(exc.value)


# ----------------------------------------------------------------------- ntfy


def test_ntfy_uses_json_so_non_ascii_titles_work(http_server):
    srv = http_server()
    channel = {"type": "ntfy", "url": srv.url, "topic": "cards", "token": "tk"}
    notify.NtfyChannel(channel).send(Event("failed", record(label="Küste ✓", error="boom")))
    (req,) = srv.requests
    body = json.loads(req["body"])
    assert body["topic"] == "cards" and body["priority"] == 4
    assert "Küste ✓" in body["title"]
    assert req["headers"]["Authorization"] == "Bearer tk"


def test_ntfy_without_topic_is_an_error():
    with pytest.raises(notify.ChannelError, match="topic"):
        notify.test_channel({"type": "ntfy", "url": "http://127.0.0.1:1", "topic": ""})


# ----------------------------------------------------------------------- smtp


def test_mail_subject_cannot_be_injected_through_the_label(smtp_server):
    srv = smtp_server()
    evil = record(label="CARD\r\nBcc: evil@example.com\r\n\r\ninjected body")
    notify.SmtpChannel(smtp_channel(srv)).send(Event("started", evil))
    (sender, rcpts, data) = srv.messages[0]
    msg = email.message_from_bytes(data)
    assert rcpts == ["me@example.com"] and sender == "ingest@nas.lan"
    assert msg["Bcc"] is None
    assert "\n" not in msg["Subject"] and "CARD" in msg["Subject"]
    assert msg["To"] == "me@example.com"


def test_mail_subject_with_non_ascii_label_is_encoded(smtp_server):
    srv = smtp_server()
    notify.SmtpChannel(smtp_channel(srv)).send(Event("verified", record(label="Käse", target_path="/t")))
    msg = email.message_from_bytes(srv.messages[0][2])
    assert str(email.header.make_header(email.header.decode_header(msg["Subject"]))) == "Import verified: Käse"


def test_mail_login_and_multiple_recipients(smtp_server):
    srv = smtp_server(password="pw1")
    cfg = smtp_channel(srv, username="u", password="pw1", to="a@example.com, B <b@example.com>")
    notify.SmtpChannel(cfg).send(Event("started", record()))
    assert srv.logins == [b"\0u\0pw1"]
    assert srv.messages[0][1] == ["a@example.com", "b@example.com"]


def test_mail_rejects_line_breaks_in_addresses(smtp_server):
    srv = smtp_server()
    with pytest.raises(notify.ChannelError, match="line break"):
        notify.SmtpChannel(smtp_channel(srv, to="a@example.com\r\nBcc: x@example.com")).send(Event("started", record()))
    assert srv.messages == []


def test_mail_wrong_password_and_server_text_do_not_leak_secrets(smtp_server):
    srv = smtp_server(password="right")
    with pytest.raises(notify.ChannelError) as exc:
        notify.test_channel(smtp_channel(srv, username="u", password="wrong"))
    assert "rejected the login" in str(exc.value) and "wrong" not in str(exc.value)

    echo = smtp_server(mail_reply="554 hunter2 is not allowed")
    with pytest.raises(notify.ChannelError) as exc:
        notify.test_channel(smtp_channel(echo, password="hunter2"))
    assert "554" in str(exc.value) and "hunter2" not in str(exc.value)


def test_mail_connection_refused_is_a_readable_error():
    with pytest.raises(notify.ChannelError, match="Could not send mail"):
        notify.test_channel({"type": "smtp", "host": "127.0.0.1", "port": 1, "security": "none", "to": "a@example.com"})


# ------------------------------------------------------------------- notifier


def test_retries_then_succeeds_and_other_channel_is_not_held_up(http_server, monkeypatch):
    monkeypatch.setattr(notify, "BACKOFF", (0.4, 0.4))
    flaky = http_server([(500, {}), (500, {})])
    good = http_server()
    channels = [{"type": "webhook", "url": flaky.url}, {"type": "webhook", "url": good.url}]
    n = notify.Notifier(lambda: config(channels))
    n.emit(Event("started", record()))
    assert wait_for(lambda: good.requests)
    assert len(flaky.requests) < 3  # still retrying while the good channel is done
    assert wait_for(lambda: len(flaky.requests) == 3)  # third attempt succeeds
    n.close()


def test_gives_up_after_three_attempts(http_server):
    dead = http_server([(500, {})] * 5)
    n = notify.Notifier(lambda: config([{"type": "webhook", "url": dead.url}]))
    n.emit(Event("started", record()))
    n.close()
    assert len(dead.requests) == 3


def test_inactive_channels_are_skipped(http_server):
    n = notify.Notifier(lambda: config([{"type": "webhook", "url": ""}, {"type": "smtp", "host": ""}, {"type": "nope"}]))
    n.emit(Event("started", record()))
    n.close()  # nothing to assert beyond: no crash, no thread work


def test_emit_never_raises_or_blocks():
    def broken():
        raise RuntimeError("config gone")

    n = notify.Notifier(broken)
    n.emit(Event("started", record()))
    n.close()


def test_progress_follows_step(http_server):
    srv = http_server()
    n = notify.Notifier(lambda: config([{"type": "webhook", "url": srv.url}], step=25))
    for pct in (10, 25, 26, 49, 50, 74, 76, 100):
        n.emit(Event("progress", record(), percent=pct))
    n.close()
    assert [json.loads(r["body"])["percent"] for r in srv.requests] == [25, 50, 76]


def test_progress_step_zero_turns_progress_off_but_not_other_events(http_server):
    srv = http_server()
    n = notify.Notifier(lambda: config([{"type": "webhook", "url": srv.url}], step=0))
    n.emit(Event("progress", record(), percent=50))
    n.emit(Event("verified", record(target_path="/t"), percent=100))
    n.close()
    assert [json.loads(r["body"])["event"] for r in srv.requests] == ["verified"]


def test_progress_counter_restarts_for_a_new_run_of_the_same_id(http_server):
    srv = http_server()
    n = notify.Notifier(lambda: config([{"type": "webhook", "url": srv.url}], step=50))
    n.emit(Event("progress", record(), percent=60))
    n.emit(Event("aborted", record()))
    n.emit(Event("progress", record(), percent=60))
    n.close()
    assert [json.loads(r["body"])["event"] for r in srv.requests] == ["progress", "aborted", "progress"]


def make_hook(tmp_path):
    log = tmp_path / "states.log"
    script = tmp_path / "hook.sh"
    script.write_text(f'#!/bin/sh\necho "$1" >> {log}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return f"{script} {{state}}", log


def test_hook_state_is_aggregated_error_beats_copying_beats_done(tmp_path):
    command, log = make_hook(tmp_path)
    n = notify.Notifier(lambda: config(hook=command))
    a, b, c = (record(id=i) for i in "abc")
    n.emit(Event("started", a))  # copying
    n.emit(Event("started", b))  # still copying: no new call
    n.emit(Event("progress", a, percent=30))
    n.emit(Event("failed", a, ))  # error beats copying
    n.emit(Event("verified", b))  # b done, a still error
    n.emit(Event("started", c))  # nothing is copying, so old results are cleared
    n.emit(Event("verified", c))  # done
    n.emit(Event("started", a))  # copying
    n.emit(Event("aborted", a))  # idle
    n.close()
    assert log.read_text().split() == ["copying", "error", "copying", "done", "copying", "idle"]


def test_hook_leaves_error_when_a_later_result_arrives_without_a_start(tmp_path):
    command, log = make_hook(tmp_path)
    n = notify.Notifier(lambda: config(hook=command))
    n.emit(Event("failed", record(id="a", error="No files on the medium match the source settings.")))
    n.emit(Event("already_imported", record(id="b", target_path="/t")))
    n.emit(Event("failed", record(id="c", error="x")))
    n.emit(Event("failed", record(id="d", error="y")))
    n.emit(Event("already_imported", record(id="e", target_path="/t")))
    n.close()
    assert log.read_text().split() == ["error", "done", "error", "done"]


def test_a_result_without_a_start_does_not_hide_a_running_job(tmp_path):
    command, log = make_hook(tmp_path)
    n = notify.Notifier(lambda: config(hook=command))
    n.emit(Event("started", record(id="a")))
    n.emit(Event("failed", record(id="b", error="x")))  # b never started, a still copies
    n.emit(Event("verified", record(id="a", target_path="/t")))
    n.close()
    assert log.read_text().split() == ["copying", "error"]


def test_late_progress_does_not_reopen_a_finished_job(tmp_path):
    command, log = make_hook(tmp_path)
    n = notify.Notifier(lambda: config(hook=command))
    n.emit(Event("started", record()))
    n.emit(Event("verified", record(target_path="/t")))
    n.emit(Event("progress", record(), percent=99))
    n.close()
    assert log.read_text().split() == ["copying", "done"]


def test_hook_runs_without_shell_and_a_hanging_hook_is_cut_off(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "TIMEOUT", 0.3)
    marker = tmp_path / "pwned"
    script = tmp_path / "slow.sh"
    script.write_text("#!/bin/sh\nsleep 5\n")
    script.chmod(0o755)
    # shell metacharacters in the command are plain arguments, not syntax
    n = notify.Notifier(lambda: config(hook=f"{script} ; touch {marker} {{state}}"))
    started = time.monotonic()
    n.emit(Event("started", record()))
    n.close(timeout=5)
    assert time.monotonic() - started < 3
    assert not marker.exists()


def test_hook_with_broken_command_line_is_logged_not_raised(tmp_path, caplog):
    n = notify.Notifier(lambda: config(hook="unbalanced 'quote {state}"))
    n.emit(Event("started", record()))
    n.close()
    assert "state hook failed" in caplog.text


def test_test_channel_sends_a_test_event(http_server):
    srv = http_server()
    notify.test_channel({"type": "webhook", "url": srv.url})
    body = json.loads(srv.requests[0]["body"])
    assert body["event"] == "test" and body["title"] == "Test message"


def test_test_channel_empty_and_unknown():
    with pytest.raises(notify.ChannelError, match="url"):
        notify.test_channel({"type": "webhook", "url": ""})
    with pytest.raises(notify.ChannelError, match="Unknown"):
        notify.test_channel({"type": "pigeon"})
