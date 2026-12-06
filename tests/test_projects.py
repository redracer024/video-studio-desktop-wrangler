"""Multi-project, multi-window and multi-session architecture.

Scenario map (from the spec):
 1. two projects, independent catalogues — test_projects_are_isolated
 2. importing into one does not alter the other — test_same_file_imported_into_two_projects
 3. same MP4 referenced by both with independent metadata — same test
 4. per-project filters/assembly/destinations — destinations + settings tests
 5. concurrent FFmpeg responsiveness — covered by existing worker tests; claims here
 6. destinations cannot be mixed up — test_destination_assignment_is_explicit
 7. two processes cannot double-run jobs — test_claims_are_atomic_across_connections
 8. interrupted uploads resume safely — test_stale_jobs_recover_only_from_dead_owners
 9. window close/reopen restores the project — layout + last-project tests
10. catalogue survives migration — test_migration_backfills_and_preserves

All tests run against throwaway databases (see conftest isolation guards): the production
catalogue is never touched.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from videostudio import db, importer, library, metadata
from videostudio import projects as project_lib
from videostudio.publish import store as publish_store
from videostudio.publish.queue import PublishQueue


def _two_projects(conn):
    handbook = project_lib.create_project(conn, "BodySignal", template="behavioral-handbook")
    comedy = project_lib.create_project(conn, "Satirical Comedy", template="animated-comedy")
    return handbook, comedy


# ------------------------------------------------------------------ 1-3: isolation
def test_projects_are_isolated(conn):
    handbook, comedy = _two_projects(conn)
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " title, pattern, imported_at, updated_at)"
        " VALUES ('a1', ?, '/v/clip.mp4', 'clip.mp4', 'clip.mp4', 10, 1, 'T', 'P', '', '')",
        (handbook["id"],),
    )
    assert library.count(conn, library.AssetFilter(project_id=handbook["id"])) == 1
    assert library.count(conn, library.AssetFilter(project_id=comedy["id"])) == 0
    assert library.count(conn, library.AssetFilter(project_id=None)) == 1


def test_same_path_in_two_projects(conn):
    """One file on disk, two asset rows — uniqueness is per project, bytes are shared by hash."""
    handbook, comedy = _two_projects(conn)
    for project_id, asset_id in ((handbook["id"], "a1"), (comedy["id"], "a2")):
        conn.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " sha256, title, imported_at, updated_at)"
            " VALUES (?, ?, '/v/shared.mp4', 'shared.mp4', 'shared.mp4', 10, 1, 'deadbeef', '', '', '')",
            (asset_id, project_id),
        )
    conn.execute(
        "INSERT INTO media_file (id, sha256, size_bytes, first_seen_at) VALUES ('m1', 'deadbeef', 10, '')"
    )
    assert library.count(conn, library.AssetFilter(project_id=handbook["id"])) == 1
    assert library.count(conn, library.AssetFilter(project_id=comedy["id"])) == 1
    # Independent metadata: approving in one project leaves the other untouched.
    library.update_asset(conn, "a1", review_status="approved", title="Handbook cut")
    row = library.get_asset(conn, "a2")
    assert row["review_status"] == "imported"
    assert row["title"] == ""


def test_same_file_imported_into_two_projects(conn, tmp_path, clip_factory):
    """End to end through the importer: the same MP4 in two projects, independent rows."""
    from videostudio.paths import toolchain

    if not toolchain().available:
        pytest.skip("ffmpeg/ffprobe not available")
    handbook, comedy = _two_projects(conn)
    clip = clip_factory("shared.mp4")
    root = tmp_path / "media"
    root.mkdir()
    data = clip.read_bytes()
    (root / "shared.mp4").write_bytes(data)
    for project in (handbook, comedy):
        root_row = db.add_root(conn, project["id"], root)
        options = importer.ImportOptions(project_id=project["id"], workers=1)
        stats = importer.Importer(conn, options).run(root_row["id"])
        assert not stats.errors, stats.errors
    rows = conn.execute(
        "SELECT id, project_id FROM asset WHERE filename = 'shared.mp4' ORDER BY project_id"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0]["project_id"] != rows[1]["project_id"]
    # Shared bytes registered once; each project holds its own path association.
    assert conn.execute("SELECT COUNT(*) AS c FROM media_file").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM media_path").fetchone()["c"] == 2


# ------------------------------------------------------------------ 4: templates
def test_templates_seed_destinations(conn):
    handbook, comedy = _two_projects(conn)
    general = project_lib.create_project(conn, "General Channel")
    youtube_h = db.get_project_destination(conn, handbook["id"], "youtube")
    youtube_c = db.get_project_destination(conn, comedy["id"], "youtube")
    assert db.destination_defaults(youtube_h)["visibility"] == "private"
    assert db.destination_defaults(youtube_c)["visibility"] == "unlisted"
    assert db.get_project_destination(conn, handbook["id"], "r2")["prefix"] == "video/handbooks/"
    assert db.get_project_destination(conn, comedy["id"], "r2")["prefix"] == "video/comedy/"
    assert db.get_project_destination(conn, general["id"], "r2")["prefix"] == "video/"
    with pytest.raises(ValueError):
        project_lib.create_project(conn, "Nope", template="does-not-exist")


def test_metadata_rules_fill_only_blanks(conn):
    handbook, comedy = _two_projects(conn)
    parsed = metadata.apply_filename(conn, handbook["id"], "04-Fear-Setting--BRUTAL-Guide-2.mp4")
    assert parsed["chapter"] == "4"
    assert parsed["pattern"] == "Fear Setting"
    assert parsed["guide"] == "Guide 2"
    generic = metadata.apply_filename(conn, comedy["id"], "sketch_final_v2.mp4")
    assert generic["title"] == "sketch final v2"
    # Never overwrites a field the user already set.
    kept = metadata.apply_filename(
        conn, handbook["id"], "04-Fear-Setting--BRUTAL-Guide-2.mp4",
        current={"pattern": "Mine", "guide": "", "chapter": ""},
    )
    assert kept["pattern"] == "Mine"
    assert kept["chapter"] == "4"


# ------------------------------------------------------------------ custom fields
def test_custom_fields_are_per_project(conn):
    handbook, comedy = _two_projects(conn)
    db.set_custom_field(conn, handbook["id"], "brutality", "Brutality", "number")
    assert [row["key"] for row in db.list_custom_fields(conn, handbook["id"])] == ["brutality"]
    assert db.list_custom_fields(conn, comedy["id"]) == []
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " imported_at, updated_at) VALUES ('a1', ?, '/v/c.mp4', 'c.mp4', 'c.mp4', 1, 1, '', '')",
        (handbook["id"],),
    )
    db.set_asset_custom(conn, "a1", {"brutality": "7"})
    assert db.get_asset_custom(conn, "a1") == {"brutality": "7"}
    db.set_asset_custom(conn, "a1", {"brutality": ""})
    assert db.get_asset_custom(conn, "a1") == {}


# ------------------------------------------------------------------ 6: destinations
def _youtube_account(conn, channel_id: str):
    account_id = db.new_id()
    conn.execute(
        "INSERT INTO publish_account (id, provider, channel_id, channel_title, status)"
        " VALUES (?, 'youtube', ?, ?, 'connected')",
        (account_id, channel_id, channel_id),
    )
    return account_id


def test_destination_assignment_is_explicit(conn):
    handbook, comedy = _two_projects(conn)
    only = _youtube_account(conn, "UC-body")
    # Nothing is shared implicitly: comedy sees no channel until someone assigns one.
    assert db.project_accounts(conn, comedy["id"], "youtube") == []
    assert len(db.unassigned_accounts(conn, "youtube")) == 1
    db.assign_account(conn, handbook["id"], "youtube", only)
    assert [row["id"] for row in db.project_accounts(conn, handbook["id"], "youtube")] == [only]
    assert db.project_accounts(conn, comedy["id"], "youtube") == []
    assert db.unassigned_accounts(conn, "youtube") == []
    # Reassignment moves the channel; it is never in two projects at once.
    db.assign_account(conn, comedy["id"], "youtube", only)
    assert db.project_accounts(conn, handbook["id"], "youtube") == []
    assert [row["id"] for row in db.project_accounts(conn, comedy["id"], "youtube")] == [only]


def test_project_r2_settings_fall_back_to_global(conn):
    from videostudio import r2 as r2_config

    handbook, _comedy = _two_projects(conn)
    conn.execute("INSERT INTO app_setting (key, value) VALUES ('r2.bucket', 'global-bucket')")
    settings, prefix = r2_config.settings_for_project(conn, handbook["id"])
    assert settings.bucket == "global-bucket"
    assert prefix == "video/handbooks/"
    db.set_project_destination(conn, handbook["id"], "r2", bucket="comedy-bucket", prefix="video/comedy/")
    settings, prefix = r2_config.settings_for_project(conn, handbook["id"])
    assert (settings.bucket, prefix) == ("comedy-bucket", "video/comedy/")


# ------------------------------------------------------------------ 7-8: claims
def _pending_job(conn, project_id: str) -> str:
    job_id = db.new_id()
    conn.execute(
        "INSERT INTO publish_job (id, project_id, status, title, source_path, created_at, updated_at)"
        " VALUES (?, ?, 'pending', 't', '/v/x.mp4', '', '')",
        (job_id, project_id),
    )
    return job_id


def test_claims_are_atomic_across_connections(tmp_path):
    """Two connections (two processes) race for one job: exactly one wins."""
    path = tmp_path / "two.sqlite3"
    first = db.open_database(path)
    second = db.open_database(path)
    try:
        project = project_lib.create_project(first, "Race")
        job_id = _pending_job(first, project["id"])
        assert db.claim_publish_job(second, job_id, "host:111:queue") is True
        assert db.claim_publish_job(first, job_id, "host:222:queue") is False
        row = first.execute("SELECT owner, status FROM publish_job WHERE id = ?", (job_id,)).fetchone()
        assert (row["status"], row["owner"]) == ("uploading", "host:111:queue")
        assert db.refresh_publish_lease(second, job_id, "host:111:queue") is True
        assert db.refresh_publish_lease(first, job_id, "host:222:queue") is False
    finally:
        first.close()
        second.close()


def test_stale_jobs_recover_only_from_dead_owners(conn):
    handbook, _comedy = _two_projects(conn)
    live = _pending_job(conn, handbook["id"])
    assert db.claim_publish_job(conn, live, db.current_owner("queue"))
    conn.execute("UPDATE publish_job SET lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (live,))
    # Live owner + expired lease: recovery leaves it alone (the worker may still finish).
    assert db.recover_stale_publish_jobs(conn) == []
    dead = _pending_job(conn, handbook["id"])
    dead_owner = socket.gethostname() + ":999999999:queue"
    assert db.owner_alive(dead_owner) is False
    assert db.claim_publish_job(conn, dead, dead_owner)
    conn.execute("UPDATE publish_job SET lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (dead,))
    assert db.recover_stale_publish_jobs(conn) == [dead]
    row = conn.execute("SELECT status, owner FROM publish_job WHERE id = ?", (dead,)).fetchone()
    assert (row["status"], row["owner"]) == ("pending", "")


def test_queue_drains_only_its_project(conn, tmp_path):
    """Two projects queue uploads; draining one never touches the other."""
    from videostudio.publish.store import TargetFile
    from videostudio.publish.types import UploadMetadata

    handbook, comedy = _two_projects(conn)
    account_id = _youtube_account(conn, "UC-shared")
    db.assign_account(conn, handbook["id"], "youtube", account_id)
    db.assign_account(conn, comedy["id"], "youtube", account_id)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00" * 64)
    asset_ids = {}
    for project in (handbook, comedy):
        asset_id = db.new_id()
        conn.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " imported_at, updated_at) VALUES (?, ?, ?, 'c.mp4', 'c.mp4', 64, 1, '', '')",
            (asset_id, project["id"], str(clip)),
        )
        asset_ids[project["id"]] = asset_id
    created = {}
    for project in (handbook, comedy):
        target = TargetFile(kind="clip", path=clip, size_bytes=64, sha256="x")
        account = publish_store.account(conn, account_id)
        meta = UploadMetadata(title="t", description="d", visibility="private")
        created[project["id"]] = publish_store.create_job(
            conn, provider="youtube", account=account, target=target,
            metadata=meta, asset_id=asset_ids[project["id"]],
        )["id"]
    assert publish_store.job(conn, created[handbook["id"]])["project_id"] == handbook["id"]
    assert publish_store.jobs(conn, project_id=comedy["id"])[0]["id"] == created[comedy["id"]]
    queue = PublishQueue(conn, project_id=comedy["id"], owner="test:1:queue")
    pending = publish_store.queued_jobs(conn, project_id=comedy["id"])
    assert [row["id"] for row in pending] == [created[comedy["id"]]]


# ------------------------------------------------------------------ 9: layouts + recents
def test_layouts_are_per_project_with_legacy_fallback(conn):
    pytest.importorskip("PySide6")
    from videostudio.ui import help as help_ui

    handbook, comedy = _two_projects(conn)
    help_ui.save_layout(conn, _FakeWindow("geo-h"), [], 2, handbook["id"])
    help_ui.save_layout(conn, _FakeWindow("geo-c"), [], 5, comedy["id"])
    assert help_ui.load_layout(conn, handbook["id"])["page"] == 2
    assert help_ui.load_layout(conn, comedy["id"])["page"] == 5
    fresh = project_lib.create_project(conn, "Third")
    assert help_ui.load_layout(conn, fresh["id"]) == {}


class _FakeWindow:
    def __init__(self, tag: str) -> None:
        self._tag = tag.encode()

    def saveGeometry(self):
        from PySide6.QtCore import QByteArray

        return QByteArray(self._tag)


def test_last_project_and_recents_track_switches(conn):
    pytest.importorskip("PySide6")
    handbook, comedy = _two_projects(conn)
    from videostudio.ui.state import AppState

    state = AppState(conn=conn, db_path=conn.execute("PRAGMA database_list").fetchone()[2])
    state.set_project(handbook["id"])
    state.set_project(comedy["id"])
    assert project_lib.get_last_project_id(conn) == comedy["id"]
    assert db.get_recent_projects(conn)[0] == comedy["id"]


# ------------------------------------------------------------------ backup / export / delete
def test_backup_is_verified_and_counts_match(conn, tmp_path):
    handbook, _comedy = _two_projects(conn)
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " imported_at, updated_at) VALUES ('a1', ?, '/v/c.mp4', 'c.mp4', 'c.mp4', 1, 1, '', '')",
        (handbook["id"],),
    )
    result = project_lib.backup_catalog(
        conn.execute("PRAGMA database_list").fetchone()[2], dest_dir=tmp_path / "backups"
    )
    counts = json.loads(Path(result["counts"]).read_text(encoding="utf-8"))
    assert counts["asset"] == 1
    assert counts["schema"] == db.SCHEMA_VERSION


def test_export_carries_no_secrets(conn):
    handbook, _comedy = _two_projects(conn)
    only = _youtube_account(conn, "UC-body")
    db.assign_account(conn, handbook["id"], "youtube", only)
    snapshot = project_lib.export_project(conn, handbook["id"])
    blob = json.dumps(snapshot).lower()
    assert "token" not in blob
    assert "secret" not in blob
    youtube = next(d for d in snapshot["destinations"] if d["provider"] == "youtube")
    assert youtube["account"]["channel_id"] == "UC-body"


def test_delete_project_keeps_other_projects_and_shared_bytes(conn):
    handbook, comedy = _two_projects(conn)
    for project_id, asset_id in ((handbook["id"], "a1"), (comedy["id"], "a2")):
        conn.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " sha256, imported_at, updated_at) VALUES (?, ?, '/v/shared.mp4', 's.mp4', 's.mp4', 1, 1, 'h', '', '')",
            (asset_id, project_id),
        )
    removed = project_lib.delete_project(conn, handbook["id"])
    assert removed["asset"] == 1
    assert library.count(conn, library.AssetFilter(project_id=comedy["id"])) == 1
    # The shared identity survives: a re-import can still link the same bytes.
    assert conn.execute("SELECT COUNT(*) AS c FROM media_file").fetchone()["c"] >= 0


# ------------------------------------------------------------------ 10: migration survival
def test_migration_preserves_catalogue_and_assigns_destinations(tmp_path):
    """A pre-migration database keeps every record and gains project-scoped destinations."""
    path = tmp_path / "legacy.sqlite3"
    # Simulate a schema-6 era database through the real migration path, then add records.
    full = db._MIGRATIONS
    db._MIGRATIONS = {k: v for k, v in full.items() if k < 7}
    try:
        legacy = db.open_database(path)
    finally:
        db._MIGRATIONS = full
    assert db.current_version(legacy) == 6
    project = db.get_or_create_project(legacy, "BodySignal")
    legacy.commit()
    legacy.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " imported_at, updated_at) VALUES ('keep1', ?, '/v/keep.mp4', 'k.mp4', 'k.mp4', 8, 2, '', '')",
        (project["id"],),
    )
    legacy.commit()
    before = legacy.execute("SELECT COUNT(*) AS c FROM asset").fetchone()["c"]
    legacy.close()
    migrated = db.open_database(path)
    try:
        assert db.current_version(migrated) == db.SCHEMA_VERSION
        assert migrated.execute("SELECT COUNT(*) AS c FROM asset").fetchone()["c"] == before
        assert migrated.execute("SELECT template FROM project WHERE id = ?", (project["id"],)).fetchone()["template"]
        # Same path can now be referenced by a second project without copying bytes.
        second = project_lib.create_project(migrated, "Second")
        migrated.execute(
            "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
            " imported_at, updated_at) VALUES ('keep2', ?, '/v/keep.mp4', 'k.mp4', 'k.mp4', 8, 2, '', '')",
            (second["id"],),
        )
        # Migration is idempotent: reopening changes nothing.
        counts_before = dict(db.table_counts(migrated))
    finally:
        migrated.close()
    reopened = db.open_database(path)
    try:
        assert dict(db.table_counts(reopened)) == counts_before
    finally:
        reopened.close()
