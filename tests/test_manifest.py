"""Versioned web-app manifest: full export, validation, delta and merge previews."""

from __future__ import annotations

import json

import pytest

from videostudio import coverage, db, manifest, r2


def _project(conn, name="Bodysignal"):
    return str(db.get_or_create_project(conn, name)["id"])


def _asset(
    conn,
    project_id,
    *,
    pattern="Angry One",
    guide="Brutal",
    chapter="Chapter 4: The Fuse",
    review="approved",
    key="video/handbooks/angry-one/angry-one-b04-v01.mp4",
    filename="angry-one-b04-v01.mp4",
    duration=10.0,
):
    now = db.utc_now()
    asset_id = db.new_id()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " pattern, guide, chapter, review_status, r2_key, r2_status, duration_s, width, height,"
        " imported_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 10, 0, ?, ?, ?, ?, ?, 'uploaded', ?, 704, 720, ?, ?)",
        (
            asset_id, project_id, f"/clips/{asset_id}.mp4", f"{asset_id}.mp4", filename,
            pattern, guide, chapter, review, key, duration, now, now,
        ),
    )
    conn.commit()
    return asset_id


def test_full_manifest_contains_only_approved_r2_assignments(conn):
    project = _project(conn)
    good = _asset(conn, project)
    _asset(conn, project, review="imported", filename="draft-b04.mp4")
    _asset(conn, project, pattern="No Key", key="", filename="nokey-b04.mp4")
    build = manifest.build_manifest(conn, project, bucket="bodysignal-media", prefix="video/handbooks/")
    payload = build.payload
    assert manifest.validate_manifest(payload) == []
    assert len(payload["assignments"]) == 1
    assignment = payload["assignments"][0]
    assert assignment["asset_id"] == good
    assert assignment["pattern_id"] == "angry-one"
    assert assignment["handbook_type"] == "brutal"
    assert assignment["chapter_id"] == 4
    assert assignment["version"] == 1
    assert assignment["r2_key"] == "video/handbooks/angry-one/angry-one-b04-v01.mp4"
    assert assignment["approval"]["status"] == "approved"
    assert payload["summary"]["skipped"] >= 1
    assert payload["checksum"].startswith("sha256:")


def test_checksum_and_shape_validation_rejects_tampering(conn):
    project = _project(conn)
    _asset(conn, project)
    payload = manifest.build_manifest(conn, project).payload
    payload["assignments"][0]["r2_key"] = "video/handbooks/other/other-b04-v01.mp4"
    problems = manifest.validate_manifest(payload)
    assert any("checksum" in problem for problem in problems)


def test_duplicate_identity_is_reported(conn):
    project = _project(conn)
    _asset(conn, project, key="video/handbooks/a/a-b04-v01.mp4")
    _asset(
        conn, project, key="video/handbooks/b/b-b04-v01.mp4",
        filename="second-b04-v01.mp4",
    )
    payload = manifest.build_manifest(conn, project).payload
    assert len(payload["assignments"]) == 1
    assert any(entry["reason"].startswith("duplicate-of") for entry in payload["skipped"])
    assert manifest.validate_manifest(payload) == []


def test_delta_exports_changes_and_removals_only(conn):
    project = _project(conn)
    first = _asset(conn, project)
    payload = manifest.build_manifest(conn, project).payload
    manifest.remember(conn, project, payload)

    # One approved clip changes version, one disappears (unapproved), one stays identical.
    conn.execute(
        "UPDATE asset SET r2_key = 'video/handbooks/angry-one/angry-one-b04-v02.mp4' WHERE id = ?",
        (first,),
    )
    second = _asset(
        conn, project, pattern="Controller", guide="Recovery", chapter="Chapter 1: Stillness",
        key="video/handbooks/controller/controller-r01-v01.mp4",
        filename="controller-r01-v01.mp4",
    )
    conn.commit()
    base = manifest.build_manifest(conn, project).payload
    manifest.remember(conn, project, base)
    conn.execute("UPDATE asset SET review_status = 'imported' WHERE id = ?", (second,))
    conn.commit()

    delta = manifest.build_manifest(conn, project, delta=True).payload
    assert delta["mode"] == "delta"
    assert delta["assignments"] == []
    assert [item["r2_key"] for item in delta["removals"]] == [
        "video/handbooks/controller/controller-r01-v01.mp4"
    ]
    assert delta["changes"]["removed"] == ["controller:recovery:1"]

    base2 = manifest.build_manifest(conn, project).payload
    manifest.remember(conn, project, base2)
    conn.execute(
        "UPDATE asset SET r2_key = 'video/handbooks/angry-one/angry-one-b04-v03.mp4' WHERE id = ?",
        (first,),
    )
    conn.commit()
    changed = manifest.build_manifest(conn, project, delta=True).payload
    assert len(changed["assignments"]) == 1
    assert changed["assignments"][0]["version"] == 3
    assert changed["changes"]["changed"] == ["angry-one:brutal:4"]
    assert changed["changes"]["unchanged"] == 0


def test_web_merge_preview_never_touches_absent_entries(conn):
    project = _project(conn)
    _asset(conn, project)
    payload = manifest.build_manifest(conn, project).payload
    existing = {
        "angry-one:brutal:4": {
            "pattern_id": "angry-one",
            "handbook_type": "brutal",
            "chapter_id": 4,
            "asset_id": "old",
            "r2_key": "video/handbooks/angry-one/angry-one-b04-v00.mp4",
            "version": 0,
            "approval": {"status": "approved"},
            "curated_title": "Keep me",
        },
        "unrelated:brutal:9": {
            "pattern_id": "unrelated", "handbook_type": "brutal", "chapter_id": 9,
            "asset_id": "u", "r2_key": "video/handbooks/unrelated/unrelated-b09-v01.mp4",
            "approval": {"status": "approved"},
        },
    }
    plan = manifest.import_plan(payload, existing)
    assert len(plan["updates"]) == 1
    assert plan["additions"] == []
    assert plan["untouched"] == 1
    assert plan["removals"] == []


def test_write_and_validate_round_trip(conn, tmp_path):
    project = _project(conn)
    _asset(conn, project)
    payload = manifest.build_manifest(conn, project).payload
    target = manifest.write_manifest(tmp_path / "manifest.json", payload)
    loaded = manifest.load_manifest(target)
    assert loaded["checksum"] == payload["checksum"]
    assert json.loads(target.read_text())["kind"] == manifest.MANIFEST_KIND
    with pytest.raises(manifest.ManifestError):
        manifest.write_manifest(tmp_path / "bad.json", {"kind": "nope"})


def test_chapter_approval_by_key_borrows_the_matched_clip_metadata(conn):
    """A chapter approved by key exports once, with metadata, and is not also "skipped"."""
    project = _project(conn)
    clip = _asset(conn, project, review="imported", duration=41.2)
    key = "video/handbooks/angry-one/angry-one-b04-v01.mp4"
    r2.reconcile_objects(
        conn,
        [r2.R2Object(key=key, size_bytes=10, ref=r2.parse_handbook_filename(key))],
        bucket="bodysignal-media",
        project_id=project,
    )
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=4, r2_key=key)
    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=4)

    payload = manifest.build_manifest(conn, project).payload
    assert manifest.validate_manifest(payload) == []
    assert len(payload["assignments"]) == 1
    assignment = payload["assignments"][0]
    assert assignment["asset_id"] == clip
    assert assignment["chapter_label"] == "Chapter 4: The Fuse"
    assert assignment["duration_s"] == 41.2
    assert (assignment["width"], assignment["height"]) == (704, 720)
    assert payload["skipped"] == []


def test_projects_never_share_assignments(conn):
    alpha = _project(conn, "Alpha")
    beta = _project(conn, "Beta")
    _asset(conn, alpha)
    assert len(manifest.build_manifest(conn, alpha).payload["assignments"]) == 1
    assert manifest.build_manifest(conn, beta).payload["assignments"] == []
