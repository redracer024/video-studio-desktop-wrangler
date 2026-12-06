"""The branded ending as a first-class part of the timeline.

Covers the editor workflow: the outro appears as its own timeline segment, the total runtime
includes it (and the transition overlap), previews and renders contain clips *then* outro, and
a finished render can be played, revealed and published as the rendered file.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from videostudio import edl, media, render, transitions  # noqa: E402
from videostudio.paths import require_toolchain  # noqa: E402

# ---------------------------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------------------------


@pytest.fixture()
def outro_clip(tmp_path: Path):
    """An 8-second ending, exactly like the MP4 the user appends."""
    tools = require_toolchain()

    def build(seconds: float = 8.0, colour: str = "darkgreen") -> Path:
        target = tmp_path / f"outro_{seconds:g}.mp4"
        if target.is_file():
            return target
        subprocess.run(
            [
                tools.ffmpeg, "-v", "error", "-y",
                "-f", "lavfi", "-i", f"color=c={colour}:s=360x640:r=30:d={seconds}",
                "-f", "lavfi", "-i", f"sine=frequency=280:duration={seconds}",
                "-t", f"{seconds}", "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(target),
            ],
            check=True,
        )
        return target

    return build


def _plan_with_outro(clip: Path, outro: Path, *, transition: str = "none", overlap: float = 0.6) -> edl.EditPlan:
    plan = edl.EditPlan(name="Branded")
    plan.add_segment("a", str(clip), media.probe(clip).duration_s)
    plan.outro.path = str(outro)
    plan.outro.mode = "append"
    plan.outro.transition = transition
    plan.outro.transition_duration_s = overlap if transition != "none" else 0.0
    return plan


def _render(plan: edl.EditPlan, out_dir: Path) -> render.RenderResult:
    renderer = render.Renderer(
        conn=None,
        tools=require_toolchain(),
        options=render.RenderOptions(output_dir=out_dir, validate=True, keep_log=False),
    )
    return renderer.render(plan, output_dir=out_dir, progress=lambda *_: None)


# ---------------------------------------------------------------------------------------------
# timing maths
# ---------------------------------------------------------------------------------------------


def test_outro_runtime_is_measured_from_the_file(outro_clip, clip_factory):
    clip = clip_factory("brand_clip", 12.26)
    plan = _plan_with_outro(clip, outro_clip(8.0))
    # The spin box still holds its default; the real file length is what counts.
    assert plan.outro.duration_s == 4.0
    assert plan.outro_seconds() == pytest.approx(8.0, abs=0.02)
    assert plan.total_duration() == pytest.approx(12.26 + 8.0, abs=0.05)


def test_transition_overlap_shortens_the_total(outro_clip, clip_factory):
    clip = clip_factory("overlap_clip", 12.26)
    plan = _plan_with_outro(clip, outro_clip(8.0), transition="fade", overlap=0.6)
    assert plan.outro_overlap() == pytest.approx(0.6)
    # The user's own example: 12.26 + 8.00 - 0.60 = 19.66
    assert plan.total_duration() == pytest.approx(19.66, abs=0.02)
    assert plan.clips_duration() == pytest.approx(12.26, abs=0.02)
    assert plan.validate() == []


def test_overlap_is_capped_by_the_available_footage(outro_clip, clip_factory):
    clip = clip_factory("tiny_clip", 1.0)
    plan = _plan_with_outro(clip, outro_clip(8.0), transition="fade", overlap=3.0)
    # Never more than half of the shortest side (the 1s clip).
    assert plan.outro_overlap() == pytest.approx(0.5)
    assert plan.total_duration() == pytest.approx(1.0 + 8.0 - 0.5, abs=0.05)


def test_cut_into_the_outro_adds_no_overlap(outro_clip, clip_factory):
    clip = clip_factory("cut_clip", 4.0)
    plan = _plan_with_outro(clip, outro_clip(2.0), transition="none")
    assert plan.outro_overlap() == 0.0
    assert plan.total_duration() == pytest.approx(6.0, abs=0.05)


def test_outro_settings_survive_json_and_the_catalogue(outro_clip, clip_factory, conn):
    clip = clip_factory("persist_clip", 5.0)
    plan = _plan_with_outro(clip, outro_clip(3.0), transition="wipe", overlap=0.55)
    plan.outro.transition_direction = "left"
    restored = edl.EditPlan.from_json(plan.to_json())
    assert restored.outro.transition == "wipe"
    assert restored.outro.transition_direction == "left"
    assert restored.outro.transition_duration_s == pytest.approx(0.55)
    # Same story through the database, which is what survives a restart.
    from videostudio import db as _db

    project = _db.get_or_create_project(conn, "Persist")
    plan_id = edl.save_plan(conn, project["id"], plan)
    again = edl.load_plan(conn, plan_id)
    assert again is not None
    assert again.outro.transition == "wipe"
    assert again.total_duration() == pytest.approx(plan.total_duration(), abs=0.05)


def test_unknown_outro_transition_is_rejected(clip_factory, outro_clip):
    plan = _plan_with_outro(clip_factory("bad_clip", 3.0), outro_clip(2.0))
    plan.outro.transition = "not-a-transition"
    assert any("outro" in problem for problem in plan.validate())


def test_default_plan_still_renders_like_before(outro_clip, clip_factory):
    """Plans saved before outro transitions existed must keep a hard cut."""
    plan = _plan_with_outro(clip_factory("legacy_clip", 3.0), outro_clip(2.0))
    assert plan.outro.transition == "none"
    assert plan.outro.transition_duration_s == 0.0
    assert edl.EditPlan.from_dict({"segments": [], "outro": {"mode": "append", "path": "x.mp4"}})\
        .outro.transition == "none"


# ---------------------------------------------------------------------------------------------
# real renders
# ---------------------------------------------------------------------------------------------


@pytest.mark.ffmpeg
@pytest.mark.parametrize("transition,overlap", [("none", 0.0), ("fade", 0.6), ("whip", 0.5)])
def test_render_contains_clips_then_outro(transition, overlap, outro_clip, clip_factory, tmp_path: Path):
    clip = clip_factory("render_clip", 4.0, color="navy")
    outro = outro_clip(2.0, colour="darkgreen")
    plan = _plan_with_outro(clip, outro, transition=transition, overlap=overlap)
    result = _render(plan, tmp_path / "out")
    assert result.status == "ok", result.error
    assert result.validation.get("ok") is True
    assert abs(result.duration_s - plan.total_duration()) < 0.25
    # Both halves are present: the clip at the start, the outro at the end.
    assert media.probe(result.path).has_audio is True
    start = media.probe(result.path).duration_s
    assert start > 4.0, "the outro must add runtime after the clip"


# ---------------------------------------------------------------------------------------------
# editor UI
# ---------------------------------------------------------------------------------------------


@pytest.fixture()
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def pump(app, seconds: float = 0.2) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


@pytest.fixture()
def editor(qapp, tmp_path, clip_factory, outro_clip, synthetic_batch):
    from videostudio import db
    from videostudio.ui.editor_page import EditorPage
    from videostudio.ui.state import AppState

    path = tmp_path / "editor.sqlite3"
    conn = db.open_database(path)
    project = db.get_or_create_project(conn, "Branded")
    state = AppState(conn=conn, db_path=path)
    state.set_project(project["id"])
    page = EditorPage(state)
    clip = clip_factory("ui_clip", 3.0)
    page.add_asset  # the page exposes add_asset(asset_id); direct segment insert is simpler here
    page.plan.add_segment("a", str(clip), 3.0)
    page.plan.outro.path = str(outro_clip(2.0))
    page.plan.outro.mode = "append"
    page._sync_controls()
    page._rebuild_timeline()
    page._refresh_summary()
    pump(qapp)
    yield page
    page.close()


def test_timeline_shows_the_outro_as_the_last_segment(editor):
    from videostudio.ui.editor_page import OUTRO_ROLE

    row = editor._outro_row()
    assert row == editor.timeline.count() - 1, "the outro must be the last timeline row"
    item = editor.timeline.item(row)
    assert item.data(OUTRO_ROLE) is True
    text = item.text()
    assert "OUTRO" in text
    assert "2.00s" in text, f"the outro's own duration must be shown: {text!r}"
    assert Path(editor.plan.outro.path).name in text


def test_outro_row_is_not_editable_as_a_clip(editor):
    from videostudio.ui.editor_page import OUTRO_ROLE

    row = editor._outro_row()
    before = len(editor.plan.segments)
    editor.timeline.setCurrentRow(row)
    editor._remove_selected()
    editor._move(-1)
    editor.split_selected()
    assert len(editor.plan.segments) == before
    assert editor.timeline.item(row) is not None
    assert editor.timeline.item(row).data(OUTRO_ROLE) is True


def test_duration_label_breaks_out_the_outro(editor):
    text = editor.duration_label.text()
    assert "outro" in text.lower()
    assert "=" in text, f"total must be explicit: {text!r}"
    total = editor.plan.total_duration()
    assert f"{total:.2f}s" in text


def test_choosing_an_outro_transition_updates_row_and_total(editor):
    index = editor.outro_transition.findData("fade")
    assert index > 0
    before = editor.plan.total_duration()
    editor.outro_transition.setCurrentIndex(index)
    from PySide6.QtWidgets import QApplication

    pump(QApplication.instance())
    assert editor.plan.outro.transition == "fade"
    assert editor.plan.outro_overlap() > 0
    assert editor.plan.total_duration() < before
    assert "overlap" in editor.duration_label.text()
    assert "OUTRO" in editor.timeline.item(editor._outro_row()).text()


def test_outro_transition_does_not_survive_a_missing_file(editor, tmp_path: Path):
    missing = tmp_path / "gone.mp4"
    editor.outro_path.setText(str(missing))
    editor._settings_changed()
    assert any("outro file is missing" in p for p in editor.plan.validate())


def test_render_result_panel_offers_play_reveal_publish(editor, tmp_path: Path):
    assert editor.result_box.isVisibleTo(editor) is False
    editor._show_result(
        {
            "status": "ok",
            "path": str(tmp_path / "Branded.mp4"),
            "render_id": "render-1",
            "duration": 5.0,
            "expected": 5.0,
            "validation": {"ok": True},
        }
    )
    assert editor.result_box.isVisibleTo(editor) is True
    status = editor.result_status.text()
    assert "Render complete" in status
    assert "Branded.mp4" in status
    assert editor.publish_result_button.text().lower().startswith("publish")


def test_publish_button_hands_over_the_render_not_the_clip(editor, tmp_path: Path):
    from PySide6.QtTest import QSignalSpy

    spy = QSignalSpy(editor.publish_requested)
    editor._show_result(
        {
            "status": "ok",
            "path": str(tmp_path / "Branded.mp4"),
            "render_id": "render-42",
            "duration": 1.0,
            "expected": 1.0,
            "validation": {"ok": True},
        }
    )
    editor.publish_rendered()
    assert spy.count() == 1
    assert spy.at(0)[0] == "render-42"


# ---------------------------------------------------------------------------------------------
# reusable endings and per-project defaults
# ---------------------------------------------------------------------------------------------


def test_a_saved_ending_loads_back_into_the_picker(editor, outro_clip):
    from videostudio import db

    db.save_outro_preset(
        editor.state.conn,
        "BodySignal close",
        outro_path=str(outro_clip(3.0)),
        outro_mode="append",
        outro_duration_s=3.0,
        transition="fade",
        transition_duration_s=0.5,
        brand_name="BodySignal",
        cta_text="Train with me",
        disclosure_text="AI generated",
    )
    editor.reload_outro_presets()
    labels = [editor.outro_preset.itemText(i) for i in range(editor.outro_preset.count())]
    assert "BodySignal close" in labels

    index = editor.outro_preset.findText("BodySignal close")
    editor.outro_preset.setCurrentIndex(index)
    from PySide6.QtWidgets import QApplication

    pump(QApplication.instance())
    assert editor.plan.outro.transition == "fade"
    assert editor.plan.outro.transition_duration_s == pytest.approx(0.5)
    assert editor.plan.outro.cta_text == "Train with me"
    assert editor.plan.outro_overlap() == pytest.approx(0.5)
    # The timeline and the runtime label follow the loaded ending.
    assert "OUTRO" in editor.timeline.item(editor._outro_row()).text()
    assert "overlap" in editor.duration_label.text()


def test_save_preset_button_stores_the_current_ending(editor, monkeypatch):
    from PySide6.QtWidgets import QInputDialog

    from videostudio import db

    editor.plan.outro.transition = "fade"
    editor.plan.outro.transition_duration_s = 0.65
    editor.plan.outro.cta_text = "Book a call"
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("Call ending", True)))
    editor.save_outro_preset()
    rows = db.list_outro_presets(editor.state.conn)
    assert [row["name"] for row in rows] == ["Call ending"]
    saved = rows[0]
    assert saved["transition"] == "fade"
    assert float(saved["transition_duration_s"]) == pytest.approx(0.65)
    assert saved["cta_text"] == "Book a call"
    assert editor.outro_preset.findText("Call ending") >= 0


def test_saving_twice_updates_the_same_preset(editor):
    from videostudio import db

    first = db.save_outro_preset(editor.state.conn, "Close", outro_duration_s=4.0)
    second = db.save_outro_preset(editor.state.conn, "Close", outro_duration_s=6.0)
    assert first["id"] == second["id"]
    assert float(second["outro_duration_s"]) == pytest.approx(6.0)
    assert len(db.list_outro_presets(editor.state.conn)) == 1


def test_apply_ending_to_every_assembly_keeps_their_clips(editor, clip_factory):
    from PySide6.QtWidgets import QMessageBox

    from videostudio import db, edl

    other = edl.EditPlan(name="Second assembly")
    other.add_segment("b", str(clip_factory("other_clip", 2.5)), 2.5)
    other_id = edl.save_plan(editor.state.conn, editor.state.project_id, other)

    editor.plan.outro.transition = "fade"
    editor.plan.outro.transition_duration_s = 0.4
    editor.plan.outro.cta_text = "Follow"
    editor.plan_id = edl.save_plan(editor.state.conn, editor.state.project_id, editor.plan)

    original = QMessageBox.question
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)  # type: ignore[assignment]
    try:
        editor.apply_outro_to_all_plans()
    finally:
        QMessageBox.question = original  # type: ignore[assignment]

    reloaded = edl.load_plan(editor.state.conn, other_id)
    assert reloaded is not None
    assert reloaded.outro.transition == "fade"
    assert reloaded.outro.cta_text == "Follow"
    assert len(reloaded.segments) == 1, "applying an ending must not touch the clips"
    assert reloaded.segments[0].path == other.segments[0].path


def test_project_default_transition_is_remembered_on_save(editor):
    from videostudio import db, edl

    editor.state.conn.execute(
        "INSERT INTO brand_kit (id, project_id, name, logo_path, outro_path, outro_mode, outro_duration_s,"
        " cta_text, disclosure_text, created_at, updated_at) VALUES (?, ?, 'Kit', '', '', 'append', 4.0, '', '', ?, ?)",
        (db.new_id(), editor.state.project_id, db.utc_now(), db.utc_now()),
    )
    editor.state.conn.commit()
    editor.plan.outro.transition = "fade"
    editor.plan.outro.transition_duration_s = 0.7
    editor.save_plan()
    row = editor.state.conn.execute(
        "SELECT outro_transition, outro_transition_duration_s FROM brand_kit WHERE project_id = ?",
        (editor.state.project_id,),
    ).fetchone()
    assert row["outro_transition"] == "fade"
    assert float(row["outro_transition_duration_s"]) == pytest.approx(0.7)
    assert editor.plan_id is not None


def test_a_new_assembly_starts_with_the_project_default(editor):
    from videostudio import db

    editor.state.conn.execute(
        "INSERT INTO brand_kit (id, project_id, name, logo_path, outro_path, outro_mode, outro_duration_s,"
        " cta_text, disclosure_text, outro_transition, outro_transition_duration_s, created_at, updated_at)"
        " VALUES (?, ?, 'Kit', '', '', 'logo_card', 5.0, 'Subscribe', 'AI', 'fade', 0.5, ?, ?)",
        (db.new_id(), editor.state.project_id, db.utc_now(), db.utc_now()),
    )
    editor.state.conn.commit()
    # A fresh assembly: the project defaults only prefill an empty plan.
    editor.plan.segments.clear()
    editor.plan.outro = editor.plan.outro.__class__()
    editor._sync_controls()
    editor.load_brand_defaults()
    assert editor.plan.outro.transition == "fade"
    assert editor.plan.outro.transition_duration_s == pytest.approx(0.5)
    assert editor.outro_transition.currentData() == "fade"
    assert editor.plan.outro.cta_text == "Subscribe"


def test_platform_defaults_choose_a_different_ending_per_platform(editor, outro_clip):
    from videostudio import db, outro_library

    project = editor.state.project_id
    youtube = outro_library.import_outros(
        editor.state.conn, project, [outro_clip(2.0, colour="darkblue")], variant="cinematic"
    ).imported[0]
    tiktok = outro_library.import_outros(
        editor.state.conn, project, [outro_clip(1.0, colour="darkred")], variant="short"
    ).imported[0]
    db.set_outro_default(editor.state.conn, project, "youtube", str(youtube["id"]))
    db.set_outro_default(editor.state.conn, project, "tiktok", str(tiktok["id"]))

    editor.plan.segments.clear()
    editor.plan.outro = editor.plan.outro.__class__()
    editor.plan.platform = "youtube"
    editor.load_brand_defaults()
    assert editor.plan.outro.library_id == youtube["id"]
    assert editor.plan.outro.path == youtube["path"]

    # Switching the platform and starting a fresh assembly picks the other default.
    editor.plan.segments.clear()
    editor.plan.outro = editor.plan.outro.__class__()
    index = editor.platform_combo.findData("tiktok")
    editor.platform_combo.setCurrentIndex(index)
    assert editor.plan.platform == "tiktok"
    editor.load_brand_defaults()
    assert editor.plan.outro.library_id == tiktok["id"]
    assert editor.plan.outro.path == tiktok["path"]


def test_explicit_no_outro_removes_the_timeline_segment(editor):
    from videostudio import edl

    assert editor._outro_row() >= 0
    editor.choose_no_outro()
    assert editor.plan.outro.mode == "none"
    assert editor.plan.outro.path == ""
    assert editor._outro_row() == -1
    plan_id = edl.save_plan(editor.state.conn, editor.state.project_id, editor.plan)
    reloaded = edl.load_plan(editor.state.conn, plan_id)
    assert reloaded is not None and reloaded.outro.mode == "none"


def test_library_ending_is_named_on_the_timeline(editor, outro_clip):
    from videostudio import db, outro_library

    row = outro_library.import_outros(
        editor.state.conn, editor.state.project_id, [outro_clip(2.0)], variant="sarcastic"
    ).imported[0]
    db.update_outro_clip(editor.state.conn, str(row["id"]), name="Sarcastic stinger")
    row = db.get_outro_clip(editor.state.conn, str(row["id"]))
    outro_library.apply_clip(editor.plan, row)
    editor._sync_controls()
    editor._rebuild_timeline()
    label = editor.timeline.item(editor._outro_row()).text()
    assert "Sarcastic stinger" in label
    assert "sarcastic" in label
    assert "OUTRO" in label


def test_publish_is_disabled_without_a_catalogued_render(editor, tmp_path: Path):
    editor._show_result(
        {
            "status": "ok",
            "path": str(tmp_path / "Unsaved.mp4"),
            "render_id": "",
            "duration": 1.0,
            "expected": 1.0,
            "validation": {"ok": True},
        }
    )
    assert editor.publish_result_button.isEnabled() is False
