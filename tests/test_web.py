import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ingest import config, notify, web
from ingest.config import ConfigStore
from ingest.models import Disk, ImportRecord, ManifestEntry, Partition
from ingest.store import Store

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
PW = "correct horse"


class FakeJobs:
    def __init__(self):
        self.running: set[str] = set()
        self.snapshot = {"state": "idle", "jobs": []}
        self.fail = False
        self.media: dict[tuple, tuple[str | None, str | None]] = {}  # disk identity -> (import id, error)
        self.in_use: set[tuple] = set()
        self.unsaved: dict[tuple, ImportRecord] = {}

    def host_use(self, disk):
        return disk.identity in self.in_use

    def unsaved_record(self, disk):
        return self.unsaved.get(disk.identity)

    def medium_info(self, disk):
        return self.media.get(disk.identity, (None, None))

    def status(self):
        if self.fail:
            raise RuntimeError("db password is hunter2")
        return self.snapshot

    def cancel(self, import_id):
        return import_id in self.running


class FakeWatcher:
    def __init__(self, disks=()):
        self.disks = list(disks)
        self.age = 0.4

    def scan_age(self):
        return self.age

    def snapshot(self):
        return list(self.disks)


class Env:
    pass


@pytest.fixture
def env(tmp_path):
    e = Env()
    e.target = tmp_path / "target"
    e.target.mkdir()
    e.data = tmp_path / "data"
    e.data.mkdir()
    e.config = ConfigStore(e.data / "config.yaml")
    e.config.load()
    e.config.update(lambda raw: raw["target"].update(root=str(e.target)))
    e.store = Store(e.data / "history.db")
    e.jobs = FakeJobs()
    e.watcher = FakeWatcher()
    e.make_app = lambda: web.create_app(e.config, e.store, e.jobs, e.watcher, None, e.data)
    e.app = e.make_app()
    e.client = e.app.test_client()
    yield e
    e.store.close()


@pytest.fixture
def client(env):
    """A client that has set the password and is logged in."""
    assert env.client.post("/api/setup", json={"password": PW}).status_code == 200
    return env.client


def put_config(client, config, revision=None):
    """Save settings like the page does: with the revision it was shown. Without one, the current revision is used."""
    revision = client.get("/api/settings").json["revision"] if revision is None else revision
    return client.put("/api/settings", json={"config": config, "revision": revision})


def add_import(env, id="i1", minutes=0, result="verified", **kw):
    kw.setdefault("label", "EOS_R5")
    rec = ImportRecord(
        id=id, started_at=T0 + timedelta(minutes=minutes), device="/dev/sdb", state="finished", result=result,
        finished_at=T0 + timedelta(minutes=minutes, seconds=42), **kw,
    )
    env.store.create(rec)
    return rec


def disk(name="sdb", serial="SN1", bus="usb", partitions=()):
    return Disk(name=name, path=f"/dev/{name}", size=64_000_000_000, bus=bus, removable=True, diskseq=7, serial=serial, partitions=tuple(partitions))


# ---------------------------------------------------------------- basics


def test_healthz_needs_no_login_and_responses_carry_security_headers(env):
    r = env.client.get("/healthz")
    assert r.status_code == 200
    assert r.headers["Content-Security-Policy"].startswith("default-src 'self'")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"


def test_ui_is_served_and_cannot_escape_its_folder(env):
    r = env.client.get("/")
    assert r.status_code == 200 and b"<html" in r.data.lower()
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]
    assert env.client.get("/assets/index-abc123.js").status_code == 200
    assert env.client.get("/%2e%2e/models.py").status_code == 404
    assert env.client.get("/..%2fmodels.py").status_code == 404


def test_hashed_assets_are_cached_for_good_and_the_page_is_not(env, tmp_path, monkeypatch):
    page = env.client.get("/")
    assert page.headers["Cache-Control"] == "no-cache"
    assert env.client.get("/icon.svg").headers["Cache-Control"] == "no-cache"
    asset = env.client.get("/assets/index-abc123.js")
    assert asset.headers["Cache-Control"] == "public, max-age=31536000, immutable"
    # A repeat request with the ETag is answered without a body.
    again = env.client.get("/assets/index-abc123.js", headers={"If-None-Match": asset.headers["ETag"]})
    assert again.status_code == 304
    # The API stays uncacheable.
    assert env.client.get("/api/session").headers["Cache-Control"] == "no-store"


def test_a_missing_build_says_so_instead_of_a_blank_404(env, tmp_path, monkeypatch):
    monkeypatch.setenv("INGEST_STATIC", str(tmp_path / "nothing"))
    r = env.make_app().test_client().get("/")
    assert r.status_code == 404 and b"not built" in r.data
    assert env.make_app().test_client().get("/healthz").status_code == 200


def test_api_errors_are_json(client, env):
    r = client.get("/api/nope")
    assert r.status_code == 404 and r.is_json and "error" in r.json
    r = client.post("/api/nope", json={})
    assert r.status_code == 404 and r.is_json
    r = client.post("/api/status", json={})
    assert r.status_code == 405 and r.is_json and "GET" in r.headers["Allow"]
    r = client.get("/api/imports/does-not-exist")
    assert r.status_code == 404 and r.is_json


def test_unauthenticated_unknown_api_path_is_404_not_401(env):
    assert env.client.get("/api/nope").status_code == 404


def test_crash_returns_json_500_without_details(client, env, caplog):
    env.jobs.fail = True
    r = client.get("/api/status")
    assert r.status_code == 500 and r.is_json
    assert "hunter2" not in r.get_data(as_text=True)
    assert "hunter2" in caplog.text  # the detail goes to the log only


def test_oversized_body_is_413_json(client):
    r = client.put("/api/settings", data=b"{" + b" " * (2 * 1024 * 1024), content_type="application/json")
    assert r.status_code == 413 and r.is_json


def test_non_object_body_is_400(client):
    assert client.post("/api/settings/preview", json=[1, 2]).status_code == 400
    assert client.post("/api/settings/preview", data=b"{not json", content_type="application/json").status_code == 400


# ------------------------------------------------------------ setup and login


def test_setup_flow_logs_in_and_stores_only_a_hash(env):
    c = env.client
    assert c.get("/api/session").json == {"setup_required": True, "authenticated": False, "version": c.get("/api/session").json["version"]}
    assert c.get("/api/status").status_code == 401
    assert c.post("/api/setup", json={"password": "short"}).status_code == 422
    assert c.post("/api/setup", json={"password": 5}).status_code == 400
    assert c.post("/api/setup", json={"password": PW}).status_code == 200
    info = c.get("/api/session").json
    assert info["authenticated"] and not info["setup_required"]
    stored = env.config.current.ui.password_hash
    assert stored.startswith("scrypt$") and PW not in stored
    assert "password_hash" not in json.dumps(c.get("/api/settings").json)
    assert c.post("/api/setup", json={"password": "another password"}).status_code == 409
    assert web.check_password(PW, env.config.current.ui.password_hash)


def test_concurrent_setup_has_exactly_one_winner(env):
    results = []
    barrier = threading.Barrier(6)

    def attempt(n):
        c = env.app.test_client()
        barrier.wait()
        results.append((n, c.post("/api/setup", json={"password": f"password-{n}"}).status_code))

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(code for _, code in results) == [200, 409, 409, 409, 409, 409]
    winner = next(n for n, code in results if code == 200)
    assert web.check_password(f"password-{winner}", env.config.current.ui.password_hash)


def test_login_logout_and_cookie_flags(env):
    env.client.post("/api/setup", json={"password": PW})
    c = env.app.test_client()
    assert c.post("/api/login", json={"password": "wrong"}).status_code == 401
    r = c.post("/api/login", json={"password": PW})
    assert r.status_code == 200 and r.json["authenticated"]
    cookie = r.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert c.get("/api/status").status_code == 200
    assert c.post("/api/logout", json={}).status_code == 200
    assert c.get("/api/status").status_code == 401


def test_login_before_setup_is_refused(env):
    assert env.client.post("/api/login", json={"password": "anything"}).status_code == 409


def test_forged_or_garbage_cookie_is_not_a_session(client, env):
    c = env.app.test_client()
    c.set_cookie("ingest_session", "garbage", domain="localhost")
    assert c.get("/api/status").status_code == 401


def test_session_survives_restart_because_the_key_is_stored(client, env):
    key = env.data / "session.key"
    assert key.stat().st_mode & 0o777 == 0o600
    again = env.make_app().test_client()
    again.set_cookie("ingest_session", client.get_cookie("ingest_session").value, domain="localhost")
    assert again.get("/api/status").status_code == 200


def test_rate_limit_grows_then_expires_and_is_per_client(client, env):
    now = [1000.0]
    limiter = env.app.extensions["login_limiter"]
    limiter.clock = lambda: now[0]
    here = {"REMOTE_ADDR": "10.0.0.5"}
    c = env.app.test_client()

    def login(pw, addr=here):
        return c.post("/api/login", json={"password": pw}, environ_base=addr)

    for _ in range(5):
        assert login("wrong").status_code == 401
    blocked = login(PW)  # even the right password waits while locked
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) == 30
    assert blocked.json["error"].count("30")
    assert login(PW, {"REMOTE_ADDR": "10.0.0.6"}).status_code == 200  # another client is unaffected

    now[0] += 31
    assert login("wrong").status_code == 401  # one more failure doubles the wait
    assert int(login(PW).headers["Retry-After"]) == 60
    now[0] += 61
    assert login(PW).status_code == 200  # a good login clears the record
    assert login("wrong").status_code == 401 and login("wrong").status_code == 401


def test_rate_limit_delay_is_capped_and_forgotten(env):
    limiter = web.LoginLimiter(clock=lambda: now[0])
    now = [0.0]
    for _ in range(40):
        limiter.failed("a")
        now[0] += limiter.wait_time("a") + 1
    limiter.failed("a")
    assert limiter.wait_time("a") == web.LoginLimiter.MAX_DELAY
    now[0] += web.LoginLimiter.FORGET_AFTER + 1
    limiter.failed("a")
    assert limiter.wait_time("a") == 0  # an hour of quiet starts over


def test_password_change_ends_other_sessions_but_not_this_one(client, env):
    other = env.app.test_client()
    assert other.post("/api/login", json={"password": PW}).status_code == 200
    assert other.get("/api/status").status_code == 200

    assert client.post("/api/password", json={"current": "nope", "new": "brand new pass"}).status_code == 401
    assert client.post("/api/password", json={"current": PW, "new": "short"}).status_code == 422
    assert client.post("/api/password", json={"current": PW, "new": "brand new pass"}).status_code == 200

    assert client.get("/api/status").status_code == 200
    assert other.get("/api/status").status_code == 401
    fresh = env.app.test_client()
    assert fresh.post("/api/login", json={"password": PW}).status_code == 401
    assert fresh.post("/api/login", json={"password": "brand new pass"}).status_code == 200


def test_wrong_current_password_counts_towards_the_limit(client, env):
    for _ in range(5):
        assert client.post("/api/password", json={"current": "x" * 9, "new": "brand new pass"}).status_code == 401
    assert client.post("/api/password", json={"current": PW, "new": "brand new pass"}).status_code == 429


def test_check_password_survives_garbage():
    for stored in (None, "", "plain", "scrypt$1$2", "scrypt$x$y$z$!!$!!", "md5$1$1$1$AA==$AA=="):
        assert web.check_password("whatever", stored) is False
    assert web.check_password("pässword", web.hash_password("pässword"))


# ----------------------------------------------------------------------- CSRF


def test_post_needs_json_content_type(client):
    r = client.post("/api/settings/preview", data="template=x", content_type="application/x-www-form-urlencoded")
    assert r.status_code == 415 and r.is_json
    r = client.post("/api/imports/x/cancel", data="", content_type="text/plain")
    assert r.status_code == 415


def test_foreign_origin_is_refused_even_for_login(env, client):
    c = env.app.test_client()
    r = c.post("/api/login", json={"password": PW}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert c.get("/api/status").status_code == 401
    assert client.post("/api/settings/preview", json={"template": "x", "date_format": "%Y"}, headers={"Origin": "null"}).status_code == 403
    ok = client.post("/api/settings/preview", json={"template": "{date}", "date_format": "%Y"}, headers={"Origin": "http://localhost"})
    assert ok.status_code == 200


# ---------------------------------------------------------- status and history


def test_status_shape(client, env):
    add_import(env, "old", 0, "failed")
    add_import(env, "new", 5, "verified", files=3, bytes=10, target_path="/target/x")
    env.config.error = "The config file is invalid."
    env.jobs.snapshot = {"state": "copying", "jobs": [{"id": "j", "state": "copying", "files_total": 3}]}
    data = client.get("/api/status").json
    assert set(data) == {"state", "jobs", "last", "media", "config_error", "scan_age_s", "now"}
    assert data["state"] == "copying" and data["jobs"][0]["id"] == "j"
    assert data["last"]["id"] == "new" and data["last"]["duration_s"] == 42.0
    assert data["last"]["target_path"] == "/target/x"
    assert data["config_error"].startswith("The config file")


def media_of(client):
    return {m["device"]: m for m in client.get("/api/status").json["media"]}


def test_status_tells_which_card_has_which_result(client, env):
    # Card A failed, card B verified afterwards and is the newest import: the page must not call A safe.
    a, b = disk("sdb", "SN1"), disk("sdc", "SN2")
    env.watcher.disks = [a, b]
    add_import(env, "a-failed", 0, "failed", error="No files on the medium match the source settings.")
    add_import(env, "b-ok", 1, "verified", files=3, bytes=10, target_path="/target/x")
    env.jobs.media = {a.identity: ("a-failed", None), b.identity: ("b-ok", None)}
    env.jobs.snapshot = {"jobs": []}  # idle, as JobManager reports it
    data = client.get("/api/status").json
    assert data["last"]["id"] == "b-ok"
    media = media_of(client)
    assert media["/dev/sdb"]["import"]["result"] == "failed" and media["/dev/sdb"]["allowed"] is True
    assert media["/dev/sdc"]["import"]["result"] == "verified"
    assert data["state"] == "error"


def test_status_state_is_idle_when_every_card_in_is_fine(client, env):
    b = disk("sdc", "SN2")
    env.watcher.disks = [b]
    add_import(env, "b-ok", 1, "verified")
    env.jobs.media = {b.identity: ("b-ok", None)}
    env.jobs.snapshot = {"jobs": []}
    assert client.get("/api/status").json["state"] == "idle"


def test_status_lists_cards_that_are_not_imported_and_hides_the_hosts_own_disks(client, env):
    allowed, stranger = disk("sdb", "SN1"), disk("sdc", "OTHER", bus="ata")
    internal = Disk("sda", "/dev/sda", 10**12, "ata", False, 1, "INT", ())
    env.watcher.disks = [allowed, stranger, internal]
    env.config.update(lambda raw: raw["source"].update(allow=[{"serial": "SN1"}]))
    media = media_of(client)
    assert set(media) == {"/dev/sdb", "/dev/sdc"}
    assert media["/dev/sdc"]["allowed"] is False and media["/dev/sdc"]["import"] is None
    assert media["/dev/sdb"]["allowed"] is True and media["/dev/sdb"]["import"] is None and media["/dev/sdb"]["error"] is None


def test_status_shows_why_an_import_could_not_be_started(client, env):
    a = disk("sdb", "SN1")
    env.watcher.disks = [a]
    env.jobs.media = {a.identity: (None, "The import could not be started because the history cannot be written.")}
    env.jobs.snapshot = {"jobs": []}
    data = client.get("/api/status").json
    assert data["media"][0]["error"].startswith("The import could not be started")
    assert data["state"] == "error"


def test_status_takes_the_label_from_a_partition(client, env):
    env.watcher.disks = [disk("sdb", "SN1", partitions=[Partition("sdb1", "/dev/sdb1", 1, 10, "exfat", "EOS_R5")])]
    assert media_of(client)["/dev/sdb"]["label"] == "EOS_R5" and media_of(client)["/dev/sdb"]["serial"] == "SN1"


def test_status_last_skips_running_records(client, env):
    add_import(env, "done", 0)
    env.store.create(ImportRecord(id="running", started_at=T0 + timedelta(minutes=9), device="/dev/sdc", state="copying"))
    assert client.get("/api/status").json["last"]["id"] == "done"


def test_cancel(client, env):
    add_import(env, "done")
    env.store.create(ImportRecord(id="run", started_at=T0, device="/dev/sdc", state="copying"))
    env.jobs.running.add("run")
    assert client.post("/api/imports/nope/cancel", json={}).status_code == 404
    assert client.post("/api/imports/done/cancel", json={}).status_code == 409
    r = client.post("/api/imports/run/cancel", json={})
    assert r.status_code == 202


def test_imports_list_filter_and_paging(client, env):
    add_import(env, "a", 0, "verified")
    add_import(env, "b", 1, "failed")
    add_import(env, "c", 2, "verified")
    data = client.get("/api/imports?result=verified&limit=1&offset=1").json
    assert data["total"] == 2 and [i["id"] for i in data["items"]] == ["a"]
    assert [i["id"] for i in client.get("/api/imports").json["items"]] == ["c", "b", "a"]
    for bad in ("result=bogus", "limit=abc", "limit=0", "limit=100000", "offset=-1"):
        assert client.get(f"/api/imports?{bad}").status_code == 400, bad


def test_import_detail_with_file_errors_and_undecodable_names(client, env):
    bad = "DCIM/caf\udce9.jpg"  # a latin-1 file name as surrogateescape
    add_import(env, "x", result="failed", error="1 file differs", label="CARD\udce9", warnings=["w\udce9"])
    env.store.add_files("x", [
        ManifestEntry(path=bad, size=1, mtime_ns=1, algorithm="xxh64", checksum="aa", status="failed", error="checksum differs"),
        ManifestEntry(path="ok.jpg", size=1, mtime_ns=1, algorithm="xxh64", checksum="bb"),
    ])
    r = client.get("/api/imports/x")
    assert r.status_code == 200
    raw = r.get_data(as_text=True)
    parsed = json.loads(raw)
    assert parsed["file_errors"] == [{"path": "DCIM/caf�.jpg", "error": "checksum differs"}]
    assert parsed["label"] == "CARD�" and parsed["warnings"] == ["w�"]
    assert "\\udce9" not in raw  # no lone surrogate escapes in the output


def test_manifest_streams_in_chunks_and_is_valid_json(client, env):
    add_import(env, "big", files=3000)
    entries = [ManifestEntry(path=f"DCIM/IMG_{i:05}.CR3", size=i, mtime_ns=10**18 + i, algorithm="xxh64", checksum=f"{i:016x}") for i in range(3000)]
    entries.append(ManifestEntry(path="DCIM/caf\udce9.jpg", size=1, mtime_ns=1, algorithm="xxh64", checksum="ff", status="deduplicated", existing_path="old/x.jpg"))
    env.store.add_files("big", entries)
    pulled = [0]
    original = env.store.files

    def counting(import_id):
        for entry in original(import_id):
            pulled[0] += 1
            yield entry

    env.store.files = counting
    r = client.get("/api/imports/big/manifest", buffered=False)
    assert r.headers["Content-Disposition"] == 'attachment; filename="manifest-big.json"'
    assert r.mimetype == "application/json"
    chunks = iter(r.response)
    first = [next(chunks), next(chunks)]  # header, then the first batch of entries
    assert pulled[0] <= 500  # the rest is still in the database, not in memory
    data = json.loads(b"".join(first + list(chunks)))
    assert pulled[0] == 3001
    assert len(data["files"]) == 3001 and data["files"][2999]["mtime_ns"] == 10**18 + 2999
    assert data["files"][3000]["path"] == "DCIM/caf\ufffd.jpg"


def test_manifest_content(client, env):
    add_import(env, "m", files=2, target_path="/target/m")
    env.store.add_files("m", [
        ManifestEntry(path="a/b.jpg", size=5, mtime_ns=123, algorithm="xxh64", checksum="abc"),
        ManifestEntry(path="DCIM/caf\udce9.jpg", size=1, mtime_ns=1, algorithm="xxh64", checksum="ff", status="deduplicated", existing_path="old/x.jpg"),
    ])
    r = client.get("/api/imports/m/manifest")
    data = json.loads(r.data)
    assert data["import"]["id"] == "m" and data["import"]["target_path"] == "/target/m"
    assert [f["path"] for f in data["files"]] == ["a/b.jpg", "DCIM/caf�.jpg"]
    assert data["files"][0] == {"path": "a/b.jpg", "size": 5, "mtime_ns": 123, "algorithm": "xxh64", "checksum": "abc", "status": "verified", "existing_path": None, "error": None}
    assert data["files"][1]["existing_path"] == "old/x.jpg"
    assert client.get("/api/imports/none/manifest").status_code == 404


def test_manifest_with_no_files_is_valid_json(client, env):
    add_import(env, "e")
    assert json.loads(client.get("/api/imports/e/manifest").data)["files"] == []


def test_manifest_stream_that_fails_is_not_valid_json():
    rec = ImportRecord(id="z", started_at=T0, device="/dev/sdb")

    def entries():
        yield ManifestEntry(path="a", size=1, mtime_ns=1, algorithm="xxh64", checksum="a")
        raise OSError("disk error")

    out = []
    with pytest.raises(OSError):
        for chunk in web.manifest_stream(rec, entries):
            out.append(chunk)
    with pytest.raises(ValueError):
        json.loads(b"".join(out))


# -------------------------------------------------------------------- settings


def set_webhook(env, **kw):
    def edit(raw):
        raw["notify"]["channels"][0].update({"url": "https://hooks.example.com/abc/SECRET", "token": "tok-secret", **kw})

    env.config.update(edit)


def test_settings_are_masked_and_a_round_trip_keeps_secrets(client, env):
    set_webhook(env)
    shown = client.get("/api/settings").json
    text = json.dumps(shown)
    assert "tok-secret" not in text and "SECRET" not in text and "password_hash" not in text
    r = put_config(client, shown["config"])
    assert r.status_code == 200
    channel = env.config.raw()["notify"]["channels"][0]
    assert channel["token"] == "tok-secret" and channel["url"].endswith("/SECRET")
    assert env.config.current.ui.password_hash  # still set


def test_put_cannot_change_the_password_hash(client, env):
    shown = client.get("/api/settings").json["config"]
    shown["ui"]["password_hash"] = web.hash_password("attacker")
    assert put_config(client, shown).status_code == 200
    assert web.check_password(PW, env.config.current.ui.password_hash)


def test_put_errors_are_422_with_dotted_paths_and_nothing_is_saved(client, env):
    shown = client.get("/api/settings").json["config"]
    shown["target"]["template"] = "{nonsense}"
    shown["notify"]["channels"][0]["url"] = "ftp://x"
    r = put_config(client, shown)
    assert r.status_code == 422
    assert "target.template" in r.json["errors"] and "notify.channels.0.url" in r.json["errors"]
    assert env.config.current.target.template == "{date}_{label}_{seq}"


def test_put_checks_the_target_folder(client, env, tmp_path):
    shown = client.get("/api/settings").json["config"]
    shown["target"]["root"] = str(tmp_path / "missing")
    r = put_config(client, shown)
    assert r.status_code == 422 and "target.root" in r.json["errors"]
    assert client.put("/api/settings", json={}).status_code == 400


def test_restart_is_required_only_for_port_and_enabled_and_says_which(client, env):
    shown = client.get("/api/settings").json
    assert shown["restart_required"] is False and shown["restart_for"] == []
    shown["config"]["queue"]["parallel"] = 2
    shown["config"]["log_level"] = "debug"  # applied while running
    saved = put_config(client, shown["config"]).json
    assert saved["restart_required"] is False and saved["restart_for"] == []
    shown["config"]["ui"]["port"] = 9090
    saved = put_config(client, shown["config"]).json
    assert saved["restart_required"] is True and saved["restart_for"] == ["ui.port"]
    shown["config"]["ui"]["enabled"] = False
    assert put_config(client, shown["config"]).json["restart_for"] == ["ui.port", "ui.enabled"]
    shown["config"]["ui"]["port"] = 8080
    shown["config"]["ui"]["enabled"] = True
    assert put_config(client, shown["config"]).json["restart_for"] == []


def test_removing_a_channel_that_looks_like_the_next_one_keeps_the_right_secret(client, env):
    a = {"type": "webhook", "url": "https://hooks.example.com/AAA", "token": "token-a"}
    b = {"type": "webhook", "url": "https://hooks.example.com/BBB", "token": "token-b"}
    env.config.update(lambda raw: raw["notify"].update(channels=[a, b]))
    shown = client.get("/api/settings").json["config"]
    assert shown["notify"]["channels"][0]["url"] == shown["notify"]["channels"][1]["url"]
    del shown["notify"]["channels"][0]
    assert put_config(client, shown).status_code == 200
    assert env.config.raw()["notify"]["channels"] == [b]


def test_channel_test_uses_the_secret_of_the_channel_that_was_clicked(client, env, monkeypatch):
    a = {"type": "webhook", "url": "https://hooks.example.com/AAA", "token": "token-a"}
    b = {"type": "webhook", "url": "https://hooks.example.com/BBB", "token": "token-b"}
    env.config.update(lambda raw: raw["notify"].update(channels=[a, b]))
    shown = client.get("/api/settings").json["config"]
    del shown["notify"]["channels"][0]  # not saved yet: the UI tests channel 0 of its draft, which is b
    sent = []
    monkeypatch.setattr(notify, "test_channel", lambda ch: sent.append(ch))
    assert client.post("/api/settings/test-channel", json={"channel": shown["notify"]["channels"][0], "index": 0}).json["ok"]
    assert sent == [b]


def test_owner_out_of_range_is_a_422(client, env):
    shown = client.get("/api/settings").json["config"]
    shown["target"]["owner"] = "5000000000:1"
    r = put_config(client, shown)
    assert r.status_code == 422 and "target.owner" in r.json["errors"]


def test_preview_uses_last_medium_and_next_free_sequence(client, env):
    r = client.post("/api/settings/preview", json={"template": "{label}_{seq}", "date_format": "%Y"}).json
    assert r == {"name": "SDCARD_001", "based_on": "sample values"}
    add_import(env, "i", label="EOS_R5", target_path=str(env.target / "EOS_R5_001"))
    (env.target / "EOS_R5_001").mkdir()
    r = client.post("/api/settings/preview", json={"template": "{label}_{seq}", "date_format": "%Y"}).json
    assert r["name"] == "EOS_R5_002" and r["based_on"] == "the last medium"


def test_preview_reports_template_errors_as_data(client):
    r = client.post("/api/settings/preview", json={"template": "{nonsense}", "date_format": "%Y"})
    assert r.status_code == 200 and "error" in r.json and "name" not in r.json
    assert "error" in client.post("/api/settings/preview", json={"template": "/abs/{date}", "date_format": "%Y"}).json
    assert client.post("/api/settings/preview", json={"template": "x"}).status_code == 400


def test_test_target(client, env, tmp_path):
    ok = client.post("/api/settings/test-target", json={"root": str(env.target)}).json
    assert ok["ok"] is True and ok["free_bytes"] > 0 and ok["error"] is None
    assert list(env.target.iterdir()) == []  # the probe file is gone
    missing = client.post("/api/settings/test-target", json={"root": str(tmp_path / "nope")}).json
    assert missing["ok"] is False and missing["error"] and missing["free_bytes"] is None
    assert client.post("/api/settings/test-target", json={"root": " "}).status_code == 400
    assert env.config.current.target.root == str(env.target)  # testing does not change the config


def test_test_channel_restores_masked_secrets_and_maps_errors(client, env, monkeypatch):
    set_webhook(env)
    seen = []
    monkeypatch.setattr(notify, "test_channel", lambda ch: seen.append(dict(ch)))
    masked = client.get("/api/settings").json["config"]["notify"]["channels"][0]
    assert masked["token"] != "tok-secret"
    r = client.post("/api/settings/test-channel", json={"channel": masked, "index": 0})
    assert r.json == {"ok": True, "error": None}
    assert seen[0]["token"] == "tok-secret" and seen[0]["url"].endswith("/SECRET")

    # a masked secret is never sent to a different host
    moved = {**masked, "url": "https://other.example.com/x"}
    client.post("/api/settings/test-channel", json={"channel": moved, "index": 0})
    assert seen[1]["token"] != "tok-secret"

    # an unsaved channel beyond the end of the list is tested as given
    client.post("/api/settings/test-channel", json={"channel": {"type": "ntfy", "url": "https://n.example", "topic": "t"}, "index": 9})
    assert seen[2]["topic"] == "t"
    assert env.config.raw()["notify"]["channels"][0]["token"] == "tok-secret"

    def boom(ch):
        raise notify.ChannelError("example.com answered HTTP 500.")

    monkeypatch.setattr(notify, "test_channel", boom)
    assert client.post("/api/settings/test-channel", json={"channel": masked, "index": 0}).json == {"ok": False, "error": "example.com answered HTTP 500."}

    def crash(ch):
        raise RuntimeError("token tok-secret in message")

    monkeypatch.setattr(notify, "test_channel", crash)
    r = client.post("/api/settings/test-channel", json={"channel": masked, "index": 0}).json
    assert r["ok"] is False and "tok-secret" not in json.dumps(r)
    assert client.post("/api/settings/test-channel", json={"channel": masked, "index": -1}).status_code == 400
    assert client.post("/api/settings/test-channel", json={"channel": "x", "index": 0}).status_code == 400


# --------------------------------------------------------------------- devices


def test_allow_of_a_card_slot_allows_the_slot_not_the_card_in_it(client, env):
    # For a built-in slot udev reports the serial of the card that is in it.
    env.watcher.disks = [disk("mmcblk0", "CARD-A", "mmc")]
    assert client.post("/api/devices/allow", json={"name": "mmcblk0"}).json == {"path": "/dev/mmcblk0"}
    assert {"serial": "CARD-A"} not in env.config.raw()["source"]["allow"]


def test_devices_view(client, env):
    parts = [
        Partition("sdb1", "/dev/sdb1", 1, 63_000_000_000, "exfat", "EOS_R5"),
        Partition("sdb2", "/dev/sdb2", 2, 1_000_000_000, "btrfs", None),
    ]
    env.watcher.disks = [disk("sdb", "SN1", "usb", parts), disk("sda", "INT1", "ata")]
    env.store.create(ImportRecord(id="r", started_at=T0, device="/dev/sdb", state="copying"))
    items = {d["name"]: d for d in client.get("/api/devices").json["items"]}
    assert items["sdb"]["allowed"] is True and items["sdb"]["in_use_by_import"] is True
    assert items["sda"]["allowed"] is False and items["sda"]["in_use_by_import"] is False
    assert [p["supported"] for p in items["sdb"]["partitions"]] == [True, False]
    assert set(items["sdb"]) == {"name", "path", "size", "bus", "removable", "serial", "allowed", "rule", "in_use_by_import", "partitions"}


def test_allow_adds_serial_or_path_and_is_idempotent(client, env):
    env.watcher.disks = [disk("sda", "INT1", "ata"), disk("sdc", None, "ata")]
    assert client.post("/api/devices/allow", json={"name": "sda"}).json == {"serial": "INT1"}
    assert client.post("/api/devices/allow", json={"name": "sda"}).json == {"serial": "INT1"}
    assert client.post("/api/devices/allow", json={"name": "sdc"}).json == {"path": "/dev/sdc"}
    rules = env.config.raw()["source"]["allow"]
    assert rules.count({"serial": "INT1"}) == 1 and {"path": "/dev/sdc"} in rules
    assert {d["name"]: d["allowed"] for d in client.get("/api/devices").json["items"]} == {"sda": True, "sdc": True}
    assert client.post("/api/devices/allow", json={"name": "gone"}).status_code == 404
    assert client.post("/api/devices/allow", json={}).status_code == 404


def test_a_disk_the_host_uses_is_a_note_and_does_not_turn_the_state_red(client, env):
    a, b = disk("sda", "HOST"), disk("sdc", "SN2")
    env.watcher.disks = [a, b]
    add_import(env, "b-ok", 1, "verified")
    env.jobs.media = {b.identity: ("b-ok", None)}
    env.jobs.in_use = {a.identity}
    env.jobs.snapshot = {"jobs": []}
    data = client.get("/api/status").json
    assert data["state"] == "idle"
    media = media_of(client)
    assert media["/dev/sda"]["in_use"] is True and media["/dev/sda"]["import"] is None and media["/dev/sda"]["error"] is None
    assert media["/dev/sdc"]["in_use"] is False


def test_status_uses_the_result_the_history_could_not_store(client, env):
    a = disk("sdb", "SN1")
    env.watcher.disks = [a]
    started = ImportRecord(id="a1", started_at=T0, device="/dev/sdb", state="finalizing")
    env.store.create(started)
    env.jobs.media = {a.identity: ("a1", None)}
    env.jobs.unsaved = {a.identity: ImportRecord(id="a1", started_at=T0, device="/dev/sdb", state="finished", result="failed", error="The target is full.")}
    env.jobs.snapshot = {"jobs": []}
    data = client.get("/api/status").json
    assert data["media"][0]["import"]["result"] == "failed" and data["media"][0]["import"]["error"] == "The target is full."
    assert data["state"] == "error"


# ---------------------------------------------------------------- the status must not wait for the disk


def test_saving_settings_checks_the_target_outside_the_config_lock(client, env, monkeypatch):
    """The folder test touches the target, which can be slow while a card is copied. The watcher polls the config under the lock."""
    entered, release = threading.Event(), threading.Event()
    real = config.check_target

    def slow_check(cfg):
        entered.set()
        release.wait(10)
        return real(cfg)

    monkeypatch.setattr(config, "check_target", slow_check)
    body = client.get("/api/settings").json
    body["config"]["target"]["template"] = "{label}_{seq}_x"
    saver = threading.Thread(target=lambda: client.put("/api/settings", json=body), daemon=True)
    saver.start()
    try:
        assert entered.wait(5)
        polled = []
        poller = threading.Thread(target=lambda: polled.append(env.config.poll()), daemon=True)
        poller.start()
        poller.join(2)
        assert not poller.is_alive(), "the config lock was held during the folder test"
        status = []
        asker = threading.Thread(target=lambda: status.append(env.app.test_client().get("/api/status")), daemon=True)
        asker.start()
        asker.join(2)
        assert not asker.is_alive()
    finally:
        release.set()
        saver.join(5)
    assert env.config.current.target.template == "{label}_{seq}_x"


def test_a_save_whose_target_changed_meanwhile_is_checked_again(client, env, monkeypatch):
    calls = []
    real = config.check_target

    def counting(cfg):
        calls.append(cfg.target.root)
        return real(cfg)

    monkeypatch.setattr(config, "check_target", counting)
    body = client.get("/api/settings").json
    other = env.target.parent / "other"
    other.mkdir()
    body["config"]["target"]["root"] = str(other)
    assert client.put("/api/settings", json=body).status_code == 200
    assert calls == [str(other)]  # once: the stored root equalled the checked one inside the lock
    body = client.get("/api/settings").json  # the page that saved shows the new revision
    body["config"]["target"]["root"] = str(env.target.parent / "missing")
    r = client.put("/api/settings", json=body)
    assert r.status_code == 422 and "target.root" in r.json["errors"]


def test_there_are_enough_web_threads_for_slow_requests_next_to_the_status_poll():
    from ingest.__main__ import WEB_THREADS

    # A manifest download, a test message and a folder test can each wait for a long time.
    assert WEB_THREADS >= 8


# ---------------------------------------------------------------- review findings


def test_status_says_how_old_the_device_list_is_and_what_time_the_service_has(client, env):
    env.watcher.age = 12.34
    body = client.get("/api/status").json
    assert body["scan_age_s"] == 12.3
    assert datetime.fromisoformat(body["now"]).tzinfo is not None


def test_healthz_fails_when_the_device_scan_has_hung_for_a_minute(env):
    env.watcher.age = web.SCAN_STUCK_SECONDS - 1
    assert env.client.get("/healthz").status_code == 200
    env.watcher.age = web.SCAN_STUCK_SECONDS + 1
    assert env.client.get("/healthz").status_code == 503


def test_saving_stale_settings_is_refused_and_changes_made_elsewhere_survive(client, env):
    """Tab A loads the settings, the Devices button adds a rule, tab A saves one other value."""
    shown = client.get("/api/settings").json
    env.watcher.disks = [disk("sdb", "SN1")]
    assert client.post("/api/devices/allow", json={"name": "sdb"}).status_code == 200
    shown["config"]["target"]["reserve_gb"] = 7
    r = put_config(client, shown["config"], shown["revision"])
    assert r.status_code == 409 and "Nothing was saved" in r.json["error"]
    stored = env.config.raw()
    assert {"serial": "SN1"} in stored["source"]["allow"]
    assert stored["target"]["reserve_gb"] != 7
    # After loading again, the same edit goes through and keeps the new rule.
    fresh = client.get("/api/settings").json
    fresh["config"]["target"]["reserve_gb"] = 7
    assert put_config(client, fresh["config"], fresh["revision"]).status_code == 200
    assert {"serial": "SN1"} in env.config.raw()["source"]["allow"]


def test_a_save_needs_the_revision(client, env):
    shown = client.get("/api/settings").json
    assert client.put("/api/settings", json={"config": shown["config"]}).status_code == 400
    assert client.put("/api/settings", json={"config": shown["config"], "revision": 5}).status_code == 400


def test_a_save_returns_the_new_revision_and_a_password_change_does_not_change_it(client, env):
    shown = client.get("/api/settings").json
    shown["config"]["queue"]["parallel"] = 2
    saved = put_config(client, shown["config"], shown["revision"]).json
    assert saved["revision"] != shown["revision"]
    assert client.get("/api/settings").json["revision"] == saved["revision"]
    assert client.post("/api/password", json={"current": PW, "new": "another long one"}).status_code == 200
    assert client.get("/api/settings").json["revision"] == saved["revision"]
    saved["config"]["queue"]["parallel"] = 3
    assert put_config(client, saved["config"], saved["revision"]).status_code == 200


def test_the_devices_list_names_the_rule_that_the_button_adds(client, env):
    parts = [Partition("sdb1", "/dev/sdb1", 1, 10, "exfat", "EOS_R5")]
    env.watcher.disks = [disk("mmcblk0", "CARD-A", "mmc"), disk("sdb", "SN1", "usb", parts), disk("sdc", None, "usb")]
    items = {d["name"]: d for d in client.get("/api/devices").json["items"]}
    assert items["mmcblk0"]["rule"] == {"path": "/dev/mmcblk0"}
    assert items["sdb"]["rule"] == {"serial": "SN1"}
    assert items["sdc"]["rule"] == {"path": "/dev/sdc"}
    for name, d in items.items():
        assert client.post("/api/devices/allow", json={"name": name}).json == d["rule"]
