"""Shortcut reference and window/panel layout persistence."""

from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from videostudio import db, importer  # noqa: E402
from videostudio.ui import help as ui_help  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def pump(app, seconds: float = 0.15) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def test_shortcut_reference_names_every_page_and_player_key():
    text = ui_help.shortcuts_text()
    for expected in ("Ctrl+1 … Ctrl+8", "F1", "Ctrl+Z", "Ctrl+Y", "Space", "↑ / ↓", "J / L", "M", "F"):
        assert expected in text, expected
    # Every documented section is present, so the dialog cannot silently lose a page.
    for section in ("Everywhere", "Library", "Viewer", "Editor", "Coverage", "Mouse"):
        assert section in text


def test_shortcuts_dialog_is_read_only(qapp):
    dialog = ui_help.ShortcutsDialog()
    assert dialog.windowTitle() == "Keyboard shortcuts"
    assert dialog.text.isReadOnly()
    assert "Ctrl+E" in dialog.text.toPlainText()
    assert dialog.findChildren(QLabel)
    dialog.close()


def test_missing_or_damaged_layout_is_ignored(tmp_path):
    conn = db.open_database(tmp_path / "layout.sqlite3")
    assert ui_help.load_layout(conn) == {}
    assert ui_help.load_layout(None) == {}
    conn.execute("INSERT INTO app_setting (key, value) VALUES (?, '{not json')", (ui_help.LAYOUT_KEY,))
    conn.commit()
    assert ui_help.load_layout(conn) == {}
    conn.close()


def test_window_size_page_and_panels_survive_a_restart(qapp, tmp_path, synthetic_batch):
    from videostudio.ui.main_window import MainWindow

    path = tmp_path / "layout-ui.sqlite3"
    conn = db.open_database(path)
    project = db.get_or_create_project(conn, "Alpha")
    root = db.add_root(conn, project["id"], synthetic_batch["root"])
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root["id"])
    state = AppState(conn=conn, db_path=path)
    state.set_project(project["id"])

    window = MainWindow(state)
    window.resize(1366, 768)
    window.select_page(2)
    pump(qapp, 0.2)
    library_splitter = window.findChild(type(window.splitters[0]), "Splitter_library_main")
    assert library_splitter is not None, "the Library workspace names its splitter after the page"
    library_splitter.setSizes([760, 420])
    pump(qapp, 0.1)
    expected_sizes = library_splitter.sizes()
    window.close()
    pump(qapp, 0.1)

    # Closing the window owns and closes its connection; a reopened window connects
    # afresh, so verify the layout through a new connection to the same catalogue.
    check = db.open_database(path)
    try:
        saved = ui_help.load_layout(check, project["id"])
    finally:
        check.close()
    assert saved, "closing the window must store the layout in the catalogue"
    assert saved["page"] == 2
    assert "Splitter_library_main" in saved["splitters"]

    reopen_conn = db.open_database(path)
    reopened_state = AppState(conn=reopen_conn, db_path=path)
    reopened_state.set_project(project["id"])
    reopened = MainWindow(reopened_state)
    reopened.resize(1366, 768)
    pump(qapp, 0.2)
    restored = reopened.findChild(type(window.splitters[0]), "Splitter_library_main")
    assert restored is not None
    assert restored.sizes() == expected_sizes
    assert reopened.pages.currentIndex() == 2, "the active page is restored too"
    assert abs(reopened.width() - 1366) <= 2
    reopened.close()
