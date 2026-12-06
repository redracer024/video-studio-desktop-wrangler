"""Identity decisions: recorded, reversible by supersession, and never an approval.

The workspace must let a person resolve an identity while keeping four decisions separate:
identity, chapter selection, playback verification and editorial approval. These tests pin that
separation, the append-only history, and the manuscript evidence shown for chapter disputes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from videostudio import coverage, db, identity


def manuscript(
    guide_id: str,
    content_type: str,
    patterns: str,
    chapters: dict[int, str],
    *,
    extra: tuple[str, ...] = (),
) -> str:
    lines = [
        "---",
        f"id: {guide_id}",
        f"contentType: {content_type}",
        f"patternIds: {patterns}",
        "version: 1",
        f"title: {guide_id}",
        "contentStatus: draft",
        "---",
        "",
    ]
    for number, title in chapters.items():
        lines += [f"## Chapter {number}: {title} [epistemic:satirical-interpretation]", "Body.", ""]
    for heading in extra:
        lines += [f"## {heading}", "More.", ""]
    return "\n".join(lines)


@pytest.fixture()
def registry(tmp_path: Path) -> identity.Registry:
    root = tmp_path / "handbooks"
    root.mkdir()
    (root / "martyr.md").write_text(
        manuscript("brutal-martyr-ledger", "brutal-guide", "martyr", {n: f"Martyr {n}" for n in range(1, 19)}),
        encoding="utf-8",
    )
    (root / "angry.md").write_text(
        manuscript(
            "brutal-angry-one-human-hand-grenade",
            "brutal-guide",
            "the-angry-one",
            {n: f"Angry {n}" for n in range(1, 7)},
        ),
        encoding="utf-8",
    )
    (root / "defensive.md").write_text(
        manuscript(
            "recovery-defensive-hear-the-point",
            "recovery-guide",
            "the-defensive-one",
            {n: f"Defensive {n}" for n in range(1, 11)},
            extra=("Epilogue: The Porch Is Still There",),
        ),
        encoding="utf-8",
    )
    (root / "defensive-brutal.md").write_text(
        manuscript(
            "brutal-defensive-drawbridge",
            "brutal-guide",
            "the-defensive-one",
            {n: f"Drawbridge {n}" for n in range(1, 7)},
        ),
        encoding="utf-8",
    )
    return identity.load_registry(root)


@pytest.fixture()
def project(conn):
    return db.get_or_create_project(conn, "Decisions")["id"]


def _asset(conn, project_id: str, filename: str, path: Path, **fields) -> str:
    asset_id = db.new_id()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"video-" + asset_id.encode())
    now = db.utc_now()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " sha256, pattern, guide, chapter, imported_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 9, 1, ?, ?, ?, ?, ?, ?)",
        (
            asset_id, project_id, str(path), filename, filename,
            fields.get("sha256", asset_id), fields.get("pattern", ""),
            fields.get("guide", ""), fields.get("chapter", ""), now, now,
        ),
    )
    conn.commit()
    return asset_id


def _clip(conn, asset_id: str, registry) -> identity.ClipIdentity:
    row = conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone()
    return identity.classify_clip(row, registry, identity.aliases(conn))


# ---------------------------------------------------------------------- manuscript headings
def test_manuscript_headings_are_captured_without_the_editorial_marker(registry):
    ref = identity.guide_ref(registry, "recovery-defensive-hear-the-point")
    assert ref is not None
    assert ref.chapter_title(1) == "Defensive 1"
    assert "[epistemic" not in ref.chapter_title(1)
    assert ref.extra_headings == ("Epilogue: The Porch Is Still There",)
    assert [item["chapter"] for item in ref.headings if item["chapter"]] == list(range(1, 11))


def test_headings_round_trip_through_a_snapshot(registry, tmp_path):
    snapshot = tmp_path / "registry.json"
    snapshot.write_text(json.dumps(registry.to_dict()), encoding="utf-8")
    reloaded = identity.load_registry(snapshot)
    assert identity.guide_ref(reloaded, "recovery-defensive-hear-the-point").chapter_title(3) == "Defensive 3"


# ---------------------------------------------------------------------- recording decisions
def test_a_decision_needs_a_real_action_and_a_sane_target(conn, project):
    with pytest.raises(ValueError):
        identity.record_decision(conn, project, subject_kind="asset", subject_id="a", action="approve")
    with pytest.raises(ValueError):
        identity.record_decision(conn, project, subject_kind="clip", subject_id="a", action="confirm")
    with pytest.raises(ValueError):
        identity.record_decision(conn, project, subject_kind="asset", subject_id="", action="confirm")
    with pytest.raises(ValueError):
        identity.record_decision(conn, project, subject_kind="asset", subject_id="a", action="unrelated", pattern_id="angry-one")
    with pytest.raises(ValueError):
        identity.record_decision(conn, project, subject_kind="asset", subject_id="a", action="reject", chapter=2)
    with pytest.raises(ValueError):
        identity.record_decision(conn, project, subject_kind="asset", subject_id="a", action="select")


def test_the_newest_decision_governs_and_the_history_is_kept(conn, project, registry):
    asset_id = _asset(conn, project, "angry-one-b07-v01.mp4", Path("/tmp/d/ch7.mp4"))
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="select",
        pattern_id="angry-one", handbook="brutal", chapter=3, evidence="compared heading",
    )
    assert identity.classify_clips(conn, project, registry)[0].chapter == 3
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="leave",
        note="not sure yet",
    )
    clip = identity.classify_clips(conn, project, registry)[0]
    assert clip.status == "deferred"
    history = identity.decision_history(conn, project, subject_kind="asset", subject_id=asset_id)
    assert [event["action"] for event in history] == ["leave", "select"]
    assert identity.decisions(conn, project)[("asset", asset_id)]["action"] == "leave"


def test_confirmed_identity_is_a_candidate_not_a_selection_or_approval(conn, project, registry):
    asset_id = _asset(conn, project, "batch__angry-one-b03-v01.mp4", Path("/tmp/d/a.mp4"))
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="select",
        pattern_id="angry-one", handbook="brutal", chapter=3, evidence="watched clip",
    )
    rows = coverage.chapter_rows(conn, project, pattern="angry-one", handbook="brutal")
    row = next(item for item in rows if item.chapter == 3)
    assert row.assignment is None  # nothing selected
    assert row.status != "approved"
    candidate = row.candidates[0]
    assert candidate.asset_id == asset_id
    assert candidate.method == "identity-review"
    assert "not an approval" in candidate.reason

    with pytest.raises(coverage.CoverageError):
        coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=3)


def test_a_chapter_decision_can_correct_a_discrepancy_without_touching_the_filename(conn, project, registry):
    asset_id = _asset(conn, project, "batch__angry-one-b07-v01.mp4", Path("/tmp/d/ch7.mp4"))
    before = identity.classify_clips(conn, project, registry)[0]
    assert before.status == "unknown-chapter" and before.chapter == 7
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="select",
        pattern_id="angry-one", handbook="brutal", chapter=6, evidence="chapter 6 heading",
    )
    after = identity.classify_clips(conn, project, registry)[0]
    assert after.status == "resolved" and after.chapter == 6
    assert after.filename == "batch__angry-one-b07-v01.mp4"  # the file is never renamed
    stored = conn.execute("SELECT chapter, filename FROM asset WHERE id = ?", (asset_id,)).fetchone()
    assert stored["chapter"] == "" and stored["filename"].endswith("b07-v01.mp4")


def test_a_code_decision_applies_to_every_clip_that_carries_it(conn, project, registry):
    first = _asset(conn, project, "batch__mar-b01.mp4", Path("/tmp/d/m1.mp4"))
    second = _asset(conn, project, "batch__mar-b02.mp4", Path("/tmp/d/m2.mp4"))
    assert {clip.status for clip in identity.classify_clips(conn, project, registry)} == {"unknown-pattern"}
    identity.record_decision(
        conn, project, subject_kind="code", subject_id="mar", action="select",
        pattern_id="martyr", evidence="folder note",
    )
    clips = {clip.asset_id: clip for clip in identity.classify_clips(conn, project, registry)}
    assert clips[first].pattern_id == "martyr" and clips[second].pattern_id == "martyr"
    assert clips[first].status == "resolved"


def test_unrelated_is_excluded_and_cannot_be_assigned(conn, project, registry):
    asset_id = _asset(conn, project, "b-roll.mp4", Path("/tmp/d/broll.mp4"))
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="unrelated", note="b-roll"
    )
    clip = identity.classify_clips(conn, project, registry)[0]
    assert clip.status == "unrelated" and clip.bucket == "unrelated"
    assert all(
        candidate.asset_id != asset_id
        for row in coverage.chapter_rows(conn, project)
        for candidate in row.candidates
    )
    with pytest.raises(coverage.CoverageError):
        coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=1, asset_id=asset_id)


def test_report_measures_progress_without_claiming_it(conn, project, registry):
    _asset(conn, project, "batch__mar-b01.mp4", Path("/tmp/d/p1.mp4"))
    _asset(conn, project, "batch__angry-one-b07-v01.mp4", Path("/tmp/d/p2.mp4"))
    report = identity.review_report(conn, project, registry)
    assert report["baseline"]["unresolved"] == 2
    assert report["totals"]["unresolved_clips"] == 2
    assert report["baseline"]["unknown_pattern_identities"] == 1
    assert report["baseline"]["unknown_chapter_identities"] == 1

    asset_id = conn.execute("SELECT id FROM asset WHERE filename LIKE '%mar-b01%'").fetchone()["id"]
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="select",
        pattern_id="martyr", handbook="brutal", chapter=1, evidence="heading",
    )
    report = identity.review_report(conn, project, registry)
    assert report["baseline"]["unresolved"] == 2  # the baseline never moves
    assert report["totals"]["unresolved_clips"] == 1
    assert report["totals"]["decided_clips"] == 1
    assert report["decisions"][0]["action"] == "select"


def test_an_unresolved_clip_cannot_be_assigned_until_a_later_decision_resolves_it(
    conn, project, registry
):
    asset_id = _asset(conn, project, "batch__angry-one-b01-v01.mp4", Path("/tmp/d/u1.mp4"))
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="leave", note="unsure"
    )
    with pytest.raises(coverage.CoverageError, match="unresolved"):
        coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=1, asset_id=asset_id)

    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="select",
        pattern_id="angry-one", handbook="brutal", chapter=1, evidence="re-watched",
    )
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=1, asset_id=asset_id)
    assert coverage.chapter_rows(conn, project, pattern="Angry One", handbook="brutal")[0].status == "selected"


# ---------------------------------------------------------------------- review workspace
def test_review_groups_expose_evidence_and_safe_options(conn, project, registry):
    _asset(conn, project, "batch__mar-b01.mp4", Path("/tmp/d/g1.mp4"))
    _asset(conn, project, "batch__perf-b01.mp4", Path("/tmp/d/g2.mp4"))
    _asset(conn, project, "batch__angry-one-b07-v01.mp4", Path("/tmp/d/g3.mp4"))
    _asset(conn, project, "batch__defensive-one-bs01-v02.mp4", Path("/tmp/d/g4.mp4"))

    items = identity.review_items(conn, project, registry)
    by_key = {item["key"]: item for item in items}

    pattern = by_key["pattern:mar"]
    assert pattern["clips_count"] == 1
    assert pattern["suggestions"][0]["pattern_id"] == "martyr"
    assert pattern["parsed"]["pattern"] == "mar"
    assert pattern["clips"][0]["filename"] == "batch__mar-b01.mp4"

    chapter = by_key["chapter:brutal-angry-one-human-hand-grenade#7"]
    assert chapter["needs_manual_review"] is True
    assert chapter["manuscript"]["title"] == "brutal-angry-one-human-hand-grenade"
    assert chapter["manuscript"]["chapters"][0] == {"chapter": 1, "title": "Angry 1"}
    assert any("no such numbered chapter" in line for line in chapter["evidence"])
    assert {option["chapter"] for option in chapter["options"]} == set(range(1, 7))
    assert chapter["suggestions"] == []

    handbook = by_key["handbook:defensive-one"]
    assert {option["handbook"] for option in handbook["options"]} == {"brutal", "recovery"}
    assert any("neither 'b'" in line for line in handbook["evidence"])

    # A code no canonical pattern begins with offers nothing to confirm: the reviewer must pick
    # the intended pattern from the registry rather than accept a guess.
    perf = by_key["pattern:perf"]
    assert perf["status"] == "unresolved"
    assert perf["suggestions"] == []
    assert any("No canonical pattern begins with this code" in line for line in perf["evidence"])


def test_review_summary_reports_before_and_after(conn, project, registry):
    _asset(conn, project, "batch__mar-b01.mp4", Path("/tmp/d/s1.mp4"))
    summary = identity.review_summary(conn, project, registry)
    assert summary["unresolved_before"] == 1
    assert summary["unresolved_after"] == 1
    assert summary["groups"] == 1

    asset_id = conn.execute("SELECT id FROM asset WHERE filename LIKE '%mar-b01%'").fetchone()["id"]
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="select",
        pattern_id="martyr", handbook="brutal", chapter=2, evidence="heading",
    )
    summary = identity.review_summary(conn, project, registry)
    assert summary["unresolved_before"] == 1  # unchanged baseline
    assert summary["unresolved_after"] == 0
    assert summary["resolved"] == 1
    assert summary["decided"] == 1
    assert summary["decisions_recorded"] == 1
