"""The library is permanently incremental: new folders arrive, old files come back.

These tests model the real sequence — import a folder, decide identities, lose a file, receive
an identical file in a later folder — and check that availability returns while every decision
stays exactly where it was.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from videostudio import coverage, db, identity, importer, locations, r2

KEY = "video/handbooks/angry-one/angry-one-b01-v01.mp4"


def _import(conn, project_id: str, folder: Path):
    root = db.add_root(conn, project_id, folder)
    stats = importer.Importer(
        conn, importer.ImportOptions(project_id=project_id, workers=1)
    ).run(root["id"])
    return root, stats


def _asset(conn, project_id: str, needle: str):
    return conn.execute(
        "SELECT * FROM asset WHERE project_id = ? AND filename LIKE ?", (project_id, f"%{needle}%")
    ).fetchone()


@pytest.fixture()
def project(conn):
    return db.get_or_create_project(conn, "Incremental")["id"]


def test_an_identical_file_in_a_later_folder_restores_availability_without_losing_decisions(
    conn, project, clip_factory, tmp_path
):
    first = tmp_path / "first"
    first.mkdir()
    shutil.copyfile(clip_factory("inc-a", 2.0), first / "angry-one-b01-v01.mp4")
    _import(conn, project, first)
    row = _asset(conn, project, "angry-one-b01")
    assert row is not None
    asset_id = str(row["id"])
    origin = Path(str(row["path"]))
    assert origin.is_file()

    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=asset_id, action="select",
        pattern_id="angry-one", handbook="brutal", chapter=1, evidence="watched",
    )
    coverage.choose(conn, project, pattern="Angry One", handbook="brutal", chapter=1, asset_id=asset_id)
    coverage.approve(conn, project, pattern="Angry One", handbook="brutal", chapter=1)
    assignment = conn.execute(
        "SELECT asset_id, status FROM chapter_assignment WHERE project_id = ? AND chapter = 1",
        (project,),
    ).fetchone()
    assert assignment["asset_id"] == asset_id and assignment["status"] == "approved"

    # The origin disappears (a disconnected drive, a moved folder) without any catalogue edit.
    origin.unlink()
    assert locations.playback_path(conn, asset_id, str(origin)) == ""
    state = locations.availability(conn, project)[asset_id]
    assert state["present"] is False

    second = tmp_path / "later"
    second.mkdir()
    # Byte-identical content (the clip factory returns the same cached file), new filename.
    shutil.copyfile(clip_factory("inc-a", 2.0), second / "copy-of-the-same-video.mp4")
    _root, stats = _import(conn, project, second)
    assert stats.copies_linked >= 1
    assert stats.restored_available >= 1

    restored = locations.availability(conn, project)[asset_id]
    assert restored["present"] is True
    assert restored["via_copy"] is True
    assert locations.playback_path(conn, asset_id, str(origin)).endswith("copy-of-the-same-video.mp4")

    # Decisions and the approval are untouched; the same asset id is still in force.
    assert identity.decisions(conn, project)[("asset", asset_id)]["chapter"] == 1
    still = conn.execute(
        "SELECT asset_id, status FROM chapter_assignment WHERE project_id = ? AND chapter = 1",
        (project,),
    ).fetchone()
    assert still["asset_id"] == asset_id and still["status"] == "approved"
    clip = next(c for c in identity.classify_clips(conn, project) if c.asset_id == asset_id)
    assert clip.decided_action == "select" and clip.decision is not None
    assert clip.decision["chapter"] == 1  # the decision outlived the missing file


def test_a_second_import_of_the_same_folder_is_idempotent(conn, project, clip_factory, tmp_path):
    folder = tmp_path / "batch"
    folder.mkdir()
    shutil.copyfile(clip_factory("inc-b", 2.0), folder / "angry-one-b02-v01.mp4")
    root, first = _import(conn, project, folder)
    assert first.assets_new == 1
    row = _asset(conn, project, "angry-one-b02")
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=str(row["id"]), action="select",
        pattern_id="angry-one", handbook="brutal", chapter=2, evidence="watched",
    )
    second = importer.Importer(
        conn, importer.ImportOptions(project_id=project, workers=1)
    ).run(root["id"])
    assert second.assets_new == 0
    assert second.assets_skipped >= 1
    assert conn.execute("SELECT COUNT(*) c FROM asset WHERE project_id = ?", (project,)).fetchone()["c"] == 1
    assert identity.decisions(conn, project)[("asset", str(row["id"]))]["chapter"] == 2


def test_different_videos_with_the_same_name_are_reported_not_merged(conn, project, clip_factory, tmp_path):
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    shutil.copyfile(clip_factory("inc-c1", 2.0, color="navy"), one / "chapter-one.mp4")
    shutil.copyfile(clip_factory("inc-c2", 2.0, color="red"), two / "chapter-one.mp4")
    _import(conn, project, one)
    _root, stats = _import(conn, project, two)
    assert stats.duplicate_names >= 1
    conflict = conn.execute(
        "SELECT summary, detail FROM conflict WHERE kind = 'duplicate_filename' ORDER BY created_at DESC"
    ).fetchone()
    assert conflict is not None and "chapter-one.mp4" in conflict["summary"]
    assert " | " in conflict["detail"]  # both paths are shown; nothing is auto-chosen
    assert conn.execute("SELECT COUNT(*) c FROM asset WHERE project_id = ?", (project,)).fetchone()["c"] == 2


def test_identical_bytes_at_another_path_are_linked_not_confused_with_a_different_video(
    conn, project, clip_factory, tmp_path
):
    one = tmp_path / "one"
    one.mkdir()
    shutil.copyfile(clip_factory("inc-d", 2.0), one / "angry-one-b01-v01.mp4")
    _import(conn, project, one)
    row = _asset(conn, project, "angry-one-b01")
    asset_id = str(row["id"])
    Path(str(row["path"])).unlink()

    # Same filename, different bytes: must never be linked as a returning copy.
    other = tmp_path / "other"
    other.mkdir()
    shutil.copyfile(clip_factory("inc-e", 2.0, color="purple"), other / "angry-one-b01-v01.mp4")
    _import(conn, project, other)
    assert locations.availability(conn, project)[asset_id]["present"] is False
    assert locations.playback_path(conn, asset_id, str(row["path"])) == ""


def test_a_failed_r2_sync_or_rejected_action_does_not_erase_decisions(conn, project, clip_factory, tmp_path):
    folder = tmp_path / "batch"
    folder.mkdir()
    shutil.copyfile(clip_factory("inc-f", 2.0), folder / "defensive-one-b03-v01.mp4")
    _import(conn, project, folder)
    row = _asset(conn, project, "defensive-one-b03")
    identity.record_decision(
        conn, project, subject_kind="asset", subject_id=str(row["id"]), action="select",
        pattern_id="defensive-one", handbook="brutal", chapter=3, evidence="heading",
    )
    # A sync that returns nothing (no credentials, empty bucket listing) is not a deletion.
    r2.reconcile_objects(conn, [], bucket="bodysignal-media", project_id=project)
    assert identity.decisions(conn, project)[("asset", str(row["id"]))]["chapter"] == 3

    with pytest.raises(coverage.CoverageError):
        coverage.choose(
            conn, project, pattern="Angry One", handbook="brutal", chapter=1,
            r2_key="video/handbooks/angry-one/angry-one-b99-v01.mp4",
        )
    assert identity.decisions(conn, project)[("asset", str(row["id"]))]["chapter"] == 3


def test_playback_prefers_the_origin_then_a_present_copy(conn, project, tmp_path):
    asset_id = db.new_id()
    origin = tmp_path / "origin" / "clip.mp4"
    copy = tmp_path / "copy" / "clip.mp4"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"identical")
    now = db.utc_now()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns, sha256,"
        " imported_at, updated_at) VALUES (?, ?, ?, 'clip.mp4', 'clip.mp4', 9, 1, 'abc', ?, ?)",
        (asset_id, project, str(origin), now, now),
    )
    conn.commit()
    assert locations.playback_path(conn, asset_id, str(origin)) == ""
    locations.link_copy(conn, asset_id, str(copy), "abc")
    assert locations.playback_path(conn, asset_id, str(origin)) == str(copy)
    origin.parent.mkdir()
    origin.write_bytes(b"identical")
    assert locations.playback_path(conn, asset_id, str(origin)) == str(origin)
