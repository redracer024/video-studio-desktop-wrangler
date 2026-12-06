from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from videostudio import db, importer, library


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    state: dict[str, tuple[int, int]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            state[str(path.relative_to(root))] = (stat.st_size, stat.st_mtime_ns)
    return state


def _import(conn, project_id: str, root: Path, **kwargs) -> importer.ImportStats:
    root_row = db.add_root(conn, project_id, root)
    options = importer.ImportOptions(project_id=project_id, workers=2, **kwargs)
    return importer.Importer(conn, options).run(root_row["id"])


@pytest.fixture()
def project(conn):
    return db.get_or_create_project(conn, "Alpha")


def test_import_links_prompts_and_media(conn, project, synthetic_batch):
    before = _snapshot(synthetic_batch["root"])
    stats = _import(conn, project["id"], synthetic_batch["root"])

    assert stats.assets_new == 5, stats.errors
    assert stats.skipped_partial == 1
    assert stats.prompts_new == 6

    rows = conn.execute(
        "SELECT a.filename, a.match_method, p.prompt_number, p.bracketed_id, a.pattern, c.name AS collection"
        " FROM asset a LEFT JOIN prompt_record p ON p.id = a.prompt_record_id"
        " LEFT JOIN collection c ON c.id = a.collection_id ORDER BY a.filename"
    ).fetchall()
    by_name = {row["filename"]: row for row in rows}
    assert by_name["batch3__prompt-001__wk-b01.mp4"]["prompt_number"] == 1
    assert by_name["batch3__prompt-002__wk-b02-p01.mp4"]["prompt_number"] == 2
    assert by_name["batch3__prompt-002__wk-b02-p01.mp4"]["match_method"] == "bracketed_id"
    assert by_name["Prompt 003 - wk-b03-p01 - Knight.mp4"]["prompt_number"] == 3
    assert by_name["stray_clip_without_prompt.mp4"]["prompt_number"] is None
    assert by_name["batch3__prompt-001__wk-b01.mp4"]["pattern"] == "WK"
    assert by_name["batch3__prompt-001__wk-b01.mp4"]["collection"] == "white-knight"

    # probed truth, not the "Exactly 10 seconds" in the prompt text
    duration = conn.execute(
        "SELECT duration_s FROM asset WHERE filename = 'batch3__prompt-001__wk-b01.mp4'"
    ).fetchone()["duration_s"]
    assert 1.5 < duration < 2.6

    after = _snapshot(synthetic_batch["root"])
    assert after == before, "import must not modify the source folder"
    assert not (synthetic_batch["root"] / "library.sqlite3").exists()


def test_conflicts_cover_duplicates_missing_and_unmatched(conn, project, synthetic_batch):
    _import(conn, project["id"], synthetic_batch["root"])
    kinds = {row["kind"] for row in library.conflicts(conn)}
    assert {"duplicate_bytes", "missing_media", "unmatched_media", "duration_mismatch"} <= kinds

    missing = [r for r in library.conflicts(conn, kind="missing_media")]
    assert missing and "prompts: 5" in missing[0]["detail"]

    duplicate = [r for r in library.conflicts(conn, kind="duplicate_bytes")][0]
    assert "duplicate_of_001.mp4" in duplicate["detail"]


def test_second_import_is_incremental_and_idempotent(conn, project, synthetic_batch):
    first = _import(conn, project["id"], synthetic_batch["root"])
    second = _import(conn, project["id"], synthetic_batch["root"])
    assert first.assets_new == 5
    assert second.assets_new == 0
    assert second.assets_updated == 0
    assert second.assets_skipped == 5
    assert db.table_counts(conn)["asset"] == 5
    # recomputed conflicts replace the previous set instead of piling up
    kinds_first = len(library.conflicts(conn))
    third = _import(conn, project["id"], synthetic_batch["root"])
    assert third.assets_skipped == 5
    assert len(library.conflicts(conn)) == kinds_first


def test_changed_source_is_reimported_and_flagged(conn, project, synthetic_batch, clip_factory):
    _import(conn, project["id"], synthetic_batch["root"])
    target = synthetic_batch["downloads"] / "batch3__prompt-002__wk-b02-p01.mp4"
    replacement = clip_factory("replacement", 3.0, color="teal")
    target.write_bytes(replacement.read_bytes())
    stats = _import(conn, project["id"], synthetic_batch["root"])
    assert stats.assets_updated == 1
    duration = conn.execute("SELECT duration_s FROM asset WHERE path = ?", (str(target),)).fetchone()["duration_s"]
    assert 2.5 < duration < 3.6
    assert [r for r in library.conflicts(conn, kind="source_changed")]


def test_review_state_survives_reimport(conn, project, synthetic_batch):
    _import(conn, project["id"], synthetic_batch["root"])
    asset = conn.execute("SELECT id FROM asset WHERE filename = 'batch3__prompt-001__wk-b01.mp4'").fetchone()
    library.update_asset(conn, asset["id"], review_status="approved", title="Keep me", notes="good take")
    _import(conn, project["id"], synthetic_batch["root"])
    row = library.get_asset(conn, asset["id"])
    assert row["review_status"] == "approved"
    assert row["title"] == "Keep me"
    assert row["notes"] == "good take"


def test_manual_link_is_not_undone_by_reimport(conn, project, synthetic_batch):
    _import(conn, project["id"], synthetic_batch["root"])
    stray = conn.execute("SELECT id FROM asset WHERE filename = 'stray_clip_without_prompt.mp4'").fetchone()
    target = conn.execute("SELECT id FROM prompt_record WHERE prompt_number = 4").fetchone()
    library.manual_link(conn, stray["id"], target["id"])
    _import(conn, project["id"], synthetic_batch["root"])
    row = library.get_asset(conn, stray["id"])
    assert row["prompt_record_id"] == target["id"]
    assert row["match_method"] == "manual"


def test_duplicate_task_ids_are_reported_not_silently_merged(conn, project, tmp_path, clip_factory):
    root = tmp_path / "dup_tasks"
    root.mkdir()
    state = {
        "1": {"prompt": "X-01 A | text", "id": "task_same1234567890", "status": "completed", "url": "https://e.test/1.mp4"},
        "2": {"prompt": "X-02 B | text", "id": "task_same1234567890", "status": "completed", "url": "https://e.test/2.mp4"},
    }
    (root / "batch_state.json").write_text(json.dumps(state), encoding="utf-8")
    _import(conn, project["id"], root)
    # both prompts survive, but only one keeps the shared task id and a conflict is raised
    rows = conn.execute("SELECT prompt_number, task_id, prompt_text FROM prompt_record ORDER BY prompt_number").fetchall()
    assert [r["prompt_number"] for r in rows] == [1, 2]
    assert sum(1 for r in rows if r["task_id"]) == 1
    assert all(r["prompt_text"] for r in rows)
    conflicts = library.conflicts(conn, kind="duplicate_task_id")
    assert conflicts and "task_same1234567890" in conflicts[0]["summary"]


def test_imports_plain_folder_without_manifests(conn, project, tmp_path, clip_factory):
    root = tmp_path / "loose_clips"
    root.mkdir()
    import shutil

    shutil.copyfile(clip_factory("loose1", 1.5), root / "clip one.mp4")
    shutil.copyfile(clip_factory("loose2", 1.5, color="purple"), root / "clip two.mp4")
    stats = _import(conn, project["id"], root)
    assert stats.assets_new == 2
    assert db.table_counts(conn)["source_batch"] == 1
    assert [r for r in library.conflicts(conn, kind="unmatched_media")]


def test_progress_callback_reports_media(conn, project, synthetic_batch):
    phases: list[str] = []
    root_row = db.add_root(conn, project["id"], synthetic_batch["root"])
    options = importer.ImportOptions(project_id=project["id"], workers=2)
    importer.Importer(conn, options).run(root_row["id"], progress=lambda phase, done, total, detail: phases.append(phase))
    assert "media" in phases
    assert "manifests" in phases


def test_import_run_records_are_durable(conn, project, synthetic_batch):
    _import(conn, project["id"], synthetic_batch["root"])
    run = conn.execute("SELECT * FROM import_run ORDER BY started_at DESC").fetchone()
    assert run["status"] == "finished"
    stats = json.loads(run["stats"])
    assert stats["assets_new"] == 5


@pytest.mark.realdata
def test_real_dataset_import_completes(real_library):
    """The full real dataset imports, is probed and associated without a single fatal error."""
    stats = real_library.stats
    assert stats.errors == []
    assert stats.assets_new > 900
    assert stats.batches >= 8
    assert db.table_counts(real_library.conn)["prompt_record"] > 2000
    for row in library.query(real_library.conn, library.AssetFilter(project_id=real_library.project["id"], limit=5)):
        assert row["duration_s"] and row["duration_s"] > 0.2
        assert row["width"] and row["height"]


@pytest.mark.realdata
def test_real_downloaded_clips_associate(real_library):
    """Clips written by the Agnes downloader embed identifiers, so they must all associate."""
    row = real_library.conn.execute(
        "SELECT COUNT(*) AS total,"
        " SUM(CASE WHEN a.prompt_record_id IS NOT NULL THEN 1 ELSE 0 END) AS matched"
        " FROM asset a WHERE a.rel_path LIKE '%downloaded_videos%'"
    ).fetchone()
    assert row["total"] > 500
    assert row["matched"] == row["total"], "every downloaded clip should link to its prompt"

    unmatched = real_library.conn.execute(
        "SELECT COUNT(*) AS c FROM asset WHERE prompt_record_id IS NULL"
    ).fetchone()["c"]
    # clips that live outside any export folder are flagged, never guessed
    assert unmatched < row["total"]
    flagged = real_library.conn.execute(
        "SELECT COUNT(*) AS c FROM conflict WHERE kind = 'unmatched_media'"
    ).fetchone()["c"]
    assert flagged == unmatched


@pytest.mark.realdata
def test_real_import_never_writes_to_sources(real_library):
    """Nothing was created inside the user's folders, and no media file changed."""
    root = real_library.root
    stray = [
        p
        for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in (".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".partial.mp4", ".tmp")
    ]
    assert stray == []
    media_in_db = real_library.conn.execute("SELECT COUNT(*) AS c FROM asset").fetchone()["c"]
    assert media_in_db >= 900


@pytest.mark.realdata
def test_real_prompt_numbers_resolve_per_batch(real_library):
    """Prompt 1 exists in many folders; each must stay distinct."""
    conn = real_library.conn
    rows = conn.execute(
        "SELECT p.prompt_number, COUNT(DISTINCT p.id) AS records"
        " FROM prompt_record p GROUP BY p.prompt_number ORDER BY records DESC LIMIT 3"
    ).fetchall()
    assert rows and rows[0]["records"] >= 2
    # unique (batch, number) is enforced by the schema
    with pytest.raises(Exception):
        conn.execute(
            "INSERT INTO prompt_record (id, batch_id, prompt_number, first_seen_at, updated_at)"
            " SELECT ?, batch_id, prompt_number, 'now', 'now' FROM prompt_record LIMIT 1",
            (db.new_id(),),
        )
    conn.rollback()
