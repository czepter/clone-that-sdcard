"""Shared fixtures.

The web interface is built from ui/ by the Dockerfile and is not in the source tree. Tests that
serve it get a small stand-in folder, so the unit tests need no build and no node.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def fake_ui(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("ui")
    (root / "assets").mkdir()
    (root / "index.html").write_text('<!doctype html><html lang="en"><title>Card ingest</title><script type="module" src="/assets/index-abc123.js"></script></html>')
    (root / "assets" / "index-abc123.js").write_text("export {}\n")
    (root / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    return root


@pytest.fixture(autouse=True)
def served_ui(fake_ui: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Points the service, also as a child process, at the stand-in interface."""
    monkeypatch.setenv("INGEST_STATIC", str(fake_ui))
    return fake_ui
