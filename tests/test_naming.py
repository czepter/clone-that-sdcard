from datetime import datetime

import pytest

from ingest.naming import PLACEHOLDERS, pick_name, render, sanitize, validate_template

WHEN = datetime(2026, 12, 16, 9, 5, 7)
VALUES = dict(when=WHEN, label="EOS_R5", serial="123", camera="Canon EOS R5")


@pytest.mark.parametrize(
    "template",
    ["{date}_{label}_{seq}", "{camera}/{date}/{label}", "plain", "a/b/{seq}", "{date}-{time}-{serial}"],
)
def test_valid_templates(template):
    assert validate_template(template) is None


@pytest.mark.parametrize(
    "template, fragment",
    [
        ("", "empty"),
        ("   ", "empty"),
        ("/", "relative"),
        ("/abs/{label}", "relative"),
        ("{nope}", "Unknown placeholder"),
        ("{date:%Y}", "Unknown placeholder"),
        ("{}", "Unknown placeholder"),
        ("{label", "unbalanced"),
        ("label}", "unbalanced"),
        ("{{label}}", "unbalanced"),
        ("../{label}", ".."),
        ("a/../b", ".."),
        ("a/./b", "'.'"),
        (".hidden/{label}", "dot"),
        (".incomplete", "dot"),
        ("a\x00b", "unprintable"),
        ("a\nb", "unprintable"),
    ],
)
def test_invalid_templates(template, fragment):
    error = validate_template(template)
    assert error is not None and fragment in error


def test_dot_allowed_later_in_the_path():
    assert validate_template("{label}/.x") is None


def test_validate_rejects_non_strings():
    assert validate_template(None) is not None


def test_every_placeholder_is_accepted():
    for name in PLACEHOLDERS:
        assert validate_template("{" + name + "}") is None


@pytest.mark.parametrize(
    "value, expected",
    [
        ("EOS_R5", "EOS_R5"),
        ("a/b", "a_b"),
        ("..", "unknown"),
        (".hidden", "hidden"),
        ("..\\..", "\\.."),
        ("  padded  ", "padded"),
        ("", "unknown"),
        (None, "unknown"),
        ("   ", "unknown"),
        ("tab\there", "tab_here"),
        ("nul\x00byte", "nul_byte"),
        ("line\nbreak", "line_break"),
        ("\x7f", "_"),
        ("Kärtchen", "Kärtchen"),
    ],
)
def test_sanitize(value, expected):
    assert sanitize(value) == expected


def test_sanitize_truncates_to_80_characters_without_trailing_space():
    out = sanitize("x" * 79 + " " + "y" * 50)
    assert out == "x" * 79
    assert len(sanitize("é" * 200)) == 80


def test_sanitize_replaces_undecodable_bytes_so_the_name_stays_encodable():
    value = b"CARD\xff".decode("utf-8", "surrogateescape")
    out = sanitize(value)
    assert out == "CARD_"
    out.encode("utf-8")


def test_sanitize_result_never_contains_separators_or_leading_dots():
    for nasty in ["/../x", "../..", "a/../../b", "./.", "....", "/"]:
        out = sanitize(nasty)
        assert "/" not in out and not out.startswith(".") and out


def test_render_all_placeholders():
    name = render("{date}_{time}_{label}_{serial}_{camera}_{seq}", "%Y-%m-%d", seq=7, **VALUES)
    assert name == "2026-12-16_090507_EOS_R5_123_Canon EOS R5_007"


def test_seq_has_at_least_three_digits_and_grows():
    assert render("{seq}", "%Y", seq=1, **VALUES) == "001"
    assert render("{seq}", "%Y", seq=1234, **VALUES) == "1234"


def test_render_subfolders_and_empty_components():
    assert render("{camera}//{date}/{label}/", "%Y%m%d", seq=1, **VALUES) == "Canon EOS R5/20261216/EOS_R5"


def test_values_cannot_add_path_components():
    name = render("{label}/{seq}", "%Y", seq=1, **{**VALUES, "label": "../../etc"})
    assert name == "_.._etc/001"
    assert ".." not in name.split("/")


def test_date_format_with_slash_stays_one_component():
    assert render("{date}", "%Y/%m/%d", seq=1, **VALUES) == "2026_12_16"


def test_missing_values_become_unknown():
    name = render("{label}_{serial}_{camera}", "%Y", seq=1, when=WHEN, label=None, serial="", camera=None)
    assert name == "unknown_unknown_unknown"


def test_components_stay_within_255_bytes_and_keep_the_sequence():
    long = "ä" * 80  # 160 bytes each
    name = render("{label}_{camera}_{serial}_{seq}", "%Y", seq=42, when=WHEN, label=long, camera=long, serial=long)
    assert len(name.encode()) <= 255
    assert name.endswith("_042")
    name.encode()  # valid UTF-8, not cut inside a character


def test_literal_overlong_component_is_cut_on_a_character_boundary():
    name = render("é" * 200, "%Y", seq=1, **VALUES)
    assert len(name.encode()) <= 255
    name.encode()


def test_pick_name_takes_lowest_free_sequence():
    taken = {"2026-12-16_EOS_R5_001", "2026-12-16_EOS_R5_002", "2026-12-16_EOS_R5_004"}
    name = pick_name("{date}_{label}_{seq}", "%Y-%m-%d", exists=taken.__contains__, **VALUES)
    assert name == "2026-12-16_EOS_R5_003"


def test_pick_name_free_first_try():
    assert pick_name("{label}_{seq}", "%Y", exists=lambda n: False, **VALUES) == "EOS_R5_001"


def test_pick_name_without_seq_appends_suffix():
    taken = {"EOS_R5", "EOS_R5_2"}
    assert pick_name("{label}", "%Y", exists=taken.__contains__, **VALUES) == "EOS_R5_3"
    assert pick_name("{label}", "%Y", exists=lambda n: False, **VALUES) == "EOS_R5"


def test_pick_name_suffix_goes_on_the_last_component_and_fits():
    label = "x" * 80
    base = render("a/{label}{label}{label}", "%Y", seq=1, **{**VALUES, "label": label})
    assert len(base.split("/")[1].encode()) == 240
    values = {**VALUES, "label": "é" * 80}
    first = pick_name("a/{label}{label}", "%Y", exists=lambda n: False, **values)
    assert len(first.split("/")[1].encode()) <= 255
    second = pick_name("a/{label}{label}", "%Y", exists={first}.__contains__, **values)
    assert second != first and second.startswith("a/") and second.endswith("_2")
    assert len(second.split("/")[1].encode()) <= 255


def test_pick_name_passes_the_relative_path_to_exists():
    seen = []
    pick_name("{camera}/{seq}", "%Y", exists=lambda n: seen.append(n) or len(seen) < 3, **VALUES)
    assert seen == ["Canon EOS R5/001", "Canon EOS R5/002", "Canon EOS R5/003"]


def test_pick_name_gives_up_instead_of_looping_forever(monkeypatch):
    import ingest.naming as naming

    monkeypatch.setattr(naming, "MAX_SEQ", 5)
    with pytest.raises(RuntimeError):
        pick_name("{seq}", "%Y", exists=lambda n: True, **VALUES)
    with pytest.raises(RuntimeError):
        pick_name("{label}", "%Y", exists=lambda n: True, **VALUES)
