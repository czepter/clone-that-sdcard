import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import ingest.store as store_module
from ingest.models import ImportRecord, ManifestEntry
from ingest.selection import display_path
from ingest.store import Store

T0 = datetime(2026, 12, 16, 9, 0, 0, tzinfo=timezone.utc)
CEST = timezone(timedelta(hours=2))


def rec(id="a", minutes=0, **kw) -> ImportRecord:
    return ImportRecord(id=id, started_at=T0 + timedelta(minutes=minutes), device="/dev/sdb", **kw)


def entry(path="DCIM/a.jpg", checksum="c1", size=10, **kw) -> ManifestEntry:
    return ManifestEntry(path=path, size=size, mtime_ns=123, algorithm="xxh64", checksum=checksum, **kw)


@pytest.fixture
def db(tmp_path):
    s = Store(tmp_path / "data" / "history.db")
    yield s
    s.close()


def finish(db, id, result="verified", **kw):
    db.update(id, state="finished", result=result, finished_at=T0 + timedelta(hours=1), **kw)


# ------------------------------------------------------------ records


def test_record_round_trips_every_field(db):
    r = ImportRecord(
        id="x1",
        started_at=datetime(2026, 12, 16, 11, 30, 5, 123456, tzinfo=CEST),
        device="/dev/sdb",
        state="finished",
        result="failed",
        finished_at=datetime(2026, 12, 16, 11, 45, tzinfo=CEST),
        label="EOS_R5",
        serial="SN1",
        camera="Canon EOS R5",
        fs_type="exfat",
        fingerprint="f" * 64,
        files=12,
        bytes=2**40,
        excluded=3,
        target_path="/target/2026-12-16_EOS_R5_001",
        incomplete_path="/target/.incomplete/x1",
        error="Read error: Käse",
        warnings=["one", "two ünï"],
    )
    db.create(r)
    got = db.get("x1")
    assert got == r
    assert got.started_at.utcoffset() == timedelta(hours=2)
    assert got.warnings == ["one", "two ünï"] and got.warnings is not r.warnings


def test_defaults_round_trip(db):
    db.create(rec())
    got = db.get("a")
    assert got == rec() and got.result is None and got.warnings == []


def test_get_unknown_is_none(db):
    assert db.get("nope") is None


def test_duplicate_id_is_refused_without_changing_the_first(db):
    db.create(rec(label="first"))
    with pytest.raises(sqlite3.IntegrityError):
        db.create(rec(label="second"))
    assert db.get("a").label == "first"


def test_naive_times_are_refused(db):
    with pytest.raises(ValueError):
        db.create(ImportRecord(id="n", started_at=datetime(2026, 1, 1), device="/dev/sdb"))
    db.create(rec())
    with pytest.raises(ValueError):
        db.update("a", finished_at=datetime(2026, 1, 1))
    assert db.get("a").finished_at is None


def test_update_changes_only_the_given_fields(db):
    db.create(rec(label="L", warnings=["w"]))
    db.update("a", state="copying", files=5, bytes=100, warnings=["w", "v"], error=None)
    got = db.get("a")
    assert (got.state, got.files, got.bytes, got.warnings, got.label) == ("copying", 5, 100, ["w", "v"], "L")
    db.update("a", label=None)
    assert db.get("a").label is None
    db.update("a")


def test_update_rejects_unknown_ids_fields_and_values(db):
    db.create(rec())
    with pytest.raises(KeyError):
        db.update("missing", state="copying")
    with pytest.raises(TypeError):
        db.update("a", id="b")
    with pytest.raises(TypeError):
        db.update("a", bogus=1)
    with pytest.raises(ValueError):
        db.update("a", result="success")
    with pytest.raises(ValueError):
        db.update("a", state="done")
    assert db.get("a") == rec()


def test_failed_update_does_not_half_apply(db):
    db.create(rec())
    with pytest.raises(ValueError):
        db.update("a", files=9, result="bogus")
    assert db.get("a").files == 0


def test_list_is_newest_first_with_total_filter_and_paging(db):
    for i in range(7):
        db.create(rec(f"r{i}", minutes=i))
    for i in range(0, 7, 2):
        finish(db, f"r{i}", "verified")
    finish(db, "r1", "failed")
    items, total = db.list()
    assert [r.id for r in items] == [f"r{i}" for i in range(6, -1, -1)] and total == 7
    items, total = db.list(result="verified")
    assert [r.id for r in items] == ["r6", "r4", "r2", "r0"] and total == 4
    items, total = db.list(limit=2, offset=1)
    assert [r.id for r in items] == ["r5", "r4"] and total == 7
    assert db.list(result="aborted") == ([], 0)
    assert db.list(limit=2, offset=100) == ([], 7)
    assert db.list(limit=-5)[0] == []


def test_list_orders_by_time_across_utc_offsets(db):
    # 10:00+02:00 is 08:00 UTC, earlier than 09:00 UTC although "10" sorts after "09" as text
    db.create(ImportRecord(id="early", started_at=datetime(2026, 12, 16, 10, 0, tzinfo=CEST), device="/dev/sdb"))
    db.create(ImportRecord(id="late", started_at=datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc), device="/dev/sdb"))
    assert [r.id for r in db.list()[0]] == ["late", "early"]
    assert db.last_medium().id == "late"


def test_same_start_time_keeps_creation_order(db):
    db.create(rec("first"))
    db.create(rec("second"))
    assert [r.id for r in db.list()[0]] == ["second", "first"]


def test_running_means_no_result_yet_oldest_first(db):
    db.create(rec("old", minutes=0))
    db.create(rec("mid", minutes=1, state="copying"))
    db.create(rec("done", minutes=2))
    finish(db, "done")
    db.create(rec("new", minutes=3, state="finalizing"))
    assert [r.id for r in db.running()] == ["old", "mid", "new"]


def test_last_medium_is_the_newest_record_of_any_result(db):
    assert db.last_medium() is None
    db.create(rec("a", minutes=0, label="A"))
    db.create(rec("b", minutes=1, label="B"))
    finish(db, "b", "failed")
    assert db.last_medium().label == "B"


def test_find_verified_by_fingerprint_takes_the_newest_verified_only(db):
    for i, (result, fp) in enumerate(
        [("verified", "fp1"), ("verified", "fp1"), ("failed", "fp1"), ("already_imported", "fp1"), ("verified", "fp2")]
    ):
        db.create(rec(f"r{i}", minutes=i, fingerprint=fp))
        finish(db, f"r{i}", result)
    db.create(rec("running", minutes=9, fingerprint="fp1"))
    assert db.find_verified_by_fingerprint("fp1").id == "r1"
    assert db.find_verified_by_fingerprint("fp2").id == "r4"
    assert db.find_verified_by_fingerprint("other") is None


def test_target_name_used(db):
    db.create(rec("a", target_path="/target/2026-12-16_EOS_001"))
    db.create(rec("b", target_path="/target/cam/2026-12-16_X_001"))
    db.create(rec("c"))
    assert db.target_name_used("2026-12-16_EOS_001")
    assert db.target_name_used("cam/2026-12-16_X_001")
    assert db.target_name_used("2026-12-16_X_001")  # also seen from the end; erring on the safe side
    assert not db.target_name_used("2026-12-16_EOS_002")
    assert not db.target_name_used("EOS_001")  # a part of a name is not the name
    assert not db.target_name_used("")


def test_target_name_used_counts_a_job_that_is_still_finalizing(db):
    db.create(rec("a", state="finalizing", target_path="/target/name_001"))
    assert db.target_name_used("name_001")


def test_target_name_used_wildcards_are_literal(db):
    db.create(rec("a", target_path="/target/abc"))
    assert not db.target_name_used("a%")
    assert not db.target_name_used("a_c")


# ------------------------------------------------------------ manifest


def test_files_round_trip_in_insertion_order(db):
    db.create(rec())
    entries = [
        entry("b.jpg", "c2", 5),
        entry("a.jpg", "c1", 6, status="deduplicated", existing_path="2026/x/a.jpg"),
        entry("c.jpg", None, 7, status="failed", error="checksum mismatch"),
    ]
    db.add_files("a", entries[:2])
    db.add_files("a", entries[2:])
    assert list(db.files("a")) == entries
    assert list(db.files("other")) == []


def test_files_with_more_than_one_chunk(db, monkeypatch):
    monkeypatch.setattr(store_module, "_CHUNK", 7)
    db.create(rec())
    entries = [entry(f"f{i:03}", f"c{i}", i) for i in range(50)]
    db.add_files("a", entries)
    assert list(db.files("a")) == entries
    db.add_files("a", [])
    assert len(list(db.files("a"))) == 50


def test_add_files_for_an_unknown_import_stores_nothing(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.add_files("missing", [entry()])
    db.create(rec())
    assert list(db.files("a")) == []


def test_add_files_is_all_or_nothing(db):
    db.create(rec())
    good, bad = entry("ok"), entry("bad")
    bad.size = None
    with pytest.raises(sqlite3.IntegrityError):
        db.add_files("a", [good, bad])
    assert list(db.files("a")) == []


def test_file_errors_lists_failed_entries_only(db):
    db.create(rec())
    db.add_files(
        "a",
        [
            entry("ok.jpg"),
            entry("bad1.jpg", None, status="failed", error="checksum mismatch"),
            entry("dedup.jpg", status="deduplicated", existing_path="x"),
            entry("bad2.jpg", None, status="failed", error="read error"),
        ],
    )
    errors = db.file_errors("a")
    assert errors == [("bad1.jpg", "checksum mismatch"), ("bad2.jpg", "read error")]
    assert errors[0].path == "bad1.jpg" and errors[0].error == "checksum mismatch"
    assert db.file_errors("none") == []


def verified_import(db, id, target, entries, minutes=0, result="verified"):
    db.create(rec(id, minutes=minutes, target_path=target))
    db.add_files(id, entries)
    finish(db, id, result)


def test_find_file_returns_paths_relative_to_the_root_newest_first(db):
    verified_import(db, "a", "/target/old", [entry("DCIM/a.jpg", "c1", 10)], minutes=0)
    verified_import(db, "b", "/target/new", [entry("DCIM/z.jpg", "c1", 10), entry("x.jpg", "c1", 11)], minutes=1)
    assert db.find_file("xxh64", "c1", 10, root="/target") == ["new/DCIM/z.jpg", "old/DCIM/a.jpg"]
    assert db.find_file("xxh64", "c1", 10, root="/target/") == ["new/DCIM/z.jpg", "old/DCIM/a.jpg"]
    assert db.find_file("xxh64", "c1", 10) == ["/target/new/DCIM/z.jpg", "/target/old/DCIM/a.jpg"]


def test_find_file_requires_same_size_algorithm_and_a_verified_file_in_a_verified_import(db):
    verified_import(db, "a", "/target/a", [entry("f", "c1", 10)])
    verified_import(db, "failed", "/target/f", [entry("f", "c1", 10)], minutes=1, result="failed")
    verified_import(db, "dedup", "/target/d", [entry("f", "c1", 10, status="deduplicated", existing_path="a/f")], minutes=2)
    verified_import(db, "bad", "/target/b", [entry("f", "c1", 10, status="failed")], minutes=3)
    db.create(rec("running", minutes=4, target_path="/target/r"))
    db.add_files("running", [entry("f", "c1", 10)])
    assert db.find_file("xxh64", "c1", 10, root="/target") == ["a/f"]
    assert db.find_file("xxh64", "c1", 11, root="/target") == []
    assert db.find_file("blake3", "c1", 10, root="/target") == []
    assert db.find_file("xxh64", "c2", 10, root="/target") == []


def test_find_file_ignores_imports_outside_the_root(db):
    verified_import(db, "a", "/target/a", [entry("f", "c1", 10)], minutes=0)
    verified_import(db, "b", "/targetX/b", [entry("f", "c1", 10)], minutes=1)
    verified_import(db, "c", "/elsewhere/c", [entry("f", "c1", 10)], minutes=2)
    assert db.find_file("xxh64", "c1", 10, root="/target") == ["a/f"]


def test_find_file_is_limited(db):
    for i in range(store_module._MAX_FILE_MATCHES + 5):
        verified_import(db, f"i{i}", f"/target/i{i}", [entry("f", "c1", 10)], minutes=i)
    found = db.find_file("xxh64", "c1", 10, root="/target")
    assert len(found) == store_module._MAX_FILE_MATCHES and found[0] == f"i{store_module._MAX_FILE_MATCHES + 4}/f"


def test_all_deduplicated_import_without_target_is_skipped(db):
    db.create(rec("a"))
    db.add_files("a", [entry("f", "c1", 10)])
    finish(db, "a")  # verified, but no folder was created
    assert db.find_file("xxh64", "c1", 10) == []


# ------------------------------------------------------------ non-UTF-8 names


BAD = b"DCIM/caf\xe9_\xff.jpg".decode("utf-8", "surrogateescape")


def test_undecodable_file_names_round_trip(db):
    db.create(rec())
    db.add_files("a", [entry(BAD), entry("ok", None, status="failed", error=f"cannot read {BAD}")])
    first, second = db.files("a")
    assert first.path == BAD and first.path.encode("utf-8", "surrogateescape") == b"DCIM/caf\xe9_\xff.jpg"
    assert second.error == f"cannot read {BAD}"
    assert db.file_errors("a") == [("ok", f"cannot read {BAD}")]


def test_undecodable_names_in_existing_path_find_file_and_records(db):
    verified_import(db, "a", "/target/" + BAD, [entry(BAD, "c1", 10)])
    db.update("a", label=BAD, serial=BAD, error=BAD, warnings=[BAD], camera=BAD, device=BAD)
    assert db.find_file("xxh64", "c1", 10, root="/target") == [BAD + "/" + BAD]
    got = db.get("a")
    assert got.target_path == "/target/" + BAD
    assert got.label == got.serial == got.error == got.camera == got.device == BAD
    assert got.warnings == [BAD]
    assert db.target_name_used(BAD)
    db.add_files("a", [entry("renamed", "c9", status="deduplicated", existing_path=BAD)])
    assert [e.existing_path for e in db.files("a")][-1] == BAD


def test_names_with_unencodable_surrogates_do_not_crash(db):
    odd = "bad\ud800name"
    db.create(rec(label=odd))
    assert db.get("a").label is not None


def test_display_text_has_replacement_characters_and_is_json_safe():
    shown = display_path(BAD)
    assert shown == "DCIM/caf�_�.jpg"
    assert json.loads(json.dumps({"p": shown}, ensure_ascii=False))["p"] == shown
    shown.encode("utf-8")


# ------------------------------------------------------------ database


def test_data_survives_reopening_and_keeps_user_version(tmp_path):
    path = tmp_path / "history.db"
    s = Store(path)
    s.create(rec(label="kept"))
    s.add_files("a", [entry()])
    s.close()
    s = Store(path)
    assert s.get("a").label == "kept" and len(list(s.files("a"))) == 1
    s.close()
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == len(store_module._MIGRATIONS)
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    con.close()


def test_creates_missing_parent_directory(tmp_path):
    Store(tmp_path / "a" / "b" / "h.db").close()
    assert (tmp_path / "a" / "b" / "h.db").exists()


def test_database_from_a_newer_version_is_refused_and_untouched(tmp_path):
    path = tmp_path / "h.db"
    Store(path).close()
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version = 99")
    con.close()
    with pytest.raises(RuntimeError):
        Store(path)
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 99
    con.close()


def test_migration_runs_all_steps_or_none(tmp_path, monkeypatch):
    path = tmp_path / "h.db"
    monkeypatch.setattr(
        store_module,
        "_MIGRATIONS",
        [["CREATE TABLE t (x)"], ["ALTER TABLE t ADD COLUMN y", "THIS IS NOT SQL"]],
    )
    with pytest.raises(sqlite3.OperationalError):
        Store(path)
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 0
    assert con.execute("SELECT name FROM sqlite_master").fetchall() == []
    con.close()


def test_migration_from_an_older_version(tmp_path, monkeypatch):
    path = tmp_path / "h.db"
    original = store_module._MIGRATIONS
    Store(path).close()
    monkeypatch.setattr(store_module, "_MIGRATIONS", [*original, ["CREATE TABLE extra (x)"]])
    s = Store(path)
    s.close()
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 2
    assert con.execute("SELECT name FROM sqlite_master WHERE name = 'extra'").fetchone()
    con.close()


# ------------------------------------------------------------ threads


def test_many_threads_writing_and_reading(db):
    errors = []
    per_thread = 10

    def worker(n):
        try:
            for i in range(per_thread):
                id = f"t{n}-{i}"
                db.create(rec(id, minutes=n * per_thread + i, fingerprint=f"fp{n}"))
                db.add_files(id, [entry(f"f{i}", f"c{n}-{i}", i)])
                db.update(id, state="copying", files=i)
                finish(db, id, "verified", target_path=f"/target/{id}")
                assert db.get(id).result == "verified"
                db.list(limit=5)
                db.running()
                db.find_file("xxh64", f"c{n}-{i}", i, root="/target")
                db.target_name_used(id)
                list(db.files(id))
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    items, total = db.list(limit=1000)
    assert total == 8 * per_thread == len(items)
    assert db.running() == []


def test_concurrent_updates_to_one_record_all_land_whole(db):
    db.create(rec())

    def worker(n):
        for i in range(10):
            db.update("a", files=n * 100 + i, bytes=n * 100 + i)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    got = db.get("a")
    assert got.files == got.bytes


def test_a_slow_manifest_reader_does_not_block_writers(db, monkeypatch):
    monkeypatch.setattr(store_module, "_CHUNK", 10)
    db.create(rec())
    db.add_files("a", [entry(f"f{i}", f"c{i}", i) for i in range(100)])
    reader = db.files("a")
    next(reader)  # a half-read stream, as when a download stalls
    done = threading.Event()

    def write():
        db.create(rec("b", minutes=1))
        db.update("b", files=1)
        done.set()

    threading.Thread(target=write, daemon=True).start()
    assert done.wait(5)
    assert len(list(reader)) == 99


def test_readers_never_see_a_half_written_manifest(db):
    db.create(rec())
    stop = threading.Event()
    seen = []

    def reader():
        while not stop.is_set():
            seen.append(len(list(db.files("a"))))

    t = threading.Thread(target=reader)
    t.start()
    for _ in range(20):
        db.add_files("a", [entry(f"f{i}-{time.monotonic_ns()}", f"c{i}", i) for i in range(50)])
    stop.set()
    t.join()
    assert all(n % 50 == 0 for n in seen)


# ------------------------------------------------------------ reads and writes

# The status page reads the history on every poll. A commit waits for the disk, and during a heavy copy
# that takes seconds, so a read must not queue behind it.


def run_in_thread(fn):
    out = {}

    def target():
        out["value"] = fn()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, out


def test_reads_do_not_wait_for_a_write_in_progress(db):
    db.create(rec("a"))
    finish(db, "a")
    writing, stop = threading.Event(), threading.Event()

    def slow_commit():
        with db._tx() as conn:  # the write lock is held, as during a commit that waits for the disk
            conn.execute("UPDATE imports SET label = CAST('during' AS BLOB) WHERE id = 'a'")
            writing.set()
            stop.wait(10)

    writer = threading.Thread(target=slow_commit, daemon=True)
    writer.start()
    assert writing.wait(5)
    try:
        started = time.monotonic()
        reads = [
            run_in_thread(lambda: db.get("a")),
            run_in_thread(lambda: db.list(limit=10)),
            run_in_thread(lambda: db.running()),
            run_in_thread(lambda: db.last_medium()),
            run_in_thread(lambda: db.count_files("a")),
            run_in_thread(lambda: db.target_name_used("x")),
        ]
        for t, _ in reads:
            t.join(2)
        assert not any(t.is_alive() for t, _ in reads), "a read waited for the write lock"
        assert time.monotonic() - started < 1.5
        # A reader sees the last committed state, not the half-written one.
        assert reads[0][1]["value"].label is None
    finally:
        stop.set()
        writer.join(5)
    assert db.get("a").label == "during"


def test_a_write_is_visible_to_the_next_read_from_any_thread(db):
    db.create(rec("a"))
    t, out = run_in_thread(lambda: db.get("a"))
    t.join(5)
    assert out["value"].id == "a"
    db.update("a", label="L")
    t, out = run_in_thread(lambda: db.get("a").label)
    t.join(5)
    assert out["value"] == "L"


def test_read_connections_are_reused_limited_and_closed(db):
    for _ in range(30):
        db.get("nothing")
    assert len(db._readers) == 1
    barrier = threading.Barrier(12)

    def read():
        with db._read() as conn:
            barrier.wait(5)
            conn.execute("SELECT 1").fetchone()

    threads = [threading.Thread(target=read) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(db._readers) <= store_module._READERS_KEPT
    db.close()
    assert db._readers == []
    with pytest.raises(sqlite3.ProgrammingError):
        db._db.execute("SELECT 1")


def test_a_failed_read_does_not_return_a_broken_connection(db):
    with pytest.raises(sqlite3.OperationalError):
        with db._read() as conn:
            conn.execute("SELECT * FROM nothing")
    assert db.get("a") is None


def test_the_read_connections_cannot_write(db):
    with pytest.raises(sqlite3.OperationalError):
        with db._read() as conn:
            conn.execute("DELETE FROM imports")
