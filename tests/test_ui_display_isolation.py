"""Regression tests: the automated suite must never draw on the developer's desktop.

The reported symptom was test windows flashing over a live GNOME session on ``DISPLAY=:0``.
These tests pin the harness rules that make that impossible:

* Qt is pinned to ``offscreen`` unless the display is provably served by Xvfb/Xephyr.
* The live ``DISPLAY`` is dropped from the environment for headless runs.
* The running suite reports a headless platform name from Qt itself.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from display_isolation import (  # noqa: E402
    HEADLESS_PLATFORMS,
    display_number,
    enforce_isolated_window_system,
    isolated_platform,
    virtual_x_displays,
)

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")


def _fake_proc(tmp_path: Path, command: str) -> Path:
    """A /proc lookalike holding one virtual X server process."""
    root = tmp_path / "proc"
    (root / "4242").mkdir(parents=True)
    argv = [*command.split(), "-screen", "0", "1920x1080x24"]
    (root / "4242" / "cmdline").write_bytes(b"\0".join(part.encode() for part in argv) + b"\0")
    return root


def test_display_number_parses_local_displays_only():
    assert display_number(":99") == "99"
    assert display_number(":99.0") == "99"
    assert display_number(":0") == "0"
    assert display_number("localhost:10.0") is None
    assert display_number("") is None
    assert display_number(None) is None


def test_live_desktop_is_replaced_by_offscreen(tmp_path):
    proc = _fake_proc(tmp_path, "Xvfb :99")
    env = {"DISPLAY": ":0", "QT_QPA_PLATFORM": "xcb"}
    assert isolated_platform(env, proc_root=proc) == "offscreen"
    assert enforce_isolated_window_system(env, proc_root=proc) == "offscreen"
    assert env["QT_QPA_PLATFORM"] == "offscreen"
    assert "DISPLAY" not in env, "the live display handle must be dropped, not just ignored"


def test_allow_display_flag_does_not_unlock_the_desktop(tmp_path):
    """There is no environment variable that can point the suite at :0."""
    proc = _fake_proc(tmp_path, "Xvfb :99")
    env = {"DISPLAY": ":0", "VIDEO_STUDIO_ALLOW_DISPLAY": "1"}
    assert enforce_isolated_window_system(env, proc_root=proc) == "offscreen"
    assert "DISPLAY" not in env


def test_xvfb_display_is_kept_for_x11_tests(tmp_path):
    proc = _fake_proc(tmp_path, "Xvfb :99")
    env = {"DISPLAY": ":99", "QT_QPA_PLATFORM": "xcb"}
    assert virtual_x_displays(proc) == {"99"}
    assert enforce_isolated_window_system(env, proc_root=proc) == "xcb"
    assert env["DISPLAY"] == ":99", "an isolated X server stays available to the test"


def test_offscreen_request_is_always_honoured(tmp_path):
    proc = _fake_proc(tmp_path, "Xvfb :99")
    env = {"DISPLAY": ":99", "QT_QPA_PLATFORM": "offscreen"}
    assert enforce_isolated_window_system(env, proc_root=proc) == "offscreen"


def test_the_running_suite_is_headless():
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication, QWidget

    app = QApplication.instance() or QApplication([])
    platform = QGuiApplication.platformName()
    if platform in HEADLESS_PLATFORMS:
        assert "DISPLAY" not in os.environ
    else:
        number = display_number(os.environ.get("DISPLAY"))
        assert number in virtual_x_displays(), f"Qt is rendering on the live display {platform!r}"
    assert app is not None
    widget = QWidget()
    widget.resize(200, 100)
    widget.show()
    app.processEvents()
    assert widget.isVisible()
    widget.close()
