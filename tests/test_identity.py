"""Identity resolution: registry reading, aliases, and the refusal to guess."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from videostudio import db, identity


def manuscript(
    guide_id: str,
    content_type: str,
    patterns: str,
    chapters: list[int],
    *,
    version: int = 1,
    title: str = "",
) -> str:
    lines = [
        "---",
        f"id: {guide_id}",
        f"contentType: {content_type}",
        f"patternIds: {patterns}",
        f"version: {version}",
        f"title: {title or guide_id}",
        "contentStatus: draft",
        "---",
        "",
    ]
    for number in chapters:
        lines += [f"## Chapter {number}", f"Body of chapter {number}.", ""]
    return "\n".join(lines)


@pytest.fixture()
def registry_dir(tmp_path: Path) -> Path:
    root = tmp_path / "handbooks"
    root.mkdir()
    (root / "the-served-edition.md").write_text(
        manuscript("brutal-martyr-ledger", "brutal-guide", "martyr", list(range(1, 19)), version=2),
        encoding="utf-8",
    )
    # A superseded first edition: lower version *and* it sorts first alphabetically.
    (root / "a-first-edition.md").write_text(
        manuscript("brutal-martyr-ledger", "brutal-guide", "martyr", list(range(1, 17)), version=1),
        encoding="utf-8",
    )
    (root / "the-avoider.md").write_text(
        manuscript("brutal-avoider-door", "brutal-guide", "the-avoider", [1, 2, 3]),
        encoding="utf-8",
    )
    (root / "avoider-recovery.md").write_text(
        manuscript("recovery-avoider-door", "recovery-guide", "avoider", [1, 2]),
        encoding="utf-8",
    )
    (root / "angry.md").write_text(
        manuscript("brutal-angry-one", "brutal-guide", "the-angry-one", [1, 2, 3, 4, 5, 6]),
        encoding="utf-8",
    )
    (root / "editorial-status.json").write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [{"guideId": "brutal-martyr-ledger", "sourceFile": "the-served-edition.md"}],
            }
        ),
        encoding="utf-8",
    )
    return root


@pytest.fixture()
def registry(registry_dir: Path) -> identity.Registry:
    return identity.load_registry(registry_dir)


def _asset(conn, project_id: str, filename: str, path: Path, **fields) -> str:
    asset_id = db.new_id()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    now = db.utc_now()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " sha256, pattern, guide, chapter, imported_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?, ?, ?)",
        (
            asset_id, project_id, str(path), filename, filename,
            fields.get("sha256", asset_id), fields.get("pattern", ""),
            fields.get("guide", ""), fields.get("chapter", ""), now, now,
        ),
    )
    return asset_id


@pytest.fixture()
def project(conn):
    return db.get_or_create_project(conn, "Identity")["id"]


# ---------------------------------------------------------------------- registry
def test_editorial_ledger_wins_over_version_and_filename_order(registry, registry_dir):
    served = [ref for ref in registry.handbooks if ref.guide_id == "brutal-martyr-ledger"]
    assert len(served) == 1
    assert served[0].slug == "the-served-edition"
    assert served[0].version == 2
    assert len(served[0].chapters) == 18
    assert [ref.slug for ref in registry.superseded] == ["a-first-edition"]


def test_registry_reads_the_website_normalisation(registry):
    assert "avoider" in registry.patterns  # "the-avoider" normalised
    assert "angry-one" in registry.patterns  # "the-angry-one" normalised
    served, reason = registry.resolve_guide("avoider", "brutal")
    assert served is not None and served.guide_id == "brutal-avoider-door", reason
    recovery, _ = registry.resolve_guide("avoider", "recovery")
    assert recovery is not None and recovery.guide_id == "recovery-avoider-door"
    assert registry.chapters("avoider", "brutal") == (1, 2, 3)
    assert registry.chapters("avoider", "recovery") == (1, 2)


def test_registry_snapshot_round_trips(registry, tmp_path):
    snapshot = tmp_path / "registry.json"
    snapshot.write_text(json.dumps(registry.to_dict()), encoding="utf-8")
    reloaded = identity.load_registry(snapshot)
    assert len(reloaded.handbooks) == len(registry.handbooks)
    assert reloaded.chapters("martyr", "brutal") == registry.chapters("martyr", "brutal")
    assert reloaded.source  # provenance of the manuscripts, not of the snapshot file


# ---------------------------------------------------------------------- clips
def test_stored_classification_resolves_through_normalisation(conn, project, registry):
    asset_id = _asset(
        conn, project, "x__angry-one-b02-v01.mp4", Path("/tmp/x/one.mp4"),
        pattern="The Angry One", guide="Satirical / Brutal", chapter="Ch.2",
    )
    clip = identity.classify_clip(
        conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone(), registry
    )
    assert clip.status == "resolved"
    assert clip.pattern_id == "angry-one"
    assert clip.method == "stored+filename"
    assert clip.chapter == 2


def test_filename_identity_is_resolved_but_labelled(conn, project, registry):
    asset_id = _asset(conn, project, "av-batch__prompt-3__the-avoider-b02-v41.mp4", Path("/tmp/x/two.mp4"))
    clip = identity.classify_clip(
        conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone(), registry
    )
    assert clip.status == "resolved"
    assert clip.method == "filename"
    assert clip.confidence == 0.8
    assert clip.version == 41
    assert "confirm by watching" in clip.reason


def test_unknown_pattern_is_a_proposal_not_a_mapping(conn, project, registry):
    asset_id = _asset(conn, project, "mar-b01.mp4", Path("/tmp/x/mar-b01.mp4"))
    clip = identity.classify_clip(
        conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone(), registry
    )
    assert clip.status == "unknown-pattern"
    assert clip.bucket == "review"
    assert [proposal.candidates for proposal in clip.proposals] == [("martyr",)]
    assert clip.proposals[0].confidence < 1.0


def test_ambiguous_code_is_not_picked(conn, project, registry):
    # "avo" prefixes both "avoider" and (here) nothing else; add a second candidate.
    extra = identity.HandbookRef(
        guide_id="brutal-avoidant", slug="avoidant", content_type="brutal-guide",
        pattern_ids=("avoidant",), chapters=(1,),
    )
    wide = identity.Registry(handbooks=registry.handbooks + (extra,))
    asset_id = _asset(conn, project, "avo-b01.mp4", Path("/tmp/x/avo-b01.mp4"))
    clip = identity.classify_clip(
        conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone(), wide
    )
    assert clip.status == "unknown-pattern"
    proposal = clip.proposals[0]
    assert proposal.status == "ambiguous"
    assert set(proposal.candidates) == {"avoider", "avoidant"}
    assert proposal.confidence == 0.0
    assert clip.bucket == "unknown"


def test_unknown_chapter_is_reported_not_shifted(conn, project, registry):
    asset_id = _asset(conn, project, "x__angry-one-b07-v01.mp4", Path("/tmp/x/a.mp4"), pattern="The Angry One")
    clip = identity.classify_clip(
        conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone(), registry
    )
    assert clip.status == "unknown-chapter"
    assert clip.chapter == 7  # not remapped to 6
    assert clip.manuscript_chapters == (1, 2, 3, 4, 5, 6)
    assert "never shifted" in clip.reason


def test_non_brutal_code_is_reported_without_inventing_a_handbook(conn, project, registry):
    asset_id = _asset(conn, project, "b4__prompt-1__the-angry-one-bs01-v01.mp4", Path("/tmp/x/b.mp4"))
    clip = identity.classify_clip(
        conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone(), registry
    )
    assert clip.status == "unknown-handbook"
    assert clip.pattern_id == "angry-one"
    assert clip.chapter == 1
    assert clip.raw_pattern == "the-angry-one"


def test_alias_must_be_confirmed_and_evidenced(conn, project, registry):
    asset_id = _asset(conn, project, "mar-b02.mp4", Path("/tmp/x/mar-b02.mp4"))
    row = conn.execute("SELECT * FROM asset WHERE id = ?", (asset_id,)).fetchone()
    assert registry.has_pattern("martyr")

    with pytest.raises(ValueError):
        identity.confirm_alias(conn, registry, "mar", "martyr", "")
    with pytest.raises(ValueError):
        identity.confirm_alias(conn, registry, "mar", "not-a-pattern", "watched folder")

    assert identity.classify_clip(row, registry, identity.aliases(conn)).status == "unknown-pattern"
    identity.confirm_alias(conn, registry, "mar", "martyr", "watched mar-b02 against martyr ch.2")
    clip = identity.classify_clip(row, registry, identity.aliases(conn))
    assert clip.status == "resolved"
    assert clip.pattern_id == "martyr"
    assert clip.method == "alias"
    assert identity.aliases(conn)["mar"]["pattern_id"] == "martyr"

    assert identity.revoke_alias(conn, "mar") is True
    assert identity.revoke_alias(conn, "mar") is False
    assert identity.classify_clip(row, registry, identity.aliases(conn)).status == "unknown-pattern"


# ---------------------------------------------------------------------- report
def test_review_report_lists_every_unresolved_identity(conn, project, registry):
    _asset(conn, project, "mar-b01.mp4", Path("/tmp/x/r1.mp4"))
    _asset(conn, project, "mar-b02.mp4", Path("/tmp/x/r2.mp4"))
    _asset(conn, project, "x__angry-one-b07-v01.mp4", Path("/tmp/x/r3.mp4"), pattern="The Angry One")
    _asset(conn, project, "x__angry-one-b01-v01.mp4", Path("/tmp/x/r4.mp4"), pattern="The Angry One")

    report = identity.review_report(conn, project, registry)
    assert report["totals"]["clips"] == 4
    assert report["totals"]["unknown_pattern_identities"] == 1
    assert report["unknown_patterns"][0]["code"] == "mar"
    assert report["unknown_patterns"][0]["clips"] == 2
    assert report["unknown_patterns"][0]["status"] == "candidate"
    assert report["unknown_patterns"][0]["proposed"][0]["pattern_id"] == "martyr"
    assert report["totals"]["unknown_chapter_identities"] == 1
    assert report["unknown_chapters"][0]["chapter"] == 7
    assert report["unknown_chapters"][0]["clips"] == 1
    assert report["totals"]["resolved"] == 1

    path = identity.write_report(report, Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent / "id.json")
    assert json.loads(path.read_text())["totals"] == report["totals"]


def test_report_uses_the_stored_registry_when_none_is_passed(conn, project, registry):
    identity.store_registry(conn, registry)
    _asset(conn, project, "mar-b01.mp4", Path("/tmp/x/s1.mp4"))
    report = identity.review_report(conn, project)
    assert report["registry"]["handbooks"] == len(registry.handbooks)
    assert report["unknown_patterns"][0]["clips"] == 1


def test_summary_counts_buckets_without_hiding_anything(conn, project, registry):
    _asset(conn, project, "x__angry-one-b01-v01.mp4", Path("/tmp/x/b1.mp4"), pattern="The Angry One")
    _asset(conn, project, "mar-b01.mp4", Path("/tmp/x/b2.mp4"))
    _asset(conn, project, "unparseable.mp4", Path("/tmp/x/b3.mp4"))
    summary = identity.classification_summary(conn, project, registry)
    assert summary["clips"] == 3
    assert summary["buckets"]["resolved"] == 1
    assert summary["buckets"]["review"] == 1
    assert summary["buckets"]["unknown"] == 1
    assert sum(summary["buckets"].values()) == summary["clips"]


def test_every_proposed_correction_shows_identity_evidence_and_confidence(conn, project, registry):
    """The report is the review document: no entry may be missing its justification."""
    _asset(conn, project, "mar-b01.mp4", Path("/tmp/x/q1.mp4"))
    _asset(conn, project, "x__angry-one-b07-v01.mp4", Path("/tmp/x/q2.mp4"), pattern="The Angry One")
    _asset(conn, project, "b4__prompt-1__the-angry-one-bs01-v01.mp4", Path("/tmp/x/q3.mp4"))
    report = identity.review_report(conn, project, registry)

    required = {"original_identity", "proposed", "evidence", "confidence", "status"}
    for group in ("unknown_patterns", "unknown_chapters", "unknown_handbooks"):
        for entry in report[group]:
            assert required <= set(entry), (group, entry.keys())
            assert entry["evidence"], entry
    for entry in report["ambiguous_handbooks"] + report["unidentified"]:
        assert required - {"proposed"} <= set(entry) or "proposed" in entry

    pattern = report["unknown_patterns"][0]
    assert pattern["proposed"][0]["pattern_id"] == "martyr"
    assert pattern["confidence"] == 0.5
    chapter = report["unknown_chapters"][0]
    assert chapter["proposed"] is None and chapter["status"] == "no-proposal"
