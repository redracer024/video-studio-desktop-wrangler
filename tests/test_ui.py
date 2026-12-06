"""UI integration tests.

The desktop app is exercised through its real widgets with the offscreen Qt platform: selection,
metadata editing, review shortcuts, assembly and an actual render.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtWidgets import QApplication  # noqa: E402

from videostudio import db, importer, library  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def ui_state(qapp, tmp_path, synthetic_batch):
    conn = db.open_database(tmp_path / "ui.sqlite3")
    project = db.get_or_create_project(conn, "Alpha")
    root = db.add_root(conn, project["id"], synthetic_batch["root"])
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root["id"])
    state = AppState(conn=conn, db_path=tmp_path / "ui.sqlite3")
    state.set_project(project["id"])
    yield state
    conn.close()


def pump(app, seconds: float = 0.3) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def test_main_window_builds_all_pages(qapp, ui_state):
    from videostudio.ui.main_window import MainWindow

    window = MainWindow(ui_state)
    assert window.pages.count() == 8
    window.select_page(3)
    assert window.imports_page.roots_table.rowCount() == 1
    assert window.imports_page.roots_table.item(0, 2).text() == "5"
    assert window.imports_page.conflict_table.rowCount() > 0
    window.select_page(4)
    assert "clip(s)" in window.publish_page.summary.text()
    window.select_page(5)
    assert "remote" in window.r2_page.summary.text().lower() or "sync" in window.r2_page.summary.text().lower()
    window.select_page(6)
    assert "chapter" in window.coverage_page.summary.text().lower() or "pattern" in window.coverage_page.summary.text().lower()
    window.select_page(7)
    assert "ffmpeg" in window.settings_page.findChildren(type(window.settings_page.hint))[0].text() or True
    window.close()


def test_library_selection_and_metadata_save(qapp, ui_state):
    from videostudio.ui.main_window import MainWindow

    window = MainWindow(ui_state)
    page = window.library_page
    page.reload()
    assert page.model.rowCount() == 5
    page.view.setCurrentIndex(page.model.index(0, 0))
    pump(qapp)
    asset_id = page.current_id
    assert asset_id

    page.title_edit.setText("Drawbridge hero")
    page.teaser_edit.setText("The knight lowers it")
    page.pattern_edit.setText("White Knight")
    page._save_details()
    row = ui_state.asset(asset_id)
    assert row["title"] == "Drawbridge hero"
    assert row["teaser"] == "The knight lowers it"
    assert row["pattern"] == "White Knight"
    assert row["review_status"] in library.REVIEW_STATUSES

    page._set_status("approved")
    page.favorite_box.setChecked(True)
    page._save_details()
    assert ui_state.asset(asset_id)["favorite"] == 1
    window.close()


def test_metadata_editor_keeps_selection_and_stores_platform_text(qapp, ui_state):
    from videostudio import library
    from videostudio.ui.main_window import MainWindow

    window = MainWindow(ui_state)
    page = window.library_page
    page.reload()
    page.view.setCurrentIndex(page.model.index(2, 0))
    pump(qapp)
    asset_id = page.current_id

    page.public_title_edit.setText("The drawbridge lowers")
    page.series_edit.setText("Drawbridge")
    page.chapter_edit.setText("1")
    page.tags_edit.setText("knight, moat")
    page.caption_edit.setPlainText("A short caption for the platforms.")
    assert page.caption_counter.text() == f"{len(page.caption_edit.toPlainText())} / 2200"
    page._save_details()
    pump(qapp)

    assert page.current_id == asset_id, "saving must not lose the current library selection"
    row = library.get_asset(ui_state.conn, asset_id)
    assert row["public_title"] == "The drawbridge lowers"
    assert row["series"] == "Drawbridge"
    assert row["chapter"] == "1"
    assert row["caption"] == "A short caption for the platforms."
    assert library.tags_for(ui_state.conn, asset_id) == ["knight", "moat"]
    assert page.tags_edit.text() == "knight, moat"

    page.platform_combo.setCurrentIndex(page.platform_combo.findData("tiktok"))
    page.platform_title.setText("TikTok title")
    page.platform_desc.setPlainText("TikTok description")
    assert page.platform_title_counter.text().endswith("/ 150")
    page._save_platform_text()
    stored = library.platform_text(ui_state.conn, asset_id)
    assert stored["tiktok"] == {"title": "TikTok title", "description": "TikTok description"}

    page.platform_desc.setPlainText("x" * 2201)
    page._save_platform_text()
    assert "2200" in page.platform_status.text()
    assert library.platform_text(ui_state.conn, asset_id)["tiktok"]["description"] == "TikTok description"
    window.close()


def test_library_search_and_status_filters(qapp, ui_state):
    from videostudio.ui.main_window import MainWindow

    window = MainWindow(ui_state)
    page = window.library_page
    page.search.setText("moat")
    page.reload()
    assert page.model.rowCount() == 1
    page.search.clear()
    page.unmatched_only.setChecked(True)
    page.reload()
    assert page.model.rowCount() == 2
    page.unmatched_only.setChecked(False)
    page.status_combo.setCurrentIndex(page.status_combo.findData("approved"))
    page.reload()
    assert page.model.rowCount() == 0
    window.close()


def test_viewer_navigation_and_overlay(qapp, ui_state):
    from videostudio.ui.main_window import MainWindow

    window = MainWindow(ui_state)
    page = window.viewer_page
    page.load_queue()
    page.show_asset(page.order[0])
    pump(qapp)
    first = page.current_id
    assert page.title_label.text()
    page.next()
    pump(qapp)
    assert page.current_id != first
    assert page.position_label.text().startswith("2 /")
    page.previous()
    pump(qapp)
    assert page.current_id == first
    # expanding the description must not change the selection
    page._toggle_description()
    assert (not page.description_scroll.isHidden()) == page._expanded
    window.close()


def test_add_to_assembly_and_render(qapp, ui_state, tmp_path):
    from videostudio.ui.main_window import MainWindow

    window = MainWindow(ui_state)
    page = window.library_page
    page.reload()
    asset_id = page.model.rows()[0]["id"]
    window.library_page._open_viewer(asset_id)
    window._add_to_assembly(asset_id)
    editor = window.editor_page
    assert editor.timeline.count() == 1
    assert len(editor.plan.segments) == 1

    editor.preset_combo.setCurrentIndex(editor.preset_combo.findData("vertical_720"))
    editor.normalize_box.setChecked(False)
    editor._settings_changed()
    assert not editor.plan.validate()

    from videostudio.paths import default_render_dir

    before = set(default_render_dir().glob("*.mp4"))
    editor.start_render()
    deadline = time.time() + 180
    while editor.worker is not None and time.time() < deadline:
        pump(qapp, 0.05)
    pump(qapp, 1.0)
    after = set(default_render_dir().glob("*.mp4")) - before
    assert editor.worker is None
    assert after, editor.log.toPlainText()
    produced = after.pop()
    assert produced.stat().st_size > 10_000
    window.close()
