from __future__ import annotations

import csv
import io
import json

import pytest

from videostudio import db, importer, library


@pytest.fixture()
def seeded(conn, tmp_path, clip_factory, synthetic_batch):
    project = db.get_or_create_project(conn, "Alpha")
    root_row = db.add_root(conn, project["id"], synthetic_batch["root"])
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root_row["id"])
    return project, conn


def test_filters_by_status_pattern_and_search(seeded):
    project, conn = seeded
    all_rows = library.query(conn, library.AssetFilter(project_id=project["id"]))
    assert len(all_rows) == 5

    assert library.count(conn, library.AssetFilter(project_id=project["id"], unmatched_only=True)) == 2
    assert library.count(conn, library.AssetFilter(project_id=project["id"], pattern="WK")) == 3
    searched = library.query(conn, library.AssetFilter(project_id=project["id"], search="moat"))
    assert [r["filename"] for r in searched] == ["batch3__prompt-002__wk-b02-p01.mp4"]
    vertical = library.query(conn, library.AssetFilter(project_id=project["id"], aspect="vertical"))
    assert len(vertical) == 5
    short = library.query(conn, library.AssetFilter(project_id=project["id"], max_duration=2.5))
    assert len(short) == 5


def test_status_counts_and_review_transitions(seeded):
    project, conn = seeded
    row = library.query(conn, library.AssetFilter(project_id=project["id"], limit=1))[0]
    library.update_asset(conn, row["id"], review_status="approved", title="Hero shot")
    counts = library.status_counts(conn, project["id"])
    assert counts.get("approved") == 1
    approved = library.query(conn, library.AssetFilter(project_id=project["id"], approved_only=True))
    assert [r["id"] for r in approved] == [row["id"]]
    assert library.title_fallback(approved[0]) == "Hero shot"


def test_tags_roundtrip(seeded):
    project, conn = seeded
    row = library.query(conn, library.AssetFilter(project_id=project["id"], limit=1))[0]
    library.set_tags(conn, row["id"], ["recovery", "brutal"])
    assert library.tags_for(conn, row["id"]) == ["brutal", "recovery"]
    tagged = library.query(conn, library.AssetFilter(project_id=project["id"], tag="brutal"))
    assert [r["id"] for r in tagged] == [row["id"]]
    library.set_tags(conn, row["id"], [], kind="tag")
    assert library.tags_for(conn, row["id"]) == []


def test_platform_text_round_trip_and_limits(seeded):
    project, conn = seeded
    row = library.query(conn, library.AssetFilter(project_id=project["id"], limit=1))[0]
    library.set_platform_text(conn, row["id"], "youtube", title="Moat hero", description="A short")
    stored = library.platform_text(conn, row["id"])
    assert stored["youtube"] == {"title": "Moat hero", "description": "A short"}
    # Saving again replaces the override instead of creating a second row.
    library.set_platform_text(conn, row["id"], "youtube", title="Moat hero v2", description="")
    assert library.platform_text(conn, row["id"])["youtube"]["title"] == "Moat hero v2"

    with pytest.raises(ValueError, match="100 characters"):
        library.set_platform_text(conn, row["id"], "youtube", title="x" * 101)
    with pytest.raises(ValueError, match="2200 characters"):
        library.set_platform_text(conn, row["id"], "tiktok", description="x" * 2201)
    with pytest.raises(ValueError, match="unknown platform"):
        library.set_platform_text(conn, row["id"], "myspace", title="old")


def test_public_title_and_series_are_editable(seeded):
    project, conn = seeded
    row = library.query(conn, library.AssetFilter(project_id=project["id"], limit=1))[0]
    library.update_asset(
        conn,
        row["id"],
        title="internal label",
        public_title="What viewers see",
        series="Drawbridge",
        chapter="2",
        caption="Watch the knight lower it.",
    )
    updated = library.get_asset(conn, row["id"])
    assert updated["public_title"] == "What viewers see"
    assert updated["series"] == "Drawbridge"
    assert updated["chapter"] == "2"
    assert updated["caption"] == "Watch the knight lower it."
    assert library.publish_title(updated) == "What viewers see"
    library.update_asset(conn, row["id"], public_title="")
    assert library.publish_title(library.get_asset(conn, row["id"])) == "internal label"


def test_seeded_shuffle_is_reproducible(seeded):
    project, conn = seeded
    first = [r["id"] for r in library.query(conn, library.AssetFilter(project_id=project["id"], sort="random_seeded", seed=7))]
    second = [r["id"] for r in library.query(conn, library.AssetFilter(project_id=project["id"], sort="random_seeded", seed=7))]
    assert first == second
    assert sorted(first) == sorted(r["id"] for r in library.query(conn, library.AssetFilter(project_id=project["id"])))


def test_neighbors_and_pattern_pool(seeded):
    project, conn = seeded
    filt = library.AssetFilter(project_id=project["id"], sort="filename")
    rows = library.query(conn, filt)
    middle = rows[2]
    previous, following = library.neighbors(conn, filt, middle["id"])
    assert previous["id"] == rows[1]["id"]
    assert following["id"] == rows[3]["id"]
    first_prev, _ = library.neighbors(conn, filt, rows[0]["id"])
    assert first_prev is None
    pool = library.pattern_pool(conn, filt, middle["id"])
    assert all(r["pattern"] == middle["pattern"] for r in pool)


def test_manual_link_resolves_unmatched_conflict(seeded):
    project, conn = seeded
    stray = conn.execute("SELECT id FROM asset WHERE filename = 'stray_clip_without_prompt.mp4'").fetchone()
    prompt = conn.execute("SELECT id FROM prompt_record WHERE prompt_number = 4").fetchone()
    library.manual_link(conn, stray["id"], prompt["id"])
    linked = library.get_asset(conn, stray["id"])
    assert linked["prompt_number"] == 4
    assert linked["match_method"] == "manual"
    assert not [c for c in library.conflicts(conn, kind="unmatched_media") if c["asset_id"] == stray["id"]]


def test_conflict_resolution(seeded):
    project, conn = seeded
    open_conflicts = library.conflicts(conn)
    assert open_conflicts
    library.resolve_conflict(conn, open_conflicts[0]["id"], "checked")
    remaining = library.conflicts(conn)
    assert len(remaining) == len(open_conflicts) - 1
    assert library.conflicts(conn, include_resolved=True)


def test_metadata_export_json_and_csv(seeded):
    project, conn = seeded
    filt = library.AssetFilter(project_id=project["id"])
    from pathlib import Path

    json_path = library.write_metadata(conn, filt, Path("/tmp") / "vs_export.json")
    payload = json.loads(json_path.read_text())
    assert len(payload) == 5
    assert {"path", "sha256", "prompt_text", "batch_label"} <= set(payload[0])

    csv_path = library.write_metadata(conn, filt, Path("/tmp") / "vs_export.csv", fmt="csv")
    reader = csv.DictReader(io.StringIO(csv_path.read_text()))
    rows = list(reader)
    assert len(rows) == 5
    assert rows[0]["filename"]
