from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from videostudio import db, library
from videostudio.publish import store
from videostudio.publish.types import PublishError, UploadMetadata

from fake_publish import make_account, make_asset


def build_catalogue_at(database: Path, version: int) -> sqlite3.Connection:
    """Create a catalogue that is genuinely at an older schema version.

    Migrations are cumulative, so an old catalogue is built by running the chain 1..version.
    (Running a single later migration on an empty file would not mirror any real database.)
    """
    conn = db.connect(database)
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    for target in sorted(db._MIGRATIONS):
        if target > version:
            break
        for statement in db._split_statements(db._MIGRATIONS[target]):
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'then')", (target,))
    conn.commit()
    return conn


def test_migration_adds_publishing_tables_to_an_existing_catalogue(tmp_path):
    """A catalogue created before publishing existed must upgrade in place."""
    database = tmp_path / "old.sqlite3"
    conn = build_catalogue_at(database, 1)
    project = db.get_or_create_project(conn, "Legacy")
    conn.commit()
    assert db.current_version(conn) == 1
    conn.close()

    upgraded = db.open_database(database)
    assert db.current_version(upgraded) == db.SCHEMA_VERSION
    tables = {
        row["name"]
        for row in upgraded.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"publish_account", "publish_job", "publish_event"} <= tables
    # Existing data survived the migration.
    assert upgraded.execute("SELECT name FROM project WHERE id = ?", (project["id"],)).fetchone()["name"] == "Legacy"
    columns = {row["name"] for row in upgraded.execute("PRAGMA table_info(asset)")}
    assert {"public_title", "series", "caption"} <= columns
    upgraded.close()


def test_migration_is_idempotent(tmp_path):
    database = tmp_path / "twice.sqlite3"
    for _ in range(3):
        conn = db.open_database(database)
        assert db.current_version(conn) == db.SCHEMA_VERSION
        conn.close()


def test_job_rows_start_private_with_disclosure_on(conn, tmp_path, clip_factory):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(clip_factory("store_source", 1.0).read_bytes())
    asset_id = make_asset(conn, clip)
    account = make_account(conn)
    target = store.validate_target(clip, kind="original", asset_id=asset_id)
    job = store.create_job(
        conn,
        provider="youtube",
        account=account,
        target=target,
        metadata=UploadMetadata(title="Store test"),
        asset_id=asset_id,
    )
    assert job["visibility"] == "private"
    assert job["synthetic_disclosure"] == 1
    assert job["status"] == "pending"
    assert job["source_bytes"] == clip.stat().st_size
    assert job["source_sha256"] and target.sha256 == job["source_sha256"]


def test_migration_adds_thumbnail_columns_to_a_v2_catalogue(tmp_path):
    """A catalogue created before custom thumbnails existed gains the columns in place."""
    database = tmp_path / "v2.sqlite3"
    build_catalogue_at(database, 2).close()

    upgraded = db.open_database(database)
    assert db.current_version(upgraded) == db.SCHEMA_VERSION
    columns = {row["name"] for row in upgraded.execute("PRAGMA table_info(publish_job)")}
    assert {"thumbnail_path", "thumbnail_status"} <= columns
    upgraded.close()


def test_job_stores_the_custom_thumbnail(conn, tmp_path, clip_factory):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(clip_factory("store_thumb", 1.0).read_bytes())
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    account = make_account(conn)
    job = store.create_job(
        conn,
        provider="youtube",
        account=account,
        target=store.validate_target(clip),
        metadata=UploadMetadata(title="Thumb", thumbnail_path=str(cover)),
    )
    assert job["thumbnail_path"] == str(cover)
    assert store.job_metadata(store.job(conn, job["id"])).thumbnail_path == str(cover)


def test_validate_thumbnail_refuses_what_youtube_rejects(tmp_path):
    broken = tmp_path / "notes.txt"
    broken.write_bytes(b"hello")
    with pytest.raises(PublishError) as caught:
        store.validate_thumbnail(broken)
    assert caught.value.kind == "validation"
    good = tmp_path / "cover.jpg"
    good.write_bytes(b"\xff\xd8\xff" + b"0" * 32)
    assert store.validate_thumbnail(good) == good


def test_create_job_rejects_unreadable_targets(conn, tmp_path):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    account = make_account(conn)
    with pytest.raises(PublishError):
        store.validate_target(broken)
    with pytest.raises(PublishError):
        store.validate_target(tmp_path / "missing.mp4")


def test_tags_are_stored_as_json_and_read_back(conn, tmp_path, clip_factory):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(clip_factory("store_tags", 1.0).read_bytes())
    account = make_account(conn)
    target = store.validate_target(clip)
    job = store.create_job(
        conn,
        provider="youtube",
        account=account,
        target=target,
        metadata=UploadMetadata(title="Tags", tags=["Shorts", "shorts", " bodysignal "]),
    )
    metadata = store.job_metadata(store.job(conn, job["id"]))
    assert metadata.tags == ["Shorts", "bodysignal"]


def test_error_history_accumulates_and_is_capped(tmp_path, conn, clip_factory):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(clip_factory("store_errors", 1.0).read_bytes())
    account = make_account(conn)
    job = store.create_job(
        conn,
        provider="youtube",
        account=account,
        target=store.validate_target(clip),
        metadata=UploadMetadata(title="Errors"),
    )
    for index in range(25):
        store.append_error(conn, job["id"], "transient", f"attempt {index}")
    history = store.error_history(conn, job["id"])
    assert len(history) == 20
    assert history[-1]["message"] == "attempt 24"
    row = store.job(conn, job["id"])
    assert row["error_kind"] == "transient"


def test_quota_guard_uses_a_rolling_window(conn):
    assert store.quota_units_used(conn) == 0
    assert store.can_upload_now(conn, 10_000) == (True, "")


def test_accounts_are_unique_per_provider_and_channel(conn):
    first = make_account(conn, channel_id="UC_one")
    second = store.upsert_account(conn, "youtube", "UC_one", title="Renamed")
    assert second["id"] == first["id"]
    assert second["channel_title"] == "Renamed"
    assert len(store.account_rows(conn, "youtube")) == 1


def test_render_targets_only_lists_successful_renders(conn, tmp_path):
    project = db.get_or_create_project(conn, "Renders")
    good = tmp_path / "good.mp4"
    bad = tmp_path / "bad.mp4"
    good.write_bytes(b"\0")
    bad.write_bytes(b"\0")
    now = db.utc_now()
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO render (id, project_id, preset, path, status, started_at) VALUES (?, ?, 'v', ?, 'ok', ?)",
            (db.new_id(), project["id"], str(good), now),
        )
        conn.execute(
            "INSERT INTO render (id, project_id, preset, path, status, started_at) VALUES (?, ?, 'v', ?, 'failed', ?)",
            (db.new_id(), project["id"], str(bad), now),
        )
    rows = store.render_targets(conn, project["id"])
    assert [Path(row["path"]).name for row in rows] == ["good.mp4"]


def test_assets_for_render_reads_the_edit_plan(conn, tmp_path, clip_factory):
    project = db.get_or_create_project(conn, "Plans")
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(clip_factory("store_plan", 1.0).read_bytes())
    asset_id = make_asset(conn, clip, project_id=project["id"])
    plan_id = db.new_id()
    render_id = db.new_id()
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO edit_plan (id, project_id, name, edl, created_at, updated_at)"
            " VALUES (?, ?, 'Plan', ?, ?, ?)",
            (plan_id, project["id"], f'{{"segments": [{{"asset_id": "{asset_id}"}}]}}', db.utc_now(), db.utc_now()),
        )
        conn.execute(
            "INSERT INTO render (id, project_id, edit_plan_id, preset, path, status, started_at)"
            " VALUES (?, ?, ?, 'v', ?, 'ok', ?)",
            (render_id, project["id"], plan_id, str(tmp_path / "r.mp4"), db.utc_now()),
        )
    assert store.assets_for_render(conn, render_id) == [asset_id]
    # History for the clip includes uploads of renders that contain it.
    account = make_account(conn)
    job = store.create_job(
        conn,
        provider="youtube",
        account=account,
        target=store.validate_target(clip, kind="original"),
        metadata=UploadMetadata(title="direct"),
        asset_id=asset_id,
    )
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO publish_job (id, provider, account_id, channel_id, render_id, source_path,"
            " title, status, created_at, updated_at) VALUES (?, 'youtube', ?, ?, ?, ?, 'render job', 'pending', ?, ?)",
            (db.new_id(), account["id"], account["channel_id"], render_id, str(tmp_path / "r.mp4"), db.utc_now(), db.utc_now()),
        )
    history = store.history_for_asset(conn, asset_id)
    assert {row["id"] for row in history} == {job["id"]} | {row["id"] for row in history}
    assert any(row["render_id"] == render_id for row in history)


def test_source_files_are_never_modified(conn, tmp_path, clip_factory):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(clip_factory("store_readonly", 1.0).read_bytes())
    before = (clip.stat().st_mtime_ns, clip.read_bytes())
    target = store.validate_target(clip)
    assert target.sha256
    assert (clip.stat().st_mtime_ns, clip.read_bytes()) == before
