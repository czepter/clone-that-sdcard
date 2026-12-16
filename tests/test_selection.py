import os
import struct
from pathlib import Path

import pytest

import ingest.selection as selection
from ingest.config import DEFAULTS
from ingest.models import SourceFile
from ingest.selection import detect_camera, display_path, fingerprint, scan

INCLUDE = DEFAULTS["source"]["include"]
EXCLUDE = DEFAULTS["source"]["exclude"]


def put(root: Path, rel: str, data: bytes = b"x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def names(result) -> list[str]:
    return [f.path for f in result.files]


@pytest.fixture
def card(tmp_path):
    root = tmp_path / "card"
    root.mkdir()
    return root


def test_default_excludes_hide_dotfiles_at_every_depth(card):
    put(card, "keep.txt")
    put(card, ".top_hidden")
    put(card, "DCIM/100/IMG_1.JPG")
    put(card, "DCIM/100/.hidden")
    put(card, "DCIM/.thumbs/t.jpg")
    result = scan(card, [], INCLUDE, EXCLUDE)
    assert names(result) == ["DCIM/100/IMG_1.JPG", "keep.txt"]
    assert result.excluded == 3  # two hidden files and one pruned directory


def test_hidden_directories_are_pruned_not_walked(card, monkeypatch):
    put(card, ".Trashes/501/gone.dat")
    put(card, "System Volume Information/WPSettings.dat")
    put(card, "$RECYCLE.BIN/x")
    put(card, "ok.txt")
    real = os.scandir
    opened = []

    def spy(path):
        opened.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", spy)
    result = scan(card, [], INCLUDE, EXCLUDE)
    assert names(result) == ["ok.txt"]
    assert opened == [str(card)]


def test_unreadable_excluded_directory_does_not_stop_the_scan(card, monkeypatch):
    put(card, "System Volume Information/x")
    put(card, "a.txt")
    real = os.scandir

    def fail(path):
        if "System Volume" in str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", fail)
    assert names(scan(card, [], INCLUDE, EXCLUDE)) == ["a.txt"]


def test_unreadable_directory_raises_instead_of_being_skipped(card, monkeypatch):
    put(card, "DCIM/100/a.jpg")
    put(card, "DCIM/101/b.jpg")
    real = os.scandir

    def fail(path):
        if str(path).endswith("101"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", fail)
    with pytest.raises(OSError):
        scan(card, [], INCLUDE, EXCLUDE)


def test_unreadable_file_metadata_raises(card, monkeypatch):
    put(card, "a.txt")

    class Entry:
        name = "a.txt"

        def is_dir(self, follow_symlinks=True):
            return False

        def is_symlink(self):
            return False

        def is_file(self, follow_symlinks=True):
            return True

        def stat(self, follow_symlinks=True):
            raise OSError(5, "Input/output error")

    class Scan(list):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(os, "scandir", lambda p: Scan([Entry()]))
    with pytest.raises(OSError):
        scan(card, [], INCLUDE, EXCLUDE)


def test_globs_ignore_case(card):
    put(card, "DCIM/100CANON/IMG_0001.JPG")
    put(card, "DCIM/100CANON/IMG_0001.CR3")
    put(card, "MISC/readme.txt")
    result = scan(card, [], ["dcim/**/*.jpg"], [])
    assert names(result) == ["DCIM/100CANON/IMG_0001.JPG"]
    assert result.excluded == 2


def test_exclude_wins_over_include(card):
    put(card, "a.jpg")
    put(card, "b.tmp")
    assert names(scan(card, [], ["**/*"], ["**/*.TMP"])) == ["a.jpg"]


def test_empty_include_selects_everything(card):
    put(card, "a")
    put(card, "d/b")
    assert names(scan(card, [], [], [])) == ["a", "d/b"]


def test_star_does_not_cross_directories_and_double_star_matches_zero_dirs(card):
    put(card, "top.jpg")
    put(card, "a/mid.jpg")
    put(card, "a/b/deep.jpg")
    assert names(scan(card, [], ["*.jpg"], [])) == ["top.jpg"]
    assert names(scan(card, [], ["**/*.jpg"], [])) == ["a/b/deep.jpg", "a/mid.jpg", "top.jpg"]
    assert names(scan(card, [], ["a/**/*.jpg"], [])) == ["a/b/deep.jpg", "a/mid.jpg"]
    assert names(scan(card, [], ["a/*/*.jpg"], [])) == ["a/b/deep.jpg"]


def test_trailing_double_star_needs_something_inside(card):
    put(card, "docs")  # a file called like the folder pattern
    put(card, "other/x")
    assert names(scan(card, [], ["**/*"], ["docs/**"])) == ["docs", "other/x"]


def test_question_mark_and_classes(card):
    for n in ("IMG_1.JPG", "IMG_2.JPG", "IMG_10.JPG"):
        put(card, n)
    assert names(scan(card, [], ["IMG_?.JPG"], [])) == ["IMG_1.JPG", "IMG_2.JPG"]
    assert names(scan(card, [], ["IMG_[!1].JPG"], [])) == ["IMG_2.JPG"]


def test_leading_and_trailing_slashes_in_patterns_are_ignored(card):
    put(card, "DCIM/a.jpg")
    put(card, "other/b.jpg")
    assert names(scan(card, [], ["/DCIM/**"], [])) == ["DCIM/a.jpg"]
    assert names(scan(card, [], ["**/*"], ["other/"])) == ["DCIM/a.jpg"]


def test_special_characters_in_names_are_not_patterns(card):
    put(card, "a+b (1).txt")
    put(card, "a.b")
    assert names(scan(card, [], ["a+b (1).txt"], [])) == ["a+b (1).txt"]
    assert names(scan(card, [], ["a.b"], [])) == ["a.b"]


def test_symlinks_and_special_files_are_warned_about_and_not_followed(card, tmp_path):
    outside = tmp_path / "outside"
    put(outside, "secret.txt", b"secret")
    put(card, "real.txt")
    os.symlink(outside, card / "linked_dir")
    os.symlink(outside / "secret.txt", card / "linked_file")
    os.symlink("/nonexistent", card / "dangling")
    os.mkfifo(card / "pipe")
    result = scan(card, [], INCLUDE, EXCLUDE)
    assert names(result) == ["real.txt"]
    text = "\n".join(result.warnings)
    for name in ("linked_dir", "linked_file", "dangling", "pipe"):
        assert name in text
    assert len(result.warnings) == 4


def test_excluded_symlinks_are_not_warned_about(card):
    os.symlink("/etc", card / ".hidden_link")
    result = scan(card, [], INCLUDE, EXCLUDE)
    assert result.files == [] and result.warnings == [] and result.excluded == 1


def test_warning_list_is_capped(card):
    for i in range(selection.MAX_WARNINGS + 30):
        os.symlink("/etc", card / f"l{i:03d}")
    result = scan(card, [], INCLUDE, EXCLUDE)
    assert len(result.warnings) == selection.MAX_WARNINGS + 1
    assert result.warnings[-1] == "30 more entries were skipped."


def test_subfolders(card):
    put(card, "DCIM/a.jpg")
    put(card, "DCIM/100/b.jpg")
    put(card, "PRIVATE/c.mp4")
    put(card, "d.txt")
    result = scan(card, ["DCIM"], INCLUDE, EXCLUDE)
    assert names(result) == ["DCIM/100/b.jpg", "DCIM/a.jpg"]
    assert result.total_bytes == 2
    assert result.excluded == 0  # files outside the subfolder are not looked at


def test_overlapping_and_repeated_subfolders_are_scanned_once(card):
    put(card, "DCIM/100/b.jpg")
    os.symlink("/etc", card / "DCIM" / "link")
    result = scan(card, ["DCIM", "DCIM/100", "DCIM/", "./DCIM"], INCLUDE, EXCLUDE)
    assert names(result) == ["DCIM/100/b.jpg"]
    assert len(result.warnings) == 1


def test_missing_subfolder_is_a_warning_and_others_still_scan(card):
    put(card, "DCIM/a.jpg")
    put(card, "plain_file")
    result = scan(card, ["NOPE", "plain_file", "DCIM"], INCLUDE, EXCLUDE)
    assert names(result) == ["DCIM/a.jpg"]
    assert len(result.warnings) == 2
    assert "NOPE" in result.warnings[0] and "not a folder" in result.warnings[1]


@pytest.mark.parametrize("sub", ["..", "../x", "a/../..", "/etc", "/"])
def test_subfolder_may_not_leave_the_mount(card, sub):
    put(card.parent, "x/y")
    with pytest.raises(ValueError):
        scan(card, [sub], INCLUDE, EXCLUDE)


def test_subfolder_through_a_symlink_may_not_leave_the_mount(card, tmp_path):
    put(tmp_path / "outside", "secret")
    os.symlink(tmp_path / "outside", card / "DCIM")
    with pytest.raises(ValueError):
        scan(card, ["DCIM"], INCLUDE, EXCLUDE)


def test_empty_selection_is_an_empty_result_not_an_error(card):
    result = scan(card, [], INCLUDE, EXCLUDE)
    assert (result.files, result.total_bytes, result.excluded) == ([], 0, 0)


def test_order_is_deterministic_and_by_bytes(card):
    for n in ("b", "a/z", "a.txt", "A", "a/b", "é"):
        put(card, n)
    first = names(scan(card, [], INCLUDE, EXCLUDE))
    assert first == sorted(first, key=os.fsencode)
    assert names(scan(card, [], INCLUDE, EXCLUDE)) == first


def test_size_and_mtime_come_from_the_file(card):
    path = put(card, "a.bin", b"12345")
    os.utime(path, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    (f,) = scan(card, [], INCLUDE, EXCLUDE).files
    assert (f.size, f.mtime_ns) == (5, 1_700_000_000_123_456_789)


def test_names_that_are_not_utf8_survive_and_display_with_replacement(card):
    raw = os.fsencode(card) + b"/DCIM/bad\xff\xfe.jpg"
    os.makedirs(os.path.dirname(raw), exist_ok=True)
    with open(raw, "wb") as fh:
        fh.write(b"x")
    result = scan(card, [], INCLUDE, EXCLUDE)
    (f,) = result.files
    assert os.fsencode(f.path) == b"DCIM/bad\xff\xfe.jpg"
    assert (card / f.path).read_bytes() == b"x"
    assert display_path(f.path) == "DCIM/bad��.jpg"
    display_path(f.path).encode("utf-8")
    assert fingerprint(result.files) == fingerprint(result.files)


def test_warnings_about_undecodable_names_are_printable_text(card):
    raw = os.fsencode(card) + b"/bad\xff"
    os.symlink("/etc", raw)
    (warning,) = scan(card, [], INCLUDE, EXCLUDE).warnings
    warning.encode("utf-8")
    assert "�" in warning


def files(*specs):
    return [SourceFile(p, s, m) for p, s, m in specs]


def test_fingerprint_ignores_order():
    a = files(("a", 1, 10), ("b", 2, 20))
    assert fingerprint(a) == fingerprint(list(reversed(a)))
    assert len(fingerprint(a)) == 64


@pytest.mark.parametrize(
    "other",
    [
        [("a", 1, 10), ("b", 2, 21)],
        [("a", 1, 10), ("b", 3, 20)],
        [("a", 1, 10), ("c", 2, 20)],
        [("a", 1, 10)],
        [("a", 1, 10), ("b", 2, 20), ("c", 0, 0)],
    ],
)
def test_fingerprint_changes_with_any_difference(other):
    assert fingerprint(files(("a", 1, 10), ("b", 2, 20))) != fingerprint(files(*other))


def test_fingerprint_fields_cannot_run_together():
    assert fingerprint(files(("a", 11, 2))) != fingerprint(files(("a", 1, 12)))
    assert fingerprint(files(("a1", 1, 2))) != fingerprint(files(("a", 11, 2)))


def jpeg_with_model(model: bytes) -> bytes:
    tiff = b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 1)
    tiff += struct.pack("<HHII", 0x0110, 2, len(model) + 1, 26) + struct.pack("<I", 0) + model + b"\0"
    app1 = b"Exif\0\0" + tiff
    return b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xd9"


def test_detect_camera_reads_the_exif_model(card):
    put(card, "DCIM/a.JPG", jpeg_with_model(b"Canon EOS R5"))
    assert detect_camera(card, scan(card, [], INCLUDE, EXCLUDE).files) == "Canon EOS R5"


def test_detect_camera_skips_images_without_exif(card):
    put(card, "DCIM/a.jpg", b"\xff\xd8\xff\xd9")
    put(card, "DCIM/b.jpg", jpeg_with_model(b"ILCE-7M4"))
    put(card, "DCIM/c.txt", b"not an image")
    assert detect_camera(card, scan(card, [], INCLUDE, EXCLUDE).files) == "ILCE-7M4"


def test_detect_camera_looks_at_a_few_files_only(card):
    for i in range(selection.CAMERA_PROBE_FILES):
        put(card, f"a{i}.jpg", b"\xff\xd8\xff\xd9")
    put(card, "z.jpg", jpeg_with_model(b"Never read"))
    assert detect_camera(card, scan(card, [], INCLUDE, EXCLUDE).files) is None


@pytest.mark.parametrize("data", [b"", b"\xff\xd8", b"\xff\xd8\xff\xe1\x00\x08Exif\0\0II", os.urandom(300)])
def test_detect_camera_never_raises_on_broken_files(card, data):
    put(card, "a.jpg", data)
    assert detect_camera(card, scan(card, [], INCLUDE, EXCLUDE).files) is None


def test_detect_camera_with_vanished_file_and_no_files(card):
    assert detect_camera(card, []) is None
    assert detect_camera(card, [SourceFile("gone.jpg", 1, 1)]) is None
