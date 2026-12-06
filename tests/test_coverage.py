"""Chapter coverage workspace: candidates, editorial decisions, isolation and manifest bridge.

These tests use a real SQLite database and the real reconciliation path. Nothing is mocked except
the S3 transport (which is not needed: objects are passed in as parsed ``R2Object`` values).
"""

from __future__ import annotations

import pytest

from videostudio import coverage, db, manifest, r2
from videostudio.r2 import HandbookRef, R2Object

KEY_A4 = "video/handbooks/angry-one/angry-one-b04-v01.mp4"


def _project(conn, name="BodySignal"):
    return str(db.get_or_create_project(conn, name)["id"])


def _asset(
    conn,
    project_id,
    *,
    pattern="Angry One",
    guide="Brutal",
    chapter="Chapter 4: The Fuse",
    key="",
    filename="",
    review="imported",
):
    now = db.utc_now()
    asset_id = db.new_id()
    name = filename or f"{asset_id}.mp4"
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " pattern, guide, chapter, review_status, r2_key, r2_status, duration_s, width, height,"
        " imported_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 1024, 0, ?, ?, ?, ?, ?, ?, 12.0, 1080, 1920, ?, ?)",
        (
            asset_id, project_id, f"/clips/{name}", name, name, pattern, guide, chapter,
            review, key, "uploaded" if key else "local-only", now, now,
        ),
    )
    conn.commit()
    return asset_id


def _remote(conn, project_id, key, *, bucket="bodysignal-media"):
    return r2.reconcile_objects(
        conn,
        [R2Object(key=key, size_bytes=2048, etag="abc", ref=r2.parse_handbook_filename(key))],
        bucket=bucket,
        project_id=project_id,
    )


def _cell(conn, project_id, *, chapter=4, pattern="Angry One", handbook="brutal"):
    for row in coverage.chapter_rows(conn, project_id, pattern=pattern, handbook=handbook):
        if row.chapter == chapter:
            return row
    raise AssertionError(f"no cell for {pattern} {handbook} ch.{chapter}")


def test_schema_11_is_project_scoped(conn):
    assert db.current_version(conn) == 11
    columns = {row[1] for row in conn.execute("PRAGMA table_info(r2_object)").fetchall()}
    assert "project_id" in columns
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "chapter_assignment",
        "chapter_candidate_state",
        "chapter_event",
        "identity_decision",
        "asset_location",
    } <= tables
    decision_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(identity_decision)").fetchall()
    }
    assert {"project_id", "subject_kind", "subject_id", "action", "pattern_id", "handbook", "chapter"} <= decision_columns


def test_chapter_numbers_come_from_the_anchor_not_the_title():
    assert coverage.chapter_number("Ch.4 (no chapter title supplied)") == 4
    assert coverage.chapter_number("Chapter 12: 3 Ways to Argue") == 12
    assert coverage.chapter_number("Part 2 — chapter 7") == 7
    assert coverage.chapter_number("") is None
    assert coverage.normalize_handbook("Satirical / Brutal") == "brutal"
    assert coverage.normalize_handbook("Recovery") == "recovery"


def test_matrix_lists_local_and_remote_only_candidates(conn):
    project = _project(conn)
    _asset(conn, project, key=KEY_A4)
    _remote(conn, project, KEY_A4)
    # A second, higher version exists only in the bucket.
    _remote(conn, project, "video/handbooks/angry-one/angry-one-b04-v02.mp4")

    cell = _cell(conn, project)
    assert cell.status == "multiple"
    assert cell.pattern_name == "Angry One"
    keys = {candidate.key for candidate in cell.candidates}
    assert keys == {KEY_A4, "video/handbooks/angry-one/angry-one-b04-v02.mp4"}
    remote_only = next(c for c in cell.candidates if c.key.endswith("v02.mp4"))
    assert remote_only.source == "remote"
    assert remote_only.matched is False
    assert "Remote only" in remote_only.reason
    local = next(c for c in cell.candidates if c.key == KEY_A4)
    assert local.local_path and local.asset_id


def test_filename_only_clip_is_offered_but_not_trusted(conn):
    """A clip imported without classification is still reviewable when its filename is explicit."""
    project = _project(conn)
    asset_id = _asset(
        conn, project, pattern="", guide="", chapter="",
        filename="batch4__prompt-090__angry-one-b04-v01.mp4",
    )
    cell = _cell(conn, project)
    candidates = [c for c in cell.candidates if c.asset_id == asset_id]
    assert len(candidates) == 1
    candidate = candidates[0]
    assert (candidate.method, candidate.version) == ("filename", 1)
    assert candidate.confidence == 0.6
    assert "filename" in candidate.reason.lower()
    assert candidate.key == ""
    # Offering a candidate is not the same as deciding: the chapter is still untouched.
    assert cell.status in {"candidate", "multiple"}
    assert cell.assignment is None


def test_local_candidate_rejection_survives_resync_and_clears_selection(conn):
    project = _project(conn)
    asset_id = _asset(conn, project, filename="angry-one-b04-v01.mp4")
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4,
                    asset_id=asset_id)
    coverage.reject_candidate(conn, project, asset_id=asset_id, reason="wrong take")

    # The selection is gone, the clip is hidden, and a later sync does not revive it.
    cell = _cell(conn, project)
    assert cell.assignment is None
    assert [c for c in cell.candidates if c.asset_id == asset_id][0].rejected is True
    _remote(conn, project, KEY_A4)
    cell = _cell(conn, project)
    live = [c for c in cell.candidates if not c.rejected]
    assert [c for c in cell.candidates if c.asset_id == asset_id][0].rejected is True
    assert all(c.asset_id != asset_id for c in live)
    assert coverage.rejected_keys(conn, project) == [f"asset:{asset_id}"]

    coverage.restore_candidate(conn, project, asset_id=asset_id)
    cell = _cell(conn, project)
    assert all(not c.rejected for c in cell.candidates if c.asset_id == asset_id)


def test_choose_still_needs_a_clip_from_this_project(conn):
    project = _project(conn)
    with pytest.raises(coverage.CoverageError):
        coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    other = _project(conn, "Other")
    foreign = _asset(conn, other)
    with pytest.raises(coverage.CoverageError):
        coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4,
                        asset_id=foreign)


def test_local_only_clip_can_be_selected_and_approved_without_r2(conn):
    """Offline review must reach an editorial decision; the export reports it as unkeyed."""
    project = _project(conn)
    asset_id = _asset(conn, project)  # catalogued locally, never uploaded
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4,
                    asset_id=asset_id)
    cell = _cell(conn, project)
    assert (cell.status, cell.selected_key) == ("selected", "")

    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    assert _cell(conn, project).status == "approved"
    summary = coverage.coverage_summary(conn, project)
    assert summary["approved_assignments"] == 1
    assert summary["ready_for_manifest"] == 0
    assert summary["approved_without_key"] == 1

    payload = manifest.build_manifest(conn, project).payload
    assert payload["assignments"] == []
    keyless = [item for item in payload["skipped"] if item["reason"] == "no-r2-key"]
    assert len(keyless) == 1
    assert (keyless[0]["pattern_id"], keyless[0]["handbook_type"], keyless[0]["chapter_id"]) == (
        "angry-one", "brutal", 4
    )
    assert manifest.validate_manifest(payload) == []


def test_choose_approve_verify_and_history(conn):
    project = _project(conn)
    _remote(conn, project, KEY_A4)
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4,
                    r2_key=KEY_A4)
    cell = _cell(conn, project)
    assert cell.status == "selected"
    assert cell.selected_key == KEY_A4

    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    coverage.set_verified(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    cell = _cell(conn, project)
    assert cell.status == "approved"
    assert cell.playback_verified is True
    assert cell.version == 1

    actions = [event["action"] for event in coverage.history(conn, project)]
    assert actions[:3] == ["playback-verified", "approved", "chose"]

    # Un-approving keeps the selection but revokes the editorial decision.
    coverage.unapprove(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    assert _cell(conn, project).status == "selected"


def test_changing_the_key_resets_approval(conn):
    project = _project(conn)
    _remote(conn, project, KEY_A4)
    _remote(conn, project, "video/handbooks/angry-one/angry-one-b04-v02.mp4")
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4, r2_key=KEY_A4)
    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    coverage.set_verified(conn, project, pattern="Angry One", handbook="brutal", chapter=4)

    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4,
                    r2_key="video/handbooks/angry-one/angry-one-b04-v02.mp4")
    cell = _cell(conn, project)
    assert cell.status == "selected"
    assert cell.playback_verified is False
    assert cell.version == 2


def test_rejected_candidate_stays_rejected_after_resync(conn):
    project = _project(conn)
    _remote(conn, project, KEY_A4)
    _remote(conn, project, "video/handbooks/angry-one/angry-one-b04-v02.mp4")
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4, r2_key=KEY_A4)
    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)

    coverage.reject_candidate(conn, project, KEY_A4, reason="out of focus")
    # Rejecting the approved video clears the chapter instead of leaving it pointing at junk.
    cell = _cell(conn, project)
    assert cell.assignment is None
    assert next(c for c in cell.candidates if c.key == KEY_A4).rejected is True

    # A later remote sync must not resurrect the rejected candidate as a suggestion.
    _remote(conn, project, KEY_A4)
    cell = _cell(conn, project)
    assert next(c for c in cell.candidates if c.key == KEY_A4).rejected is True
    assert cell.status == "candidate"

    coverage.restore_candidate(conn, project, KEY_A4)
    assert next(c for c in _cell(conn, project).candidates if c.key == KEY_A4).rejected is False


def test_decisions_do_not_leak_between_projects(conn):
    first = _project(conn, "BodySignal")
    second = _project(conn, "Another Show")
    _remote(conn, first, KEY_A4)
    _remote(conn, second, KEY_A4)

    coverage.choose(conn, first, pattern="Angry One", handbook="brutal", chapter=4, r2_key=KEY_A4)
    coverage.approve(conn, first, pattern="Angry One", handbook="brutal", chapter=4)
    coverage.reject_candidate(conn, first, "video/handbooks/angry-one/angry-one-b04-v09.mp4")

    assert coverage.coverage_summary(conn, first)["approved_assignments"] == 1
    assert coverage.coverage_summary(conn, second)["approved_assignments"] == 0
    assert coverage.rejected_keys(conn, second) == []

    # Both projects keep their own inventory row for the same key.
    keys = conn.execute(
        "SELECT COUNT(*) c FROM r2_object WHERE key = ?", (KEY_A4,)
    ).fetchone()["c"]
    assert keys == 2


def test_declared_chapter_total_reveals_empty_chapters(conn):
    project = _project(conn)
    _asset(conn, project, chapter="Ch.2")
    assert coverage.chapter_totals(conn, project)["brutal"] == 2
    coverage.set_chapter_total(conn, project, "brutal", 5)
    assert coverage.chapter_totals(conn, project)["brutal"] == 5
    rows = coverage.chapter_rows(conn, project, handbook="brutal")
    assert [row.chapter for row in rows] == [1, 2, 3, 4, 5]
    assert sum(1 for row in rows if row.status == "missing") == 4


def test_summary_counts_are_honest(conn):
    project = _project(conn)
    _asset(conn, project, key=KEY_A4, review="approved")
    _remote(conn, project, KEY_A4)
    summary = coverage.coverage_summary(conn, project)
    assert summary["local_clips"] == 1
    assert summary["remote_objects"] == 1
    assert summary["matched_remote"] == 1
    assert summary["approved_assignments"] == 0  # clip approval is not chapter approval
    assert summary["ready_for_manifest"] == 0
    assert summary["chapters"]["brutal"]["total"] == 4
    assert summary["chapters"]["brutal"]["without_video"] == 3

    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4, r2_key=KEY_A4)
    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    summary = coverage.coverage_summary(conn, project)
    assert summary["approved_assignments"] == 1
    assert summary["ready_for_manifest"] == 1


def test_manifest_exports_approved_chapter_assignment_including_remote_only(conn):
    project = _project(conn)
    # No asset at all: the video exists only in the bucket.
    _remote(conn, project, "video/handbooks/controller/controller-r07-v03.mp4")
    coverage.choose(conn, project, pattern="controller", handbook="recovery", chapter=7,
                    r2_key="video/handbooks/controller/controller-r07-v03.mp4")
    # Selected, not approved → must not be exported.
    assert manifest.build_manifest(conn, project).payload["assignments"] == []

    coverage.approve(conn, project, pattern="controller", handbook="recovery", chapter=7)
    payload = manifest.build_manifest(conn, project).payload
    assert manifest.validate_manifest(payload) == []
    assert len(payload["assignments"]) == 1
    entry = payload["assignments"][0]
    assert entry["pattern_id"] == "controller"
    assert entry["handbook_type"] == "recovery"
    assert entry["chapter_id"] == 7
    assert entry["version"] == 3
    assert entry["r2_key"] == "video/handbooks/controller/controller-r07-v03.mp4"
    assert entry["approval"]["status"] == "approved"
    assert entry["approval"]["source"] == "chapter-assignment"


def test_explicit_assignment_overrides_asset_level_approval(conn):
    project = _project(conn)
    _asset(conn, project, key=KEY_A4, review="approved")
    _remote(conn, project, KEY_A4)
    chosen = "video/handbooks/angry-one/angry-one-b04-v02.mp4"
    _remote(conn, project, chosen)

    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4, r2_key=chosen)
    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)

    payload = manifest.build_manifest(conn, project).payload
    assert [item["r2_key"] for item in payload["assignments"]] == [chosen]
    assert any(item["reason"] == "chapter-assignment-wins" for item in payload["skipped"])
    assert payload["summary"]["explicit"] == 1


def test_delta_export_reports_unassigned_chapters_as_removals(conn):
    project = _project(conn)
    _remote(conn, project, KEY_A4)
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4, r2_key=KEY_A4)
    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    first = manifest.build_manifest(conn, project).payload
    manifest.remember(conn, project, first)

    coverage.unassign(conn, project, pattern="Angry One", handbook="brutal", chapter=4)
    delta = manifest.build_manifest(conn, project, delta=True).payload
    assert delta["assignments"] == []
    assert [item["chapter_id"] for item in delta["removals"]] == [4]
    assert manifest.validate_manifest(delta) == []
