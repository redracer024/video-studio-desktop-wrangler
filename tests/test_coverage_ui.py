"""Coverage page UI: the chapter matrix, candidate list and approval controls."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from videostudio import coverage, db, identity, r2
from videostudio.r2 import R2Object
from videostudio.ui.state import AppState

KEY = "video/handbooks/negative-nelly/negative-nelly-b01-v01.mp4"


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def state(qapp, tmp_path):
    conn = db.open_database(tmp_path / "coverage.sqlite3")
    project = db.get_or_create_project(conn, "BodySignal")
    now = db.utc_now()
    for index in (1, 2):
        conn.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " pattern, guide, chapter, review_status, duration_s, width, height, imported_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 2048, 0, 'Negative Nelly', 'Brutal', ?, 'imported', 8.5, 1080, 1920, ?, ?)",
            (
                db.new_id(), project["id"], f"/clips/nn{index}.mp4", f"nn{index}.mp4",
                f"negative-nelly-b{index:02d}-v01.mp4", f"Ch.{index}: The Thing",
                now, now,
            ),
        )
    conn.commit()
    r2.reconcile_objects(
        conn,
        [R2Object(key=KEY, size_bytes=4096, ref=r2.parse_handbook_filename(KEY))],
        bucket="bodysignal-media",
        project_id=project["id"],
    )
    app_state = AppState(conn=conn, db_path=tmp_path / "coverage.sqlite3")
    app_state.set_project(project["id"])
    yield app_state, project["id"]
    conn.close()


def test_page_lists_chapters_and_approves_a_remote_only_video(qapp, state):
    app_state, project_id = state
    from videostudio.ui.coverage_page import CoveragePage

    page = CoveragePage(app_state)
    page.reload()
    assert page.table.rowCount() >= 2
    assert "pattern" in page.summary.text().lower()
    assert page.pattern_combo.count() == 2  # All patterns + Negative Nelly

    # Chapter 1 has a remote-only candidate from the bucket.
    page.table.selectRow(0)
    qapp.processEvents()
    assert page._current is not None and page._current.chapter == 1
    assert page.candidate_table.rowCount() == 1
    assert KEY in page.detail.toPlainText()

    page.candidate_table.selectRow(0)
    qapp.processEvents()
    page.use_candidate()
    qapp.processEvents()
    page.approve_chapter()
    qapp.processEvents()

    rows = coverage.chapter_rows(app_state.conn, project_id, pattern="Negative Nelly", handbook="brutal")
    first = next(row for row in rows if row.chapter == 1)
    assert first.status == "approved"
    assert first.selected_key == KEY
    assert first.playback_verified is False
    cell_text = page.table.item(0, 4).text()
    assert "Approved" in cell_text

    # Once approved, the attention filter hides it — and the approval is not lost.
    page.attention_only.setChecked(True)
    qapp.processEvents()
    assert all(row.status != "approved" for row in page._rows)
    page.attention_only.setChecked(False)
    qapp.processEvents()
    assert any(row.status == "approved" for row in page._rows)
    page.shutdown()


def test_unresolved_view_lists_every_clip_the_matrix_cannot_place(qapp, state):
    app_state, project_id = state
    from videostudio import identity
    from videostudio.ui.coverage_page import CoveragePage, UnresolvedDialog

    registry = identity.Registry(
        handbooks=(
            identity.HandbookRef(
                guide_id="brutal-negative-nelly", slug="negative-nelly",
                content_type="brutal-guide", pattern_ids=("negative-nelly",), chapters=(1, 2),
            ),
        )
    )
    identity.store_registry(app_state.conn, registry)
    now = db.utc_now()
    # A folder-abbreviation clip (proposal) and a clip with no placeable identity at all.
    for filename in ("mar-b01.mp4", "totally-unknown.mp4"):
        app_state.conn.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " review_status, imported_at, updated_at) VALUES (?, ?, ?, ?, ?, 10, 0, 'imported', ?, ?)",
            (db.new_id(), project_id, f"/clips/{filename}", filename, filename, now, now),
        )
    app_state.conn.commit()

    page = CoveragePage(app_state)
    page.reload()
    clips = page.unresolved_clips()
    assert {clip.filename for clip in clips} == {"mar-b01.mp4", "totally-unknown.mp4"}
    assert "Unresolved clips… (2)" == page.unresolved_button.text()

    dialog = UnresolvedDialog(page, clips, {"buckets": {"review": 1, "unknown": 1}})
    table = dialog.findChild(type(page.table))
    assert table is not None and table.rowCount() == 2
    texts = [table.item(row, 0).text() for row in range(table.rowCount())]
    assert texts == ["mar-b01.mp4", "totally-unknown.mp4"]
    assert "mar" in table.item(0, 5).text() or "—" in table.item(0, 5).text()
    assert "not in the chapter matrix" in dialog.findChildren(type(page.summary))[0].text()
    dialog.close()
    page.shutdown()


def _registry() -> identity.Registry:
    def ref(guide_id, ctype, pattern, chapters):
        return identity.HandbookRef(
            guide_id=guide_id,
            slug=guide_id,
            content_type=ctype,
            pattern_ids=(pattern,),
            chapters=tuple(chapters),
            title=guide_id,
            chapter_titles={n: f"Heading {n}" for n in chapters},
            extra_headings=("Epilogue: Still Here",) if "recovery" in guide_id else (),
        )

    return identity.Registry(
        handbooks=(
            ref("brutal-angry-one-human-hand-grenade", "brutal-guide", "the-angry-one", range(1, 7)),
            ref("brutal-martyr-ledger", "brutal-guide", "martyr", range(1, 4)),
            ref("brutal-defensive-drawbridge", "brutal-guide", "the-defensive-one", range(1, 4)),
            ref("recovery-defensive-hear-the-point", "recovery-guide", "the-defensive-one", range(1, 3)),
        ),
        source="test manuscripts",
    )


def _review_state(tmp_path):
    conn = db.open_database(tmp_path / "review.sqlite3")
    project = db.get_or_create_project(conn, "BodySignal")
    identity.store_registry(conn, _registry())
    now = db.utc_now()
    for filename, chapter in (
        ("batch__mar-b01.mp4", ""),
        ("batch__angry-one-b07-v01.mp4", "Ch.7"),
        ("batch__defensive-one-bs01-v02.mp4", ""),
    ):
        conn.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " pattern, guide, chapter, imported_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 2048, 0, '', '', ?, ?, ?)",
            (
                db.new_id(), project["id"], f"/clips/{filename}", filename, filename,
                chapter, now, now,
            ),
        )
    conn.commit()
    state = AppState(conn=conn, db_path=tmp_path / "review.sqlite3")
    state.set_project(project["id"])
    return state, project["id"]


def _within(widget, container) -> bool:
    top_left = widget.mapTo(container, widget.rect().topLeft())
    return (
        top_left.x() >= 0
        and top_left.y() >= 0
        and top_left.x() + widget.width() <= container.width()
        and top_left.y() + widget.height() <= container.height()
    )


def _count(state, table: str) -> int:
    return int(state.conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"])


def test_identity_review_fits_1366x768_and_never_approves_a_chapter(qapp, tmp_path):
    from videostudio.ui.identity_review import IdentityReviewDialog

    state, project_id = _review_state(tmp_path)
    dialog = IdentityReviewDialog(state)
    dialog.resize(1320, 730)
    dialog.show()
    for _ in range(6):
        qapp.processEvents()

    assert dialog.width() <= 1366 and dialog.height() <= 768
    for button in (
        dialog.confirm_chosen,
        dialog.reject_button,
        dialog.leave_button,
        dialog.unrelated_button,
        dialog.registry_button,
    ):
        assert button.isVisible()
        assert _within(button, dialog), button.text()
    for widget in (dialog.pattern_combo, dialog.handbook_combo, dialog.chapter_combo):
        assert widget.isVisible() and _within(widget, dialog)
    assert dialog.player.isVisible() and _within(dialog.player, dialog)
    assert not dialog.table.horizontalScrollBar().isVisible(), "group list needs no horizontal scroll"

    items = {item["key"]: item for item in dialog._visible_items()}
    assert set(items) == {
        "chapter:brutal-angry-one-human-hand-grenade#7",
        "handbook:defensive-one",
        "pattern:mar",
    }

    # Chapter dispute: real headings, no proposed identity, explicitly needs manual review.
    chapter_row = [i for i, item in enumerate(dialog._visible_items()) if item["kind"] == "chapter"][0]
    dialog.table.selectRow(chapter_row)
    for _ in range(3):
        qapp.processEvents()
    assert "Ch.1: Heading 1" in dialog.manuscript.toPlainText()
    assert "no such numbered chapter" in dialog.evidence.toPlainText()
    assert "Needs manual review" in dialog.evidence.toPlainText()
    assert dialog.suggestion_combo.count() == 0
    assert not dialog.suggestion_row.isVisible()

    # Confirming an identity records nothing in chapter_assignment.
    dialog.set_choice("angry-one", "brutal", 6)
    dialog.confirm_choice()
    for _ in range(4):
        qapp.processEvents()
    assert _count(state, "chapter_assignment") == 0
    assert _count(state, "identity_decision") == 1
    rows = coverage.chapter_rows(state.conn, project_id, pattern="Angry One", handbook="brutal")
    chapter_six = next(item for item in rows if item.chapter == 6)
    assert chapter_six.assignment is None and chapter_six.status != "approved"
    assert any(c.method == "identity-review" for c in chapter_six.candidates)

    # The pattern code keeps its proposal; confirming it maps every clip, still without approval.
    pattern_row = [i for i, item in enumerate(dialog._visible_items()) if item["key"] == "pattern:mar"][0]
    dialog.table.selectRow(pattern_row)
    for _ in range(3):
        qapp.processEvents()
    assert dialog.suggestion_combo.count() == 1
    assert dialog.confirm_suggestion_button.isVisible()
    assert _within(dialog.confirm_suggestion_button, dialog)
    dialog.note_edit.setText("compared the martyr chapter range")
    dialog.confirm_suggestion()
    for _ in range(4):
        qapp.processEvents()
    assert _count(state, "chapter_assignment") == 0
    assert identity.confirmed_alias(state.conn, "mar") == "martyr"
    assert "pattern:mar" not in {item["key"] for item in dialog._visible_items()}

    # "Not handbook footage" is enforced later as well: the clip cannot be chosen for a chapter.
    handbook_row = [
        i for i, item in enumerate(dialog._visible_items()) if item["key"] == "handbook:defensive-one"
    ][0]
    dialog.table.selectRow(handbook_row)
    for _ in range(3):
        qapp.processEvents()
    asset_id = dialog.clip_combo.currentData()
    dialog.mark_unrelated()
    for _ in range(4):
        qapp.processEvents()
    assert identity.asset_overrides(state.conn, project_id)[asset_id]["status"] == "unrelated"
    with pytest.raises(coverage.CoverageError):
        coverage.choose(
            state.conn, project_id, pattern="Angry One", handbook="brutal", chapter=1,
            asset_id=asset_id,
        )

    dialog.shutdown()
    state.conn.close()
