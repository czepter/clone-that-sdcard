import copy
import json
import os
import stat
import threading

import pytest
import yaml

import ingest.config as config
from ingest.config import (
    DEFAULTS,
    MASK,
    Config,
    ConfigError,
    ConfigStore,
    check_target,
    mask,
    parse,
    to_dict,
    unmask,
)


def raw_with(**sections):
    raw = copy.deepcopy(DEFAULTS)
    for key, value in sections.items():
        if isinstance(value, dict) and isinstance(raw.get(key), dict):
            raw[key].update(value)
        else:
            raw[key] = value
    return raw


def errors_of(raw) -> dict[str, str]:
    with pytest.raises(ConfigError) as info:
        parse(raw)
    return info.value.errors


def channels(*items):
    return {"notify": {"channels": list(items)}}


WEBHOOK = {"type": "webhook", "url": "https://hooks.example.com/services/T0/B1/SECRETPATH", "token": "tok-123"}
NTFY = {"type": "ntfy", "url": "https://ntfy.example.org", "topic": "cards", "token": "tk_ntfy"}
SMTP = {
    "type": "smtp", "host": "mail.example.com", "port": 465, "security": "tls",
    "username": "me", "password": "hunter2-pass", "from": "a@example.com", "to": "b@example.com",
}  # fmt: skip
SECRETS = ["SECRETPATH", "tok-123", "tk_ntfy", "hunter2-pass"]


# ------------------------------------------------------------ parsing


def test_empty_config_gets_the_defaults():
    cfg = parse({})
    assert to_dict(cfg) == DEFAULTS
    assert cfg.target.root == "/target"
    assert cfg.source.exclude == ("**/.*", "System Volume Information/**", "$RECYCLE.BIN/**")
    assert [r.bus for r in cfg.source.allow] == [None, "usb"]
    assert [c["type"] for c in cfg.notify.channels] == ["webhook", "ntfy", "smtp"]


def test_defaults_are_not_shared_between_parses():
    parse({}).notify.channels[0]["url"]
    cfg = parse({})
    to_dict(cfg)["notify"]["channels"][0]["url"] = "changed"
    assert parse({}).notify.channels[0]["url"] == ""
    assert DEFAULTS["notify"]["channels"][0]["url"] == ""


def test_only_target_root_set_is_enough():
    cfg = parse({"target": {"root": "/mnt/photos"}})
    assert cfg.target.root == "/mnt/photos"
    assert cfg.target.template == "{date}_{label}_{seq}"
    assert cfg.verify.dedup_media is True


def test_round_trip_through_to_dict():
    raw = raw_with(
        source={"allow": [{"serial": "ABC"}, {"path": "/dev/sd?"}], "subfolders": ["DCIM"]},
        target={"owner": "1000:100", "reserve_gb": 2.5},
        hooks={"on_state": "led {state}"},
        ui={"password_hash": "scrypt:abc"},
        log_level="debug",
        **channels(WEBHOOK, NTFY, SMTP),
    )
    cfg = parse(raw)
    assert to_dict(cfg) == raw
    assert parse(to_dict(cfg)) == cfg


def test_config_is_frozen_and_sequences_are_tuples():
    cfg = parse({})
    assert isinstance(cfg.source.allow, tuple) and isinstance(cfg.notify.channels, tuple)
    with pytest.raises(Exception):
        cfg.target = None  # type: ignore[misc]
    assert isinstance(cfg, Config)


def test_unknown_keys_are_errors_with_dotted_paths():
    errors = errors_of(
        {
            "bogus": 1,
            "target": {"rooot": "/x"},
            "notify": {"channels": [{"type": "smtp", "hosst": "x"}]},
            "source": {"allow": [{"path": "/dev/sd*", "pth": "x"}]},
        }
    )
    assert set(errors) == {"bogus", "target.rooot", "notify.channels.0.hosst", "source.allow.0.pth"}


def test_all_errors_are_reported_at_once():
    errors = errors_of(
        raw_with(
            target={"template": "{nope}", "reserve_gb": "lots", "root": "relative"},
            queue={"parallel": 0},
            ui={"port": 70000},
        )
    )
    assert set(errors) == {"target.template", "target.reserve_gb", "target.root", "queue.parallel", "ui.port"}


@pytest.mark.parametrize(
    "path, value",
    [
        (("schema",), 2),
        (("schema",), "1"),
        (("schema",), True),
        (("source",), []),
        (("source", "allow"), "usb"),
        (("source", "allow"), [{}]),
        (("source", "allow"), [{"path": ""}]),
        (("source", "allow"), [{"path": "mmcblk0"}]),
        (("source", "allow"), [{"bus": "thunderbolt"}]),
        (("source", "allow"), ["/dev/sda"]),
        (("source", "subfolders"), ["../etc"]),
        (("source", "subfolders"), ["/etc"]),
        (("source", "subfolders"), ["a/../../b"]),
        (("source", "subfolders"), [""]),
        (("source", "include"), "**/*"),
        (("source", "exclude"), [1]),
        (("target", "root"), ""),
        (("target", "root"), "rel/path"),
        (("target", "root"), 5),
        (("target", "template"), "/abs"),
        (("target", "template"), "../x"),
        (("target", "template"), ".hidden"),
        (("target", "template"), "{label"),
        (("target", "date_format"), ""),
        (("target", "date_format"), 5),
        (("target", "reserve_gb"), -1),
        (("target", "reserve_gb"), True),
        (("target", "reserve_gb"), float("nan")),
        (("target", "owner"), "root"),
        (("target", "owner"), "1000:"),
        (("verify", "algorithm"), "md5"),
        (("verify", "dedup_media"), "yes"),
        (("queue", "parallel"), 0),
        (("queue", "parallel"), 99),
        (("queue", "parallel"), "2"),
        (("queue", "parallel"), True),
        (("notify", "progress_step_pct"), 101),
        (("notify", "progress_step_pct"), -1),
        (("notify", "channels"), {}),
        (("hooks", "on_state"), "led '{state}"),
        (("hooks", "on_state"), 5),
        (("ui", "enabled"), 1),
        (("ui", "port"), 0),
        (("ui", "password_hash"), 5),
        (("ui", "password_hash"), ""),
        (("log_level",), "verbose"),
        (("log_level",), "INFO"),
    ],
)
def test_invalid_value_is_rejected_at_its_path(path, value):
    raw = copy.deepcopy(DEFAULTS)
    node = raw
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    errors = errors_of(raw)
    assert any(key == ".".join(path) or key.startswith(".".join(path) + ".") for key in errors), errors


def test_non_mapping_config_is_rejected():
    assert errors_of([]) == {"": "The config must be a mapping."}
    assert errors_of({"source": None})["source"]


def test_empty_strings_clear_optional_fields():
    cfg = parse(raw_with(target={"owner": ""}, hooks={"on_state": " "}))
    assert cfg.target.owner is None and cfg.hooks.on_state is None


@pytest.mark.parametrize("value", [0, 0.5, 50, 1000])
def test_reserve_accepts_numbers(value):
    assert parse(raw_with(target={"reserve_gb": value})).target.reserve_gb == value


def test_date_format_must_produce_text():
    assert errors_of(raw_with(target={"date_format": "   "}))["target.date_format"]
    assert parse(raw_with(target={"date_format": "%d.%m.%Y"})).target.date_format == "%d.%m.%Y"


def test_error_texts_do_not_echo_values():
    secret = "very-secret-value"
    errors = errors_of(
        raw_with(
            **channels({"type": "webhook", "url": f"ftp://{secret}", "token": secret}),
            target={"template": f"{{{secret}}}"},
        )
    )
    assert "notify.channels.0.url" in errors
    assert secret not in json.dumps(errors).replace("{" + secret + "}", "")


# ---- channels


def test_inactive_channels_are_valid():
    cfg = parse(raw_with(**channels({"type": "webhook"}, {"type": "ntfy", "url": ""}, {"type": "smtp", "to": "x"})))
    assert cfg.notify.channels[2]["port"] == 587 and cfg.notify.channels[2]["security"] == "starttls"


@pytest.mark.parametrize(
    "channel, key",
    [
        ({"type": "webhook", "url": "hooks.example.com/x"}, "url"),
        ({"type": "webhook", "url": "ftp://example.com/x"}, "url"),
        ({"type": "webhook", "url": "https://"}, "url"),
        ({"type": "webhook", "url": "https://exa mple.com"}, "url"),
        ({"type": "webhook", "url": "https://example.com:99999/x"}, "url"),
        ({"type": "webhook", "url": 5}, "url"),
        ({"type": "webhook", "token": 5}, "token"),
        ({"type": "ntfy", "url": "https://ntfy.sh", "topic": ""}, "topic"),
        ({"type": "ntfy", "url": "ntfy.sh", "topic": "x"}, "url"),
        ({"type": "smtp", "host": "mail", "to": ""}, "to"),
        ({"type": "smtp", "host": "mail", "to": "a@x.org, nobody"}, "to"),
        ({"type": "smtp", "host": "mail", "to": "a@x.org", "from": "nobody"}, "from"),
        ({"type": "smtp", "host": "mail", "to": "a@x.org", "port": 0}, "port"),
        ({"type": "smtp", "host": "mail", "to": "a@x.org", "port": "25"}, "port"),
        ({"type": "smtp", "host": "mail", "to": "a@x.org", "security": "ssl"}, "security"),
        ({"type": "smtp", "host": "ma il", "to": "a@x.org"}, "host"),
        ({"type": "carrier-pigeon"}, "type"),
        ({}, "type"),
        ({"type": ["webhook"]}, "type"),
    ],
)
def test_invalid_channels(channel, key):
    assert f"notify.channels.0.{key}" in errors_of(raw_with(**channels(channel)))


def test_channel_error_index_matches_position():
    errors = errors_of(raw_with(**channels(WEBHOOK, {"type": "webhook", "url": "nope"})))
    assert list(errors) == ["notify.channels.1.url"]


# ------------------------------------------------------------ check_target


def test_check_target_ok_and_leaves_nothing_behind(tmp_path):
    cfg = parse({"target": {"root": str(tmp_path)}})
    assert check_target(cfg) == {}
    assert list(tmp_path.iterdir()) == []


def test_check_target_missing_and_not_a_directory(tmp_path):
    (tmp_path / "file").write_text("x")
    assert "does not exist" in check_target(parse({"target": {"root": str(tmp_path / "nope")}}))["target.root"]
    assert "not a folder" in check_target(parse({"target": {"root": str(tmp_path / "file")}}))["target.root"]


def test_check_target_not_writable(tmp_path, monkeypatch):
    # root in the test container ignores permission bits, so make the write fail directly
    def deny(*a, **kw):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(config.tempfile, "mkstemp", deny)
    result = check_target(parse({"target": {"root": str(tmp_path)}}))
    assert "not writable" in result["target.root"]


def test_check_target_read_only_file_system(tmp_path, monkeypatch):
    def deny(*a, **kw):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(config.tempfile, "mkstemp", deny)
    assert "Read-only" in check_target(parse({"target": {"root": str(tmp_path)}}))["target.root"]


# ------------------------------------------------------------ mask / unmask


def full_raw():
    return raw_with(
        **channels(WEBHOOK, NTFY, SMTP),
        ui={"password_hash": "scrypt:HASHVALUE", "enabled": True},
    )


def test_mask_hides_every_secret_and_the_hash():
    masked = mask(full_raw())
    text = json.dumps(masked)
    for secret in SECRETS + ["HASHVALUE"]:
        assert secret not in text
    assert "password_hash" not in masked["ui"]
    wh, ntfy, smtp = masked["notify"]["channels"]
    assert wh["url"] == f"https://hooks.example.com/{MASK}"
    assert wh["token"] == MASK and ntfy["token"] == MASK and smtp["password"] == MASK
    # Not secret, still shown
    assert ntfy["url"] == "https://ntfy.example.org" and ntfy["topic"] == "cards"
    assert smtp["host"] == "mail.example.com" and smtp["username"] == "me"


def test_mask_does_not_change_its_input_and_keeps_empty_values_empty():
    raw = full_raw()
    before = copy.deepcopy(raw)
    mask(raw)
    assert raw == before
    masked = mask(raw_with())
    assert masked["notify"]["channels"][0]["url"] == "" and masked["notify"]["channels"][0]["token"] == ""
    assert masked["notify"]["channels"][2]["password"] == ""


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://user:pw@hooks.example.com:8443/a/b?token=zzz#frag", f"https://hooks.example.com:8443/{MASK}"),
        ("http://[::1]:9000/x", f"http://[::1]:9000/{MASK}"),
        ("https://HOOKS.example.com", f"https://hooks.example.com/{MASK}"),
        ("garbage", MASK),
        ("https://", MASK),
    ],
)
def test_webhook_url_is_cut_after_the_host(url, expected):
    raw = raw_with(**channels({"type": "webhook", "url": url}))
    masked = mask(raw)["notify"]["channels"][0]["url"]
    assert masked == expected
    for leak in ("zzz", "user", "pw@", "frag", "/a/b"):
        assert leak not in masked


def test_ntfy_url_loses_credentials_but_keeps_the_server():
    raw = raw_with(**channels({"type": "ntfy", "url": "https://bob:pass@ntfy.example.org:8080/base", "topic": "t"}))
    masked = mask(raw)["notify"]["channels"][0]["url"]
    assert masked == "https://ntfy.example.org:8080/base"


def test_mask_survives_junk_input():
    junk = {"notify": {"channels": [None, 5, {"type": ["x"]}, {"type": "smtp", "password": 12345}]}, "ui": None}
    masked = mask(junk)
    assert masked["notify"]["channels"][3]["password"] == MASK


def test_unmask_restores_secrets_from_the_masks():
    old = full_raw()
    submitted = mask(old)
    result = unmask(submitted, old)
    assert result["notify"]["channels"] == old["notify"]["channels"]
    assert result["ui"]["password_hash"] == "scrypt:HASHVALUE"
    assert parse(result) == parse(old)


def test_unmask_keeps_values_the_user_changed():
    old = full_raw()
    submitted = mask(old)
    submitted["notify"]["channels"][0]["token"] = "new-token"
    submitted["notify"]["channels"][2]["port"] = 25
    result = unmask(submitted, old)
    wh, _, smtp = result["notify"]["channels"]
    assert wh["token"] == "new-token"
    assert wh["url"] == WEBHOOK["url"]
    assert smtp["port"] == 25 and smtp["password"] == "hunter2-pass"


def test_unmask_lets_the_user_clear_a_secret():
    old = full_raw()
    submitted = mask(old)
    submitted["notify"]["channels"][0]["token"] = ""
    submitted["notify"]["channels"][2]["password"] = ""
    wh, _, smtp = unmask(submitted, old)["notify"]["channels"]
    assert wh["token"] == "" and smtp["password"] == ""


def test_unmask_takes_a_full_new_url():
    old = full_raw()
    submitted = mask(old)
    submitted["notify"]["channels"][0]["url"] = "https://other.example.net/hook/999"
    wh = unmask(submitted, old)["notify"]["channels"][0]
    assert wh["url"] == "https://other.example.net/hook/999"
    # Different host: the old token must not follow
    assert wh["token"] == MASK
    assert "notify.channels.0.token" in errors_of(wh_config(wh))


def wh_config(channel):
    return raw_with(**channels(channel))


def test_secret_is_not_restored_when_the_host_changes():
    old = full_raw()
    submitted = mask(old)
    submitted["notify"]["channels"][2]["host"] = "evil.example.net"
    smtp = unmask(submitted, old)["notify"]["channels"][2]
    assert smtp["password"] == MASK
    assert "hunter2-pass" not in json.dumps(unmask(submitted, old))


def test_host_comparison_ignores_case_but_not_port():
    old = full_raw()
    submitted = mask(old)
    submitted["notify"]["channels"][2]["host"] = "MAIL.Example.com"
    assert unmask(submitted, old)["notify"]["channels"][2]["password"] == "hunter2-pass"
    submitted = mask(old)
    submitted["notify"]["channels"][1]["url"] = "https://ntfy.example.org:9999"
    assert unmask(submitted, old)["notify"]["channels"][1]["token"] == MASK


def test_secret_is_not_restored_when_the_type_changes():
    old = full_raw()
    submitted = mask(old)
    # The webhook becomes an ntfy channel on the same host with the masked token
    submitted["notify"]["channels"][0] = {
        "type": "ntfy", "url": "https://hooks.example.com", "topic": "x", "token": MASK,
    }  # fmt: skip
    result = unmask(submitted, old)
    assert result["notify"]["channels"][0]["token"] == MASK
    assert "tok-123" not in json.dumps(result)


def test_secret_does_not_move_to_another_host_by_reordering_channels():
    other = {"type": "webhook", "url": "https://other.example.net/h", "token": "other-token"}
    old = raw_with(**channels(WEBHOOK, other))
    submitted = mask(old)
    submitted["notify"]["channels"].reverse()
    result = unmask(submitted, old)
    first, second = result["notify"]["channels"]
    assert first["url"] == other["url"] and first["token"] == "other-token"
    assert second["url"] == WEBHOOK["url"] and second["token"] == "tok-123"


def test_two_channels_on_one_host_each_keep_their_own_token_by_position():
    a = {"type": "webhook", "url": "https://h.example.com/a", "token": "token-a"}
    b = {"type": "webhook", "url": "https://h.example.com/b", "token": "token-b"}
    old = raw_with(**channels(a, b))
    result = unmask(mask(old), old)
    assert result["notify"]["channels"] == [a, b]


def test_deleting_a_channel_does_not_shift_secrets_onto_the_next_one():
    other = {"type": "webhook", "url": "https://other.example.net/h", "token": "other-token"}
    old = raw_with(**channels(WEBHOOK, other))
    submitted = mask(old)
    del submitted["notify"]["channels"][0]
    (remaining,) = unmask(submitted, old)["notify"]["channels"]
    assert remaining["token"] == "other-token" and remaining["url"] == other["url"]


def test_mask_gives_every_channel_the_place_it_has_in_the_stored_list():
    masked = mask(full_raw())
    assert [ch["ref"].split(".")[0] for ch in masked["notify"]["channels"]] == ["0", "1", "2"]
    assert "SECRET" not in json.dumps(masked["notify"]) and masked == mask(full_raw())
    assert "ref" not in json.dumps(unmask(masked, full_raw()))  # never saved


def test_removing_a_channel_does_not_give_the_rest_the_secret_of_the_removed_one():
    # Both webhooks show the same mask, https://h.example.com/********
    a = {"type": "webhook", "url": "https://h.example.com/hooks/AAA", "token": "token-a"}
    b = {"type": "webhook", "url": "https://h.example.com/hooks/BBB", "token": "token-b"}
    old = raw_with(**channels(a, b))
    submitted = mask(old)
    assert submitted["notify"]["channels"][0]["url"] == submitted["notify"]["channels"][1]["url"]
    del submitted["notify"]["channels"][0]
    (remaining,) = unmask(submitted, old)["notify"]["channels"]
    assert remaining == b


def test_removing_an_ntfy_channel_keeps_the_token_of_the_one_that_stays():
    a = {"type": "ntfy", "url": "https://ntfy.example.org", "topic": "a", "token": "tok-a"}
    b = {"type": "ntfy", "url": "https://ntfy.example.org", "topic": "b", "token": "tok-b"}
    old = raw_with(**channels(a, b))
    submitted = mask(old)
    del submitted["notify"]["channels"][0]
    (remaining,) = unmask(submitted, old)["notify"]["channels"]
    assert remaining["topic"] == "b" and remaining["token"] == "tok-b"


def test_a_ref_to_a_channel_of_another_host_restores_nothing():
    a = {"type": "webhook", "url": "https://h.example.com/hooks/AAA", "token": "token-a"}
    old = raw_with(**channels(a))
    submitted = mask(old)
    submitted["notify"]["channels"][0]["url"] = "https://elsewhere.example.net/********"
    result = unmask(submitted, old)
    assert result["notify"]["channels"][0]["url"] == "https://elsewhere.example.net/********"
    assert result["notify"]["channels"][0]["token"] == MASK
    assert "token-a" not in json.dumps(result)


def test_without_a_ref_an_ambiguous_mask_has_to_be_entered_again():
    a = {"type": "webhook", "url": "https://h.example.com/hooks/AAA", "token": "token-a"}
    b = {"type": "webhook", "url": "https://h.example.com/hooks/BBB", "token": "token-b"}
    old = raw_with(**channels(a, b))
    submitted = mask(old)
    for ch in submitted["notify"]["channels"]:
        del ch["ref"]
    with pytest.raises(ConfigError) as info:
        unmask(submitted, old)
    assert set(info.value.errors) == {
        "notify.channels.0.url", "notify.channels.0.token", "notify.channels.1.url", "notify.channels.1.token",
    }
    # With one candidate there is nothing to guess.
    only = raw_with(**channels(a))
    plain = mask(only)
    del plain["notify"]["channels"][0]["ref"]
    assert unmask(plain, only)["notify"]["channels"] == [a]


def test_a_stale_ref_does_not_hand_over_the_secret_of_another_channel():
    # Page loaded with [A, B]; meanwhile the stored list became [B, D]. Position 0 is now B.
    def ntfy(topic, token):
        return {"type": "ntfy", "url": "https://ntfy.example.org", "topic": topic, "token": token}

    a, b, d = ntfy("a", "SECRET-A"), ntfy("b", "SECRET-B"), ntfy("d", "SECRET-D")
    submitted = mask(raw_with(**channels(a, b)))
    stored_now = raw_with(**channels(b, d))
    with pytest.raises(ConfigError) as info:
        unmask(submitted, stored_now)
    assert "token" in " ".join(info.value.errors)


def test_a_stale_ref_between_webhooks_of_one_host_is_refused():
    a = {"type": "webhook", "url": "https://h.example.com/hooks/AAA", "token": "token-a"}
    b = {"type": "webhook", "url": "https://h.example.com/hooks/BBB", "token": "token-b"}
    d = {"type": "webhook", "url": "https://h.example.com/hooks/DDD", "token": "token-d"}
    submitted = mask(raw_with(**channels(a, b)))
    with pytest.raises(ConfigError):
        unmask(submitted, raw_with(**channels(b, d)))


def test_new_channel_with_a_mask_value_gets_nothing():
    old = raw_with()
    submitted = raw_with(**channels({"type": "webhook", "url": "https://x.example.com/********", "token": MASK}))
    result = unmask(submitted, old)
    errors = errors_of(result)
    assert "notify.channels.0.url" in errors and "notify.channels.0.token" in errors


def test_masked_values_are_never_saved():
    for channel in (
        {"type": "webhook", "url": f"https://x.example.com/{MASK}"},
        {"type": "webhook", "token": MASK},
        {"type": "smtp", "password": MASK},
        {"type": "ntfy", "token": MASK},
    ):
        assert errors_of(raw_with(**channels(channel)))


def test_password_hash_always_comes_from_the_old_config():
    old = full_raw()
    submitted = mask(old)
    assert unmask(submitted, old)["ui"]["password_hash"] == "scrypt:HASHVALUE"
    submitted["ui"]["password_hash"] = "scrypt:ATTACKER"
    assert unmask(submitted, old)["ui"]["password_hash"] == "scrypt:HASHVALUE"
    del submitted["ui"]
    assert unmask(submitted, old)["ui"]["password_hash"] == "scrypt:HASHVALUE"
    # and a hash cannot be planted when none is set
    planted = raw_with(ui={"password_hash": "scrypt:ATTACKER"})
    assert unmask(planted, raw_with())["ui"].get("password_hash") is None


@pytest.mark.parametrize("owner", ["5000000000:1", "1:4294967295", "4294967295", "99999999999999999999"])
def test_owner_beyond_the_id_range_is_refused(owner):
    assert "target.owner" in errors_of(raw_with(target={"owner": owner}))


def test_owner_at_the_top_of_the_id_range_is_accepted():
    assert parse(raw_with(target={"owner": "4294967294:4294967294"})).target.owner == "4294967294:4294967294"


def test_unmask_does_not_change_its_inputs_and_survives_junk():
    old, new = full_raw(), mask(full_raw())
    old_copy, new_copy = copy.deepcopy(old), copy.deepcopy(new)
    unmask(new, old)
    assert old == old_copy and new == new_copy
    assert unmask({"notify": {"channels": [1, None, {"type": {}}]}, "ui": 5}, {"notify": 3})["ui"] == 5


# ------------------------------------------------------------ ConfigStore


@pytest.fixture
def store(tmp_path):
    return ConfigStore(tmp_path / "data" / "config.yaml")


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_load_creates_the_file_with_defaults_and_mode_600(store):
    cfg = store.load()
    assert cfg == parse({})
    assert mode(store.path) == 0o600
    assert yaml.safe_load(store.path.read_text()) == DEFAULTS
    assert store.error is None and store.current is cfg


def test_load_keeps_an_existing_file_untouched(store):
    store.path.parent.mkdir()
    text = "# my comment\ntarget:\n  root: /mnt/x\n"
    store.path.write_text(text)
    assert store.load().target.root == "/mnt/x"
    assert store.path.read_text() == text


def test_load_tightens_a_world_readable_file(store):
    store.path.parent.mkdir()
    store.path.write_text("ui:\n  password_hash: x\n")
    os.chmod(store.path, 0o644)
    store.load()
    assert mode(store.path) == 0o600


@pytest.mark.parametrize(
    "content",
    ["target: [unclosed", "", "   \n", "- a\n- b\n", "target:\n  root: relative\n", "schema: 2\n", "\xff\xfe"],
)
def test_load_of_an_invalid_file_raises_and_leaves_it_alone(store, content):
    store.path.parent.mkdir()
    store.path.write_bytes(content.encode("latin-1"))
    with pytest.raises(ConfigError):
        store.load()
    assert store.path.read_bytes() == content.encode("latin-1")
    assert store.error


def test_raw_is_a_full_independent_copy(store):
    store.load()
    raw = store.raw()
    assert raw == DEFAULTS
    raw["target"]["root"] = "/changed"
    assert store.raw()["target"]["root"] == "/target"


def test_save_writes_atomically_with_mode_600_and_applies(store, tmp_path):
    store.load()
    raw = store.raw()
    raw["target"]["root"] = "/mnt/new"
    raw["notify"]["channels"][0] = dict(WEBHOOK)
    cfg = store.save(raw)
    assert cfg.target.root == "/mnt/new" and store.current is cfg
    assert mode(store.path) == 0o600
    assert yaml.safe_load(store.path.read_text())["notify"]["channels"][0]["token"] == "tok-123"
    assert [p.name for p in store.path.parent.iterdir()] == ["config.yaml"]
    assert ConfigStore(store.path).load() == cfg


def test_save_of_invalid_config_changes_nothing(store):
    store.load()
    before = store.path.read_bytes()
    raw = store.raw()
    raw["queue"]["parallel"] = 0
    with pytest.raises(ConfigError) as info:
        store.save(raw)
    assert "queue.parallel" in info.value.errors
    assert store.path.read_bytes() == before
    assert store.current.queue.parallel == 1
    assert [p.name for p in store.path.parent.iterdir()] == ["config.yaml"]


def test_failed_write_keeps_old_file_and_cleans_up(store, monkeypatch):
    store.load()
    before = store.path.read_bytes()
    raw = store.raw()
    raw["queue"]["parallel"] = 3

    def boom(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config.os, "replace", boom)
    with pytest.raises(OSError):
        store.save(raw)
    assert store.path.read_bytes() == before
    assert store.current.queue.parallel == 1
    assert [p.name for p in store.path.parent.iterdir()] == ["config.yaml"]


def test_temp_file_is_never_world_readable_while_written(store, monkeypatch):
    store.load()
    seen = []
    real = config.os.replace

    def spy(src, dst):
        seen.append(mode(src))
        return real(src, dst)

    monkeypatch.setattr(config.os, "replace", spy)
    raw = store.raw()
    raw["ui"]["password_hash"] = "x"
    store.save(raw)
    assert seen == [0o600]


def test_save_unicode_survives(store):
    store.load()
    raw = store.raw()
    raw["target"]["template"] = "{date}_{label}_Kärtchen_{seq}"
    store.save(raw)
    assert ConfigStore(store.path).load().target.template.endswith("Kärtchen_{seq}")


def test_poll_picks_up_a_hand_edit(store):
    store.load()
    assert store.poll() is False
    store.path.write_text("target:\n  root: /mnt/hand\nqueue:\n  parallel: 2\n")
    assert store.poll() is True
    assert store.current.target.root == "/mnt/hand" and store.current.queue.parallel == 2
    assert store.poll() is False


def test_poll_ignores_a_file_that_changes_while_it_is_read(store, monkeypatch):
    good = store.load()
    store.path.write_text("queue:\n  parallel: 3\n")
    real = config._signature
    calls = []

    def unstable(st):
        calls.append(1)
        sig = real(st)
        return sig if len(calls) != 3 else (sig[0] + 1, *sig[1:])  # the check after reading

    monkeypatch.setattr(config, "_signature", unstable)
    assert store.poll() is False
    assert store.current is good and store.error is None
    monkeypatch.undo()
    assert store.poll() is True and store.current.queue.parallel == 3


def test_poll_after_our_own_save_reports_no_change(store):
    store.load()
    raw = store.raw()
    raw["queue"]["parallel"] = 2
    store.save(raw)
    assert store.poll() is False


def test_touching_the_file_without_changing_it_is_not_a_change(store):
    store.load()
    text = store.path.read_text()
    store.path.write_text(text + "\n")
    assert store.poll() is False and store.error is None


def test_broken_hand_edit_keeps_the_last_good_config(store):
    good = store.load()
    store.path.write_text("target: [oops")
    assert store.poll() is False
    assert store.current is good
    assert store.error and "YAML" in store.error and "oops" not in store.error
    # the same broken file is not parsed again and the error stays
    assert store.poll() is False and store.error
    # raw() and save() keep working from the last good state
    assert store.raw() == DEFAULTS


def test_invalid_values_in_a_hand_edit_keep_the_last_good_config(store):
    good = store.load()
    store.path.write_text("queue:\n  parallel: 0\ntarget:\n  template: '{bogus}'\n")
    assert store.poll() is False
    assert store.current is good
    assert "queue.parallel" in store.error and "target.template" in store.error


def test_error_texts_never_contain_file_content(store):
    store.load()
    store.path.write_text("notify:\n  channels:\n    - type: smtp\n      password: topsecretpassword\n      oops: [\n")
    store.poll()
    assert "topsecretpassword" not in store.error
    store.path.write_text("notify:\n  channels:\n    - type: smtp\n      password: topsecretpassword\n      bogus: 1\n")
    store.poll()
    assert "topsecretpassword" not in store.error


def test_truncated_file_is_not_taken_as_defaults(store):
    raw = store.raw() if store.load() else None
    raw["ui"]["password_hash"] = "scrypt:keepme"
    store.save(raw)
    store.path.write_text("")
    assert store.poll() is False
    assert store.current.ui.password_hash == "scrypt:keepme"
    assert "empty" in store.error


def test_error_clears_when_the_file_is_fixed(store):
    store.load()
    store.path.write_text("queue: [")
    store.poll()
    assert store.error
    store.path.write_text("queue:\n  parallel: 4\n")
    assert store.poll() is True
    assert store.error is None and store.current.queue.parallel == 4


def test_error_clears_when_the_file_is_fixed_back_to_the_same_config(store):
    store.load()
    original = store.path.read_text()
    store.path.write_text("queue: [")
    store.poll()
    store.path.write_text(original + "# fixed\n")
    assert store.poll() is False
    assert store.error is None


def test_deleted_file_keeps_the_last_good_config(store):
    store.load()
    store.path.unlink()
    assert store.poll() is False
    assert store.error and store.current.target.root == "/target"
    store.path.write_text("queue:\n  parallel: 5\n")
    assert store.poll() is True and store.error is None


def test_poll_tightens_permissions_of_a_hand_edited_file(store):
    store.load()
    store.path.write_text("queue:\n  parallel: 2\n")
    os.chmod(store.path, 0o666)
    store.poll()
    assert mode(store.path) == 0o600


def test_update_is_a_locked_read_modify_write(store):
    store.load()

    def add(n):
        def edit(raw):
            raw["source"]["allow"].append({"serial": f"S{n}"})

        store.update(edit)

    threads = [threading.Thread(target=add, args=(i,)) for i in range(25)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    serials = {r.serial for r in store.current.source.allow}
    assert serials == {None} | {f"S{i}" for i in range(25)}
    assert len(store.current.source.allow) == 2 + 25
    assert len(ConfigStore(store.path).load().source.allow) == 27


def test_update_sees_a_hand_edit_made_since_the_last_poll(store):
    store.load()
    store.path.write_text("target:\n  root: /mnt/hand\n")

    def edit(raw):
        raw["queue"]["parallel"] = 3

    cfg = store.update(edit)
    assert cfg.target.root == "/mnt/hand" and cfg.queue.parallel == 3


def test_update_may_return_a_new_dict_and_a_failing_edit_changes_nothing(store):
    store.load()
    before = store.path.read_bytes()

    def bad(raw):
        raw["queue"]["parallel"] = 0

    with pytest.raises(ConfigError):
        store.update(bad)

    def boom(raw):
        raise RuntimeError

    with pytest.raises(RuntimeError):
        store.update(boom)
    assert store.path.read_bytes() == before

    def replace(raw):
        return {**raw, "log_level": "debug"}

    assert store.update(replace).log_level == "debug"


def test_password_change_through_update_survives_a_settings_save(store):
    store.load()
    store.update(lambda raw: raw["ui"].update(password_hash="scrypt:one"))
    submitted = mask(store.raw())
    submitted["queue"]["parallel"] = 2
    store.save(unmask(submitted, store.raw()))
    assert store.current.ui.password_hash == "scrypt:one" and store.current.queue.parallel == 2


def test_concurrent_save_poll_and_reads_never_fail(store):
    store.load()
    failures = []
    stop = threading.Event()

    def writer(n):
        try:
            for i in range(20):
                store.update(lambda raw: raw["queue"].update(parallel=1 + (i + n) % 4))
        except Exception as e:
            failures.append(e)

    def reader():
        try:
            while not stop.is_set():
                assert 1 <= store.current.queue.parallel <= 4
                store.raw()
                store.poll()
        except Exception as e:
            failures.append(e)

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()
    assert failures == []
    assert store.error is None
    assert ConfigStore(store.path).load() == store.current


def test_migration_upgrades_the_file_on_load(store, monkeypatch):
    def v1_to_v2(raw):
        raw["log_level"] = {"warn": "warning"}.get(raw["log_level"], raw["log_level"])
        return raw

    monkeypatch.setattr(config, "SCHEMA", 2)
    monkeypatch.setattr(config, "MIGRATIONS", {1: v1_to_v2})
    store.path.parent.mkdir()
    store.path.write_text("schema: 1\nlog_level: warn\n")
    cfg = store.load()
    assert cfg.log_level == "warning" and cfg.schema == 2
    on_disk = yaml.safe_load(store.path.read_text())
    assert on_disk["schema"] == 2 and on_disk["log_level"] == "warning"


def test_file_without_schema_is_read_as_the_current_version(store):
    store.path.parent.mkdir()
    store.path.write_text("queue:\n  parallel: 2\n")
    assert store.load().schema == config.SCHEMA


def test_file_from_a_newer_version_is_refused_not_downgraded(store):
    store.path.parent.mkdir()
    store.path.write_text("schema: 99\n")
    with pytest.raises(ConfigError):
        store.load()
    assert store.path.read_text() == "schema: 99\n"


def _ntfy(topic, token):
    return {"type": "ntfy", "url": "https://ntfy.example.org", "topic": topic, "token": token}


def _hook(name, token):
    return {"type": "webhook", "url": f"https://h.example.com/hooks/{name}", "token": token}


@pytest.mark.parametrize("make", [_ntfy, _hook])
def test_a_removed_channel_never_gives_its_secret_to_the_remaining_one(make):
    a, b = make("a", "SA"), make("b", "SB")
    submitted = mask(raw_with(**channels(a, b)))  # tab 1 holds [A, B]
    with pytest.raises(ConfigError) as info:
        unmask(submitted, raw_with(**channels(b)))  # tab 2 removed A
    assert any(path.startswith("notify.channels.0.") for path in info.value.errors)


@pytest.mark.parametrize("make", [_ntfy, _hook])
def test_a_replaced_channel_never_gives_its_secret_to_the_new_one(make):
    a, b, d = make("a", "SA"), make("b", "SB"), make("d", "SD")
    submitted = mask(raw_with(**channels(a)))
    with pytest.raises(ConfigError):
        unmask(submitted, raw_with(**channels(d)))
    # A channel that is still stored keeps its secret even after a reorder.
    submitted = mask(raw_with(**channels(a, b)))
    result = unmask(submitted, raw_with(**channels(b, a)))["notify"]["channels"]
    assert [ch["token"] for ch in result] == ["SA", "SB"]


def test_refs_survive_a_restart_when_the_key_comes_from_the_session_key():
    from ingest import config as config_module

    old_key = config_module._REF_KEY
    try:
        config_module.set_ref_key(b"k" * 32)
        masked = mask(raw_with(**channels(_ntfy("a", "SA"))))
        config_module.set_ref_key(b"k" * 32)  # a new process with the same session.key
        assert unmask(masked, raw_with(**channels(_ntfy("a", "SA"))))["notify"]["channels"][0]["token"] == "SA"
    finally:
        config_module._REF_KEY = old_key


def test_current_does_not_wait_for_a_save_that_waits_for_the_disk(store):
    """Every request and the watcher read `current`; a save holds the lock while it fsyncs."""
    store.load()
    holding, release = threading.Event(), threading.Event()

    def hold():
        with store._lock:
            holding.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert holding.wait(5)
    try:
        got = []
        reader = threading.Thread(target=lambda: got.append((store.current, store.raw(), store.error)), daemon=True)
        reader.start()
        reader.join(2)
        assert not reader.is_alive(), "current waited for the lock"
        assert got[0][0].target.template
    finally:
        release.set()
        holder.join(5)


def test_clearing_the_url_of_a_channel_keeps_its_saved_token():
    # "Without a URL this channel is inactive": that is how a person turns a channel off.
    old = raw_with(**channels(NTFY))
    submitted = mask(old)
    submitted["notify"]["channels"][0]["url"] = ""
    merged = unmask(submitted, old)
    channel = merged["notify"]["channels"][0]
    assert channel["url"] == "" and channel["token"] == "tk_ntfy"
    parse(merged)  # accepted


def test_clearing_the_host_of_an_smtp_channel_keeps_its_saved_password():
    old = raw_with(**channels(SMTP))
    submitted = mask(old)
    submitted["notify"]["channels"][0]["host"] = ""
    merged = unmask(submitted, old)
    assert merged["notify"]["channels"][0]["password"] == "hunter2-pass"
    parse(merged)


def test_an_inactive_channel_gives_its_secret_to_no_other_place():
    old = raw_with(**channels(NTFY))
    submitted = mask(old)
    submitted["notify"]["channels"][0]["url"] = ""
    inactive = unmask(submitted, old)
    # Later the person types a new address and leaves the masked token: the saved token must not follow.
    submitted = mask(inactive)
    submitted["notify"]["channels"][0]["url"] = "https://other.example.net"
    assert unmask(submitted, inactive)["notify"]["channels"][0]["token"] == MASK
    # Without a ref, nothing is guessed either.
    bare = mask(old)
    bare["notify"]["channels"][0]["url"] = ""
    del bare["notify"]["channels"][0]["ref"]
    assert unmask(bare, old)["notify"]["channels"][0]["token"] == MASK
