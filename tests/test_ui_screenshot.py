"""``--screenshot``: headless, requested size, and an assembly worth illustrating.

A desktop session exports ``QT_QPA_PLATFORM=xcb``; the docs run used to inherit it, open a real
window and save every shot at whatever the window manager allowed (all six pages came out
1360x696 for three different requested sizes).
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtWidgets import QApplication  # noqa: E402

from videostudio import db, importer  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def ui_state(qapp, tmp_path, synthetic_batch):
    path = tmp_path / "screenshot.sqlite3"
    conn = db.open_database(path)
    project = db.get_or_create_project(conn, "Alpha")
    root = db.add_root(conn, project["id"], synthetic_batch["root"])
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root["id"])
    state = AppState(conn=conn, db_path=path)
    state.set_project(project["id"])
    yield state
    conn.close()


def pump(app, seconds: float = 0.2) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def png_size(path: Path) -> tuple[int, int]:
    header = path.read_bytes()[:32]
    assert header[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    return struct.unpack(">II", header[16:24])


def test_offscreen_platform_overrides_the_inherited_value(monkeypatch):
    from videostudio.ui import app as ui_app

    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    assert ui_app.use_offscreen_platform() == "offscreen"
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert ui_app.use_offscreen_platform() == "offscreen"


def test_demo_assembly_stages_clips_with_transitions(qapp, ui_state):
    from videostudio import transitions
    from videostudio.ui.app import DEMO_CUTS, seed_demo_assembly
    from videostudio.ui.main_window import MainWindow

    window = MainWindow(ui_state)
    added = seed_demo_assembly(window, ui_state)
    pump(qapp, 0.1)

    assert added >= 2, "the synthetic batch has clips to stage"
    page = window.editor_page
    assert len(page.plan.segments) == added
    assert page.timeline.count() == added
    for index, (key, seconds) in enumerate(DEMO_CUTS, start=1):
        if index >= added:
            break
        segment = page.plan.segments[index]
        assert segment.transition == key
        assert segment.transition_duration_s == pytest.approx(seconds)
        assert transitions.get(segment.transition).engine != "cut"
    # The first clip has nothing before it, so it stays a hard cut.
    assert page.plan.segments[0].transition == "none"
    # A cut carrying a transition is selected, so the trim/transition controls show real values.
    assert page.transition_combo.currentData() == DEMO_CUTS[0][0]
    window.close()


def test_screenshot_is_saved_at_the_requested_size(tmp_path):
    """End-to-end: the documented command, with a hostile inherited platform, writes a PNG."""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "xcb"  # what a KDE session exports
    env["DISPLAY"] = ":0"  # and the display it points at
    target = tmp_path / "shot.png"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "videostudio.ui.app",
            "--db",
            str(tmp_path / "shot.sqlite3"),
            "--screenshot",
            str(target),
            "--screenshot-page",
            "editor",
            "--screenshot-size",
            "1600x900",
            "--screenshot-demo",
        ],
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert target.exists(), result.stderr
    assert png_size(target) == (1600, 900)
    assert "no clips in the catalogue" in result.stdout
