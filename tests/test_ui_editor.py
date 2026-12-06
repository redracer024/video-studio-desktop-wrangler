"""Editor page behaviour: split, undo/redo, transitions, plans, thumbnails and preview rendering."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from videostudio import db, importer  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def ui_state(qapp, tmp_path, synthetic_batch):
    conn = db.open_database(tmp_path / "editor.sqlite3")
    project = db.get_or_create_project(conn, "Alpha")
    root = db.add_root(conn, project["id"], synthetic_batch["root"])
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root["id"])
    state = AppState(conn=conn, db_path=tmp_path / "editor.sqlite3")
    state.set_project(project["id"])
    yield state
    conn.close()


def pump(app, seconds: float = 0.2) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def pump_until(app, predicate, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.fixture()
def editor(qapp, ui_state):
    from videostudio.ui.editor_page import EditorPage

    page = EditorPage(ui_state)
    yield page
    page.close()
    page.deleteLater()


def add_clip(page, ui_state) -> str:
    from videostudio import library

    rows = library.query(ui_state.conn, ui_state.filter(limit=1))
    assert rows, "the synthetic batch should provide clips"
    asset_id = rows[0]["id"]
    page.add_asset(asset_id)
    page.plan.segments[-1].out_s = 4.0
    page._rebuild_timeline()
    return asset_id


def test_split_then_undo_and_redo(editor, ui_state):
    add_clip(editor, ui_state)
    editor.timeline.setCurrentRow(0)
    QApplication.instance().processEvents()

    editor.split_selected()
    assert len(editor.plan.segments) == 2, "split must produce two segments"
    first, second = editor.plan.segments
    assert abs(first.in_s - 0.0) < 1e-6
    assert abs((second.out_s or 4.0) - 4.0) < 1e-6
    assert abs(first.out_s - second.in_s) < 1e-6
    assert editor.undo_button.isEnabled()

    editor.undo()
    assert len(editor.plan.segments) == 1
    assert editor.redo_button.isEnabled()
    editor.redo()
    assert len(editor.plan.segments) == 2


def test_split_is_refused_for_a_very_short_clip(editor, ui_state):
    add_clip(editor, ui_state)
    segment = editor.plan.segments[0]
    segment.out_s = 0.06
    editor._rebuild_timeline()
    editor.timeline.setCurrentRow(0)
    editor.split_selected()
    assert len(editor.plan.segments) == 1


def test_transition_choice_is_stored_and_labelled(editor, ui_state):
    add_clip(editor, ui_state)
    editor.timeline.setCurrentRow(0)
    editor.transition_combo.setCurrentIndex(editor.transition_combo.findData("fade"))
    editor.transition_spin.setValue(0.7)
    assert editor.plan.segments[0].transition == "fade"
    assert abs(editor.plan.segments[0].transition_duration_s - 0.7) < 1e-6
    assert "fade" in editor.timeline.item(0).text()
    editor.transition_combo.setCurrentIndex(editor.transition_combo.findData("none"))
    assert "fade" not in editor.timeline.item(0).text()


def test_trim_is_undoable(editor, ui_state):
    add_clip(editor, ui_state)
    editor.timeline.setCurrentRow(0)
    editor.in_spin.setValue(1.0)
    assert abs(editor.plan.segments[0].in_s - 1.0) < 1e-6
    editor.undo()
    assert abs(editor.plan.segments[0].in_s - 0.0) < 1e-6


def test_save_and_reopen_a_named_plan(editor, ui_state, monkeypatch):
    add_clip(editor, ui_state)
    editor.name_edit.setText("Drawbridge cut")
    editor.save_plan()
    plan_id = editor.plan_id
    assert plan_id

    editor.reset()
    assert editor.plan.segments == []

    from videostudio.ui.editor_page import PlanDialog

    monkeypatch.setattr(PlanDialog, "exec", lambda self: QDialog.Accepted)
    assert editor.open_plan() is True
    assert editor.plan_id == plan_id
    assert editor.plan.name == "Drawbridge cut"
    assert len(editor.plan.segments) == 1
    assert editor.timeline.count() == 1


def test_fades_are_saved_with_the_plan(editor, ui_state, monkeypatch):
    add_clip(editor, ui_state)
    editor.fade_in_spin.setValue(0.8)
    editor.fade_out_spin.setValue(1.2)
    editor.save_plan()
    editor.reset()
    assert editor.plan.fade_in_s == 0.0
    editor.undo()  # reset() snapshots, so undo brings the fades back
    assert abs(editor.plan.fade_in_s - 0.8) < 1e-6
    assert abs(editor.plan.fade_out_s - 1.2) < 1e-6


def test_timeline_gets_poster_thumbnails(qapp, editor, ui_state):
    add_clip(editor, ui_state)
    ready = pump_until(qapp, lambda: not editor.timeline.item(0).icon().isNull(), timeout=30)
    assert ready, "the timeline row should carry a poster frame"


# ---------------------------------------------------------------------------------------------
# transition library and timeline integration
# ---------------------------------------------------------------------------------------------
def add_clips(page, ui_state, count: int) -> None:
    from videostudio import library

    rows = library.query(ui_state.conn, ui_state.filter(limit=count))
    for row in rows[:count]:
        page.add_asset(row["id"])
        page.plan.segments[-1].out_s = 2.0
    page._rebuild_timeline()


@pytest.fixture()
def browser(qapp):
    from videostudio import transitions
    from videostudio.ui.transition_browser import TransitionBrowser

    # A clean preference file: favourites and presets are user state, not test state.
    transitions.save_prefs(transitions.Prefs())
    dialog = TransitionBrowser(None, cut_count=2, auto_preview=False)
    yield dialog
    dialog.close()
    dialog.deleteLater()
    transitions.save_prefs(transitions.Prefs())


def token_row(dialog, token: str) -> int:
    from videostudio.ui.transition_browser import TOKEN_ROLE

    for row in range(dialog.grid.count()):
        if dialog.grid.item(row).data(TOKEN_ROLE) == token:
            return row
    raise AssertionError(f"{token} is not in the list")


def test_browser_lists_every_category_and_searches(browser):
    from videostudio import transitions

    # "All transitions" plus one row per populated category.
    assert browser.categories.count() == len(transitions.categories()) + 1
    # directional effects are listed once per direction, so the grid is larger than the catalogue
    assert browser.grid.count() == len(browser._rows())
    assert browser.grid.count() > len(transitions.TRANSITIONS) > 50

    browser.search.setText("flip")
    assert 0 < browser.grid.count() < len(transitions.TRANSITIONS)
    labels = " ".join(browser.grid.item(row).text().lower() for row in range(browser.grid.count()))
    assert "flip" in labels

    browser.search.setText("")
    assert browser.select_category("three_d")
    assert browser.grid.count() >= 5
    for row in range(browser.grid.count()):
        data = browser.grid.item(row).data(__import__("PySide6.QtCore", fromlist=["Qt"]).Qt.UserRole + 1)
        key = str(data).partition(":")[0]
        assert transitions.get(key).category == "three_d"


def test_browser_applies_the_chosen_transition(browser):
    from videostudio import transitions

    browser._select_token("wipe:up")
    browser._set_direction("up")
    browser.duration.setValue(0.65)
    browser._accept(apply_all=False)
    boundary = browser.boundary()
    assert boundary is not None
    assert boundary.key == "wipe"
    assert boundary.direction == "up"
    assert abs(boundary.duration - 0.65) < 1e-6
    assert not browser.apply_to_all()


def test_browser_can_apply_to_all_cuts(browser):
    browser._select_token("zoom_burst")
    browser._accept(apply_all=True)
    assert browser.apply_to_all() is True


def test_browser_remove_yields_a_hard_cut(browser):
    browser._select_token("wipe:left")
    browser.remove_transition()
    boundary = browser.boundary()
    assert boundary is not None and boundary.is_cut


def test_browser_favourites_persist(browser):
    from videostudio import transitions

    browser._select_token("glitch")
    browser.toggle_favorite()
    assert transitions.load_prefs().is_favorite("glitch")
    assert browser.favorite_button.text().startswith("\u2605")
    # favourites sort to the top of the list
    assert browser.grid.item(0).text().startswith("\u2605")
    browser.toggle_favorite()
    assert not transitions.load_prefs().is_favorite("glitch")


def test_browser_saves_and_deletes_presets(browser, monkeypatch):
    from videostudio import transitions
    from videostudio.ui import transition_browser

    browser._select_token("slide:right")
    browser._set_direction("right")
    browser.duration.setValue(0.55)
    monkeypatch.setattr(
        transition_browser.QInputDialog, "getText", lambda *a, **k: ("Punchy slide", True)
    )
    browser.save_preset()
    assert browser.presets.count() == 1
    stored = transitions.load_prefs().presets
    assert stored and stored[0].name == "Punchy slide"
    assert (stored[0].key, stored[0].direction) == ("slide", "right")
    assert abs(stored[0].duration - 0.55) < 1e-6

    browser.delete_preset()
    assert browser.presets.count() == 0
    assert transitions.load_prefs().presets == []


def test_browser_randomize_stays_inside_the_category(browser):
    from videostudio import transitions

    assert browser.select_category("cinematic")
    for _ in range(5):
        browser.randomize()
        entry = browser._current_entry()
        assert entry is not None and entry.category == "cinematic"
        assert entry.engine != "cut"


def test_apply_to_all_cuts_is_a_single_undo_step(qapp, editor, ui_state):
    from videostudio import transitions

    add_clips(editor, ui_state, 3)
    assert len(editor.plan.segments) == 3
    boundary = transitions.boundary_for("cube_turn", 0.6, "right")
    editor.apply_transition(boundary, 1, apply_all=True)
    assert [s.transition for s in editor.plan.segments] == ["cube_turn"] * 3
    assert all(s.transition_direction == "right" for s in editor.plan.segments)
    assert abs(editor.plan.total_duration() - (6.0 - 2 * 0.6)) < 1e-6

    editor.undo()
    assert [s.transition for s in editor.plan.segments] == ["none"] * 3
    editor.redo()
    assert [s.transition for s in editor.plan.segments] == ["cube_turn"] * 3


def test_removing_a_transition_is_undoable(qapp, editor, ui_state):
    add_clips(editor, ui_state, 2)
    editor.timeline.setCurrentRow(1)
    editor.transition_combo.setCurrentIndex(editor.transition_combo.findData("whip"))
    assert editor.plan.segments[1].transition == "whip"
    assert "Whip" in editor.timeline.item(1).text()

    editor.remove_transition(1)
    assert editor.plan.segments[1].transition == "none"
    assert "Whip" not in editor.timeline.item(1).text()
    editor.undo()
    assert editor.plan.segments[1].transition == "whip"


def test_opening_the_browser_from_the_editor_stores_the_choice(qapp, editor, ui_state, monkeypatch):
    from videostudio import transitions
    from videostudio.ui.transition_browser import TransitionBrowser

    add_clips(editor, ui_state, 2)
    editor.timeline.setCurrentRow(1)

    def fake_exec(self):
        self._chosen = transitions.boundary_for("page_flip", 0.7, "down")
        self._apply_all = False
        return QDialog.Accepted

    monkeypatch.setattr(TransitionBrowser, "exec", fake_exec)
    assert editor.open_transition_browser(False) is True
    segment = editor.plan.segments[1]
    assert segment.transition == "page_flip"
    assert segment.transition_direction == "down"
    assert abs(segment.transition_duration_s - 0.7) < 1e-6


def test_browser_preview_worker_renders_the_shared_graph(qapp, tmp_path):
    """The dialog's preview comes from the same builder the renderer uses, not a mock-up."""
    from videostudio import transitions
    from videostudio.ui.transition_browser import PreviewWorker

    ready: list[tuple[str, str]] = []
    failures: list[tuple[str, str]] = []
    worker = PreviewWorker("whip-left-0.40", "whip", "left", 0.4)
    worker.ready.connect(lambda token, path: ready.append((token, path)))
    worker.failed.connect(lambda token, message: failures.append((token, message)))
    worker.run()
    assert failures == []
    assert ready and ready[0][0] == "whip-left-0.40"
    produced = Path(ready[0][1])
    assert produced.is_file() and produced.stat().st_size > 5_000
    assert media_duration(produced) > 0.5


def media_duration(path: Path) -> float:
    from videostudio import media

    return float(media.probe(path).duration_s or 0.0)


def test_preview_assembly_renders_and_plays(qapp, editor, ui_state):
    clip_id = add_clip(editor, ui_state)
    assert clip_id
    editor.preset_combo.setCurrentIndex(editor.preset_combo.findData("vertical_720"))
    editor.normalize_box.setChecked(False)
    editor._settings_changed()
    editor.start_preview()
    assert pump_until(qapp, lambda: editor.preview_worker is None, timeout=180), editor.log.toPlainText()
    preview = Path(editor._preview_path)
    assert preview.is_file() and preview.stat().st_size > 5_000, editor.log.toPlainText()
    assert "Assembled preview" in editor.preview_status.text()
    # the catalogue must not record previews as renders
    rows = editor.state.conn.execute("SELECT COUNT(*) AS n FROM render").fetchone()
    assert rows["n"] == 0
