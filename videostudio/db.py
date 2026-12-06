"""SQLite catalog: schema, versioned migrations and small helpers.

Design notes
------------
* Stable UUID text primary keys everywhere, so records can be merged or exported without
  collisions between machines.
* Source identifiers are namespaced by provider + batch and indexed, because the same
  ``prompt 1`` legitimately exists in many batch folders.
* Every write happens in an explicit transaction; the importer commits per file so an
  interrupted import resumes by skipping unchanged sources instead of starting over.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .paths import default_db_path

SCHEMA_VERSION = 11

#: Seconds a claimed job or transfer may go without a heartbeat before another
#: worker is allowed to take it over.
LEASE_TTL_S = 120

#: Seconds after which an import run with no heartbeat is considered stale.
IMPORT_STALE_S = 600


def current_owner(tag: str = "") -> str:
    """Identify this worker: ``host:pid:tag``. Leases and claims store this."""
    return f"{socket.gethostname()}:{os.getpid()}:{tag or new_id()[:8]}"


def owner_alive(owner: str) -> bool:
    """True when the owner looks live. Unknown hosts are trusted while their lease is fresh."""
    try:
        host, pid_text, _tag = owner.split(":", 2)
        pid = int(pid_text)
    except (ValueError, AttributeError):
        return False
    if host != socket.gethostname():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def lease_expires_at(seconds: int = LEASE_TTL_S) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _table_columns(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    return list(conn.execute(f"PRAGMA table_info({table})").fetchall())


def _rebuild_table(
    conn: sqlite3.Connection,
    table: str,
    *,
    add_columns: Sequence[str] = (),
    unique: Sequence[str] = (),
) -> None:
    """Rebuild ``table`` to change constraints SQLite cannot ALTER (UNIQUE scope).

    Copies every existing column verbatim, appends ``add_columns`` definitions, replaces the
    table's UNIQUE constraints with ``unique``, and replays its CREATE INDEX statements.
    Runs inside the caller's transaction; foreign keys must already be off.
    """
    cols = _table_columns(conn, table)
    if not cols:
        raise RuntimeError(f"cannot rebuild missing table {table!r}")
    definitions: list[str] = []
    names: list[str] = []
    for column in cols:
        definition = f'"{column["name"]}" {column["type"]}'
        if column["pk"]:
            definition += " PRIMARY KEY"
        if column["notnull"]:
            definition += " NOT NULL"
        if column["dflt_value"] is not None:
            definition += f" DEFAULT {column['dflt_value']}"
        definitions.append(definition)
        names.append(f'"{column["name"]}"')
    definitions.extend(add_columns)
    if unique:
        definitions.append(f"UNIQUE ({', '.join(unique)})")
    indexes = [
        row["sql"]
        for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
            (table,),
        )
    ]
    conn.execute(f"DROP TABLE IF EXISTS {table}_new")
    conn.execute(f"CREATE TABLE {table}_new ({', '.join(definitions)})")
    conn.execute(f"INSERT INTO {table}_new ({', '.join(names)}) SELECT {', '.join(names)} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
    for statement in indexes:
        conn.execute(statement)


def _migrate_7(conn: sqlite3.Connection) -> None:
    """Multi-project, multi-window, multi-session architecture.

    * ``project`` gains template/status/description columns (BodySignal keeps its identity).
    * ``media_file`` / ``media_path`` record stable content identities shared across projects.
    * ``asset`` and ``source_root`` uniqueness becomes per-project so one file/folder can
      belong to several projects without copying bytes.
    * ``publish_account`` gains an optional owning project; ``project_destination`` assigns
      one account + bucket/prefix/defaults per project and provider (never shared implicitly).
    * ``publish_job`` / ``r2_transfer`` gain project + owner/lease columns for atomic claims.
    * ``import_run`` gains owner/heartbeat so two processes never scan one root twice.
    * ``project_setting`` holds per-project preferences (layout stays global window chrome).

    Runs inside one transaction (foreign keys toggled off around the rebuilds, then checked).
    Additive for old readers: extra tables/columns only, so a pre-upgrade process keeps working.
    """
    # A database copied without its WAL, or restored from a partial backup, can already have the
    # schema but no version row. Re-running the DDL would fail on the first existing column, so
    # recognise that state instead of refusing to open the library.
    project_columns = {str(column["name"]) for column in _table_columns(conn, "project")}
    existing_tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if {"template", "status"} <= project_columns and "media_file" in existing_tables:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        with transaction(conn):
            conn.execute("DROP TABLE IF EXISTS asset_new")
            conn.execute("DROP TABLE IF EXISTS source_root_new")
            for statement in (
                "ALTER TABLE project ADD COLUMN description TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE project ADD COLUMN logo_path TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE project ADD COLUMN template TEXT NOT NULL DEFAULT 'general'",
                "ALTER TABLE project ADD COLUMN status TEXT NOT NULL DEFAULT 'active'",
                "ALTER TABLE project ADD COLUMN archived_at TEXT",
            ):
                conn.execute(statement)
            conn.execute("UPDATE project SET template = 'behavioral-handbook' WHERE slug = 'bodysignal'")
            conn.execute(
                """
CREATE TABLE media_file (
    id                TEXT PRIMARY KEY,
    sha256            TEXT NOT NULL UNIQUE,
    size_bytes        INTEGER NOT NULL DEFAULT 0,
    duration_s        REAL,
    width             INTEGER,
    height            INTEGER,
    fingerprint       TEXT NOT NULL DEFAULT '',
    vcodec            TEXT NOT NULL DEFAULT '',
    first_seen_at     TEXT NOT NULL DEFAULT '',
    last_verified_at  TEXT
);
"""
            )
            conn.execute(
                """
CREATE TABLE media_path (
    path              TEXT NOT NULL,
    project_id        TEXT NOT NULL DEFAULT '',
    media_id          TEXT NOT NULL DEFAULT '',
    last_seen_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (path, project_id)
);
"""
            )
            conn.execute("CREATE INDEX media_path_media ON media_path(media_id)")
            conn.execute(
                "INSERT INTO media_file (id, sha256, size_bytes, first_seen_at)"
                " SELECT lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-4'"
                " || substr(lower(hex(randomblob(2))), 2) || '-'"
                " || substr('89ab', 1 + (abs(random()) % 4), 1) || substr(lower(hex(randomblob(2))), 2)"
                " || '-' || lower(hex(randomblob(6))), sha256, MAX(size_bytes), MIN(imported_at)"
                " FROM asset WHERE sha256 <> '' GROUP BY sha256",
            )
            conn.execute(
                "INSERT OR IGNORE INTO media_path (path, project_id, media_id, last_seen_at)"
                " SELECT a.path, a.project_id, m.id, a.updated_at FROM asset a"
                " JOIN media_file m ON m.sha256 = a.sha256 WHERE a.sha256 <> ''",
            )
            _rebuild_table(
                conn,
                "asset",
                add_columns=("media_id TEXT NOT NULL DEFAULT ''",),
                unique=("project_id", "path"),
            )
            conn.execute(
                "UPDATE asset SET media_id = (SELECT id FROM media_file WHERE media_file.sha256 = asset.sha256)"
                " WHERE sha256 <> ''",
            )
            _rebuild_table(conn, "source_root", unique=("project_id", "path"))
            conn.execute("ALTER TABLE publish_account ADD COLUMN project_id TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE publish_account ADD COLUMN label TEXT NOT NULL DEFAULT ''")
            # Unambiguous only: a lone project owns every pre-existing account. Shared catalogues
            # leave accounts unassigned so no project silently inherits another's destination.
            conn.execute(
                "UPDATE publish_account SET project_id = (SELECT id FROM project LIMIT 1)"
                " WHERE (SELECT COUNT(*) FROM project) = 1",
            )
            conn.execute(
                """
CREATE TABLE project_destination (
    project_id        TEXT NOT NULL,
    provider          TEXT NOT NULL,
    account_id        TEXT REFERENCES publish_account(id) ON DELETE SET NULL,
    bucket            TEXT NOT NULL DEFAULT '',
    prefix            TEXT NOT NULL DEFAULT '',
    defaults_json     TEXT NOT NULL DEFAULT '{}',
    updated_at        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project_id, provider)
);
"""
            )
            for project in conn.execute("SELECT id, template FROM project").fetchall():
                prefix = "video/handbooks/" if project["template"] == "behavioral-handbook" else "video/"
                bucket = ""
                account_id = None
                single_account = conn.execute("SELECT id FROM publish_account LIMIT 2").fetchall()
                if len(single_account) == 1 and str(single_account[0]["id"] or ""):
                    only = conn.execute(
                        "SELECT id FROM publish_account WHERE project_id = ?", (project["id"],)
                    ).fetchone()
                    account_id = only["id"] if only else None
                r2_bucket = conn.execute("SELECT value FROM app_setting WHERE key = 'r2.bucket'").fetchone()
                r2_prefix = conn.execute("SELECT value FROM app_setting WHERE key = 'r2.prefix'").fetchone()
                if project["id"] == conn.execute("SELECT id FROM project LIMIT 1").fetchone()["id"]:
                    bucket = (r2_bucket["value"] if r2_bucket else "") or bucket
                    if r2_prefix and r2_prefix["value"]:
                        prefix = r2_prefix["value"]
                conn.execute(
                    "INSERT OR IGNORE INTO project_destination"
                    " (project_id, provider, account_id, bucket, prefix, defaults_json, updated_at)"
                    " VALUES (?, 'youtube', ?, '', '', '{}', ?)",
                    (project["id"], account_id, utc_now()),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO project_destination"
                    " (project_id, provider, account_id, bucket, prefix, defaults_json, updated_at)"
                    " VALUES (?, 'r2', NULL, ?, ?, '{}', ?)",
                    (project["id"], bucket, prefix, utc_now()),
                )
            for table in ("publish_job", "r2_transfer"):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN project_id TEXT NOT NULL DEFAULT ''")
                conn.execute(f"ALTER TABLE {table} ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
                conn.execute(f"ALTER TABLE {table} ADD COLUMN leased_at TEXT NOT NULL DEFAULT ''")
                conn.execute(f"ALTER TABLE {table} ADD COLUMN lease_expires_at TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "UPDATE publish_job SET project_id = COALESCE("
                " (SELECT project_id FROM asset WHERE asset.id = publish_job.asset_id),"
                " (SELECT project_id FROM render WHERE render.id = publish_job.render_id), '')"
                " WHERE project_id = ''",
            )
            conn.execute(
                "UPDATE r2_transfer SET project_id = COALESCE("
                " (SELECT project_id FROM asset WHERE asset.id = r2_transfer.asset_id), '')"
                " WHERE project_id = ''",
            )
            conn.execute("ALTER TABLE import_run ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE import_run ADD COLUMN heartbeat_at TEXT NOT NULL DEFAULT ''")
            conn.execute(
                """
CREATE TABLE project_setting (
    project_id        TEXT NOT NULL,
    key               TEXT NOT NULL,
    value             TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project_id, key)
);
"""
            )
            conn.execute(
                """
CREATE TABLE project_custom_field (
    project_id        TEXT NOT NULL,
    key               TEXT NOT NULL,
    label             TEXT NOT NULL DEFAULT '',
    field_type        TEXT NOT NULL DEFAULT 'text',
    options_json      TEXT NOT NULL DEFAULT '',
    required          INTEGER NOT NULL DEFAULT 0,
    position          INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, key)
);
"""
            )
            conn.execute(
                """
CREATE TABLE asset_custom (
    asset_id          TEXT NOT NULL REFERENCES asset(id) ON DELETE CASCADE,
    field             TEXT NOT NULL,
    value             TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (asset_id, field)
);
"""
            )
            conn.execute("CREATE INDEX asset_custom_field ON asset_custom(field, value)")
            audit(conn, "db.migrated", "schema-7", {"from": 6, "to": 7})
        problems = conn.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError(f"migration 7 broke referential integrity: {problems[:3]!r}")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")

def _migrate_10(conn: sqlite3.Connection) -> None:
    """Project-scoped remote inventory and chapter-level editorial assignments.

    * ``r2_object`` becomes keyed by ``(project_id, key)``: two projects may legitimately hold
      the same object key in different buckets, and one project's inventory must never appear
      in another's coverage view. Existing rows are attributed to the only project when there
      is exactly one, otherwise by matching the stored bucket to a project R2 destination; the
      rest are kept with an empty project (visible only as legacy data).
    * ``chapter_assignment`` records the *editorial* decision for one chapter: which exact
      object key is selected and whether it is approved. This is deliberately separate from
      ``asset.review_status`` (a clip can be approved without being placed in a chapter, and a
      remote-only object has no asset row at all).
    * ``chapter_candidate_state`` remembers rejected candidates so a later sync cannot keep
      resurfacing them, and ``chapter_event`` keeps an append-only decision history.

    Runs in one transaction with foreign keys off around the rebuild.
    """
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        with transaction(conn):
            legacy_columns = (
                "key, bucket, size_bytes, etag, last_modified, pattern_slug, handbook, chapter,"
                " version, matched_asset_id, match_method, match_confidence, updated_at"
            )
            conn.execute("DROP TABLE IF EXISTS r2_object_legacy")
            conn.execute("ALTER TABLE r2_object RENAME TO r2_object_legacy")
            conn.execute(
                """
CREATE TABLE r2_object (
    project_id        TEXT NOT NULL DEFAULT '',
    key               TEXT NOT NULL,
    bucket            TEXT NOT NULL DEFAULT '',
    size_bytes        INTEGER NOT NULL DEFAULT 0,
    etag              TEXT NOT NULL DEFAULT '',
    last_modified     TEXT NOT NULL DEFAULT '',
    pattern_slug      TEXT NOT NULL DEFAULT '',
    handbook          TEXT NOT NULL DEFAULT '',
    chapter           INTEGER,
    version           INTEGER,
    matched_asset_id  TEXT REFERENCES asset(id) ON DELETE SET NULL,
    match_method      TEXT NOT NULL DEFAULT '',
    match_confidence  REAL,
    updated_at        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project_id, key)
);
"""
            )
            single = conn.execute("SELECT id FROM project LIMIT 2").fetchall()
            default_project = str(single[0]["id"]) if len(single) == 1 else ""
            conn.execute(
                f"INSERT INTO r2_object (project_id, {legacy_columns})"
                f" SELECT ?, {legacy_columns} FROM r2_object_legacy",
                (default_project,),
            )
            # A shared bucket written by one project can still be attributed unambiguously
            # through that project's R2 destination.
            conn.execute(
                "UPDATE r2_object SET project_id = COALESCE((SELECT MIN(d.project_id)"
                " FROM project_destination d WHERE d.provider = 'r2' AND d.bucket = r2_object.bucket"
                " HAVING COUNT(*) = 1), project_id) WHERE bucket <> ''"
            )
            conn.execute("DROP TABLE r2_object_legacy")
            conn.execute("CREATE INDEX r2_object_asset ON r2_object(project_id, matched_asset_id)")
            conn.execute("CREATE INDEX r2_object_pattern ON r2_object(project_id, pattern_slug, handbook, chapter)")

            conn.execute(
                """
CREATE TABLE chapter_assignment (
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    pattern_slug      TEXT NOT NULL,
    pattern_name      TEXT NOT NULL DEFAULT '',
    handbook          TEXT NOT NULL,
    chapter           INTEGER NOT NULL,
    r2_key            TEXT NOT NULL DEFAULT '',
    asset_id          TEXT REFERENCES asset(id) ON DELETE SET NULL,
    version           INTEGER,
    status            TEXT NOT NULL DEFAULT 'selected',
    playback_verified INTEGER NOT NULL DEFAULT 0,
    notes             TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL,
    approved_at       TEXT,
    PRIMARY KEY (project_id, pattern_slug, handbook, chapter)
);
"""
            )
            conn.execute("CREATE INDEX chapter_assignment_key ON chapter_assignment(project_id, r2_key)")
            conn.execute("CREATE INDEX chapter_assignment_status ON chapter_assignment(project_id, status)")
            conn.execute(
                """
CREATE TABLE chapter_candidate_state (
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    r2_key            TEXT NOT NULL,
    disposition       TEXT NOT NULL DEFAULT 'candidate',
    reason            TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (project_id, r2_key)
);
"""
            )
            conn.execute(
                """
CREATE TABLE chapter_event (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    pattern_slug      TEXT NOT NULL DEFAULT '',
    handbook          TEXT NOT NULL DEFAULT '',
    chapter           INTEGER,
    r2_key            TEXT NOT NULL DEFAULT '',
    action            TEXT NOT NULL,
    detail            TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);
"""
            )
            conn.execute("CREATE INDEX chapter_event_project ON chapter_event(project_id, created_at)")
            audit(conn, "db.migrated", "schema-10", {"from": 9, "to": 10, "projects": len(single)})
        problems = conn.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError(f"migration 10 broke referential integrity: {problems[:3]!r}")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


# Values are SQL scripts, except structural migrations that need code (table rebuilds,
# conditional backfills); those are callables taking the connection. migrate() handles both.
_MIGRATIONS: dict[int, Any] = {
    1: """
CREATE TABLE project (
    id                TEXT PRIMARY KEY,
    slug              TEXT NOT NULL UNIQUE,
    name              TEXT NOT NULL,
    notes             TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);

CREATE TABLE source_root (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    path              TEXT NOT NULL UNIQUE,
    label             TEXT NOT NULL DEFAULT '',
    added_at          TEXT NOT NULL,
    last_scan_at      TEXT,
    watch_enabled     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE source_batch (
    id                TEXT PRIMARY KEY,
    root_id           TEXT NOT NULL REFERENCES source_root(id) ON DELETE CASCADE,
    rel_path          TEXT NOT NULL,
    path              TEXT NOT NULL,
    label             TEXT NOT NULL DEFAULT '',
    collection_id     TEXT REFERENCES collection(id) ON DELETE SET NULL,
    manifest_kinds    TEXT NOT NULL DEFAULT '',
    discovered_at     TEXT NOT NULL,
    UNIQUE (root_id, rel_path)
);

CREATE TABLE collection (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    name              TEXT NOT NULL,
    slug              TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (project_id, slug)
);

CREATE TABLE prompt_record (
    id                TEXT PRIMARY KEY,
    batch_id          TEXT NOT NULL REFERENCES source_batch(id) ON DELETE CASCADE,
    provider          TEXT NOT NULL DEFAULT 'agnes',
    prompt_number     INTEGER,
    bracketed_id      TEXT NOT NULL DEFAULT '',
    task_id           TEXT NOT NULL DEFAULT '',
    url               TEXT NOT NULL DEFAULT '',
    prompt_text       TEXT NOT NULL DEFAULT '',
    title             TEXT NOT NULL DEFAULT '',
    pattern           TEXT NOT NULL DEFAULT '',
    guide             TEXT NOT NULL DEFAULT '',
    chapter           TEXT NOT NULL DEFAULT '',
    part              TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT '',
    error             TEXT NOT NULL DEFAULT '',
    sources           TEXT NOT NULL DEFAULT '',
    first_seen_at     TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE UNIQUE INDEX prompt_record_batch_number
    ON prompt_record(batch_id, prompt_number) WHERE prompt_number IS NOT NULL;
CREATE UNIQUE INDEX prompt_record_provider_task
    ON prompt_record(provider, task_id) WHERE task_id <> '';
CREATE INDEX prompt_record_bracketed ON prompt_record(bracketed_id);
CREATE INDEX prompt_record_batch ON prompt_record(batch_id);
CREATE INDEX prompt_record_pattern ON prompt_record(pattern);

CREATE TABLE asset (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    collection_id     TEXT REFERENCES collection(id) ON DELETE SET NULL,
    batch_id          TEXT REFERENCES source_batch(id) ON DELETE SET NULL,
    prompt_record_id  TEXT REFERENCES prompt_record(id) ON DELETE SET NULL,
    path              TEXT NOT NULL UNIQUE,
    rel_path          TEXT NOT NULL,
    filename          TEXT NOT NULL,
    size_bytes        INTEGER NOT NULL,
    mtime_ns          INTEGER NOT NULL,
    sha256            TEXT NOT NULL DEFAULT '',
    duration_s        REAL,
    width             INTEGER,
    height            INTEGER,
    fps               REAL,
    vcodec            TEXT NOT NULL DEFAULT '',
    acodec            TEXT NOT NULL DEFAULT '',
    audio_channels    INTEGER,
    has_audio         INTEGER,
    probe_status      TEXT NOT NULL DEFAULT 'pending',
    probe_error       TEXT NOT NULL DEFAULT '',
    guide             TEXT NOT NULL DEFAULT '',
    chapter           TEXT NOT NULL DEFAULT '',
    fingerprint       TEXT NOT NULL DEFAULT '',
    match_method      TEXT NOT NULL DEFAULT '',
    match_confidence  REAL,
    review_status     TEXT NOT NULL DEFAULT 'imported',
    rights_status     TEXT NOT NULL DEFAULT 'unknown',
    favorite          INTEGER NOT NULL DEFAULT 0,
    publishable       INTEGER NOT NULL DEFAULT 1,
    title             TEXT NOT NULL DEFAULT '',
    teaser            TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    notes             TEXT NOT NULL DEFAULT '',
    pattern           TEXT NOT NULL DEFAULT '',
    imported_at       TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    created_at        TEXT
);

CREATE INDEX asset_project ON asset(project_id);
CREATE INDEX asset_collection ON asset(collection_id);
CREATE INDEX asset_batch ON asset(batch_id);
CREATE INDEX asset_prompt ON asset(prompt_record_id);
CREATE INDEX asset_sha ON asset(sha256);
CREATE INDEX asset_review ON asset(review_status);
CREATE INDEX asset_duration ON asset(duration_s);
CREATE INDEX asset_pattern ON asset(pattern);
CREATE INDEX asset_guide ON asset(guide);

CREATE TABLE asset_tag (
    asset_id          TEXT NOT NULL REFERENCES asset(id) ON DELETE CASCADE,
    tag               TEXT NOT NULL,
    kind              TEXT NOT NULL DEFAULT 'tag',
    PRIMARY KEY (asset_id, tag, kind)
);

CREATE TABLE conflict (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL,
    severity          TEXT NOT NULL DEFAULT 'warning',
    summary           TEXT NOT NULL,
    detail            TEXT NOT NULL DEFAULT '',
    asset_id          TEXT REFERENCES asset(id) ON DELETE CASCADE,
    prompt_record_id  TEXT REFERENCES prompt_record(id) ON DELETE CASCADE,
    batch_id          TEXT REFERENCES source_batch(id) ON DELETE CASCADE,
    created_at        TEXT NOT NULL,
    resolved_at       TEXT,
    resolution        TEXT NOT NULL DEFAULT ''
);

CREATE INDEX conflict_kind ON conflict(kind);
CREATE INDEX conflict_open ON conflict(resolved_at);

CREATE TABLE import_run (
    id                TEXT PRIMARY KEY,
    root_id           TEXT REFERENCES source_root(id) ON DELETE SET NULL,
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    status            TEXT NOT NULL DEFAULT 'running',
    mode              TEXT NOT NULL DEFAULT 'incremental',
    cursor            TEXT NOT NULL DEFAULT '',
    stats             TEXT NOT NULL DEFAULT '{}',
    message           TEXT NOT NULL DEFAULT ''
);

CREATE TABLE brand_kit (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    name              TEXT NOT NULL,
    logo_path         TEXT NOT NULL DEFAULT '',
    outro_path        TEXT NOT NULL DEFAULT '',
    outro_mode        TEXT NOT NULL DEFAULT 'append',
    outro_duration_s  REAL NOT NULL DEFAULT 4.0,
    overlay_position  TEXT NOT NULL DEFAULT 'bottom-right',
    cta_text          TEXT NOT NULL DEFAULT '',
    background_color  TEXT NOT NULL DEFAULT '#000000',
    disclosure_text   TEXT NOT NULL DEFAULT '',
    font_family       TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (project_id, name)
);

CREATE TABLE edit_plan (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    name              TEXT NOT NULL,
    edl               TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE render (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    edit_plan_id      TEXT REFERENCES edit_plan(id) ON DELETE SET NULL,
    preset            TEXT NOT NULL,
    path              TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending',
    width             INTEGER,
    height            INTEGER,
    duration_s        REAL,
    size_bytes        INTEGER,
    sha256            TEXT NOT NULL DEFAULT '',
    expected_duration_s REAL,
    validation        TEXT NOT NULL DEFAULT '',
    error             TEXT NOT NULL DEFAULT '',
    started_at        TEXT NOT NULL,
    finished_at       TEXT
);

CREATE INDEX render_project ON render(project_id);
CREATE INDEX render_status ON render(status);

CREATE TABLE audit_event (
    id                TEXT PRIMARY KEY,
    at                TEXT NOT NULL,
    kind              TEXT NOT NULL,
    subject           TEXT NOT NULL DEFAULT '',
    detail            TEXT NOT NULL DEFAULT '{}'
);
""",
    # 2: publishing. Tokens are *not* stored here; ``token_key`` points at the OS credential
    # store so a copied database never leaks refresh tokens.
    2: """
CREATE TABLE publish_account (
    id                TEXT PRIMARY KEY,
    provider          TEXT NOT NULL DEFAULT 'youtube',
    channel_id        TEXT NOT NULL,
    channel_title     TEXT NOT NULL DEFAULT '',
    channel_handle    TEXT NOT NULL DEFAULT '',
    token_key         TEXT NOT NULL DEFAULT '',
    scopes            TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'connected',
    connected_at      TEXT,
    last_checked_at   TEXT,
    last_error        TEXT NOT NULL DEFAULT '',
    UNIQUE (provider, channel_id)
);

CREATE TABLE publish_job (
    id                    TEXT PRIMARY KEY,
    provider              TEXT NOT NULL DEFAULT 'youtube',
    account_id            TEXT REFERENCES publish_account(id) ON DELETE SET NULL,
    channel_id            TEXT NOT NULL DEFAULT '',
    channel_title         TEXT NOT NULL DEFAULT '',
    asset_id              TEXT REFERENCES asset(id) ON DELETE SET NULL,
    render_id             TEXT REFERENCES render(id) ON DELETE SET NULL,
    source_kind           TEXT NOT NULL DEFAULT 'original',
    source_path           TEXT NOT NULL,
    source_sha256         TEXT NOT NULL DEFAULT '',
    source_bytes          INTEGER NOT NULL DEFAULT 0,
    source_duration_s     REAL,
    title                 TEXT NOT NULL DEFAULT '',
    description           TEXT NOT NULL DEFAULT '',
    tags                  TEXT NOT NULL DEFAULT '[]',
    category_id           TEXT NOT NULL DEFAULT '22',
    visibility            TEXT NOT NULL DEFAULT 'private',
    made_for_kids         INTEGER NOT NULL DEFAULT 0,
    synthetic_disclosure  INTEGER NOT NULL DEFAULT 1,
    publish_at            TEXT,
    status                TEXT NOT NULL DEFAULT 'pending',
    progress              REAL NOT NULL DEFAULT 0,
    bytes_sent            INTEGER NOT NULL DEFAULT 0,
    bytes_total           INTEGER NOT NULL DEFAULT 0,
    session_uri           TEXT NOT NULL DEFAULT '',
    remote_video_id       TEXT NOT NULL DEFAULT '',
    remote_url            TEXT NOT NULL DEFAULT '',
    processing_status     TEXT NOT NULL DEFAULT '',
    attempts              INTEGER NOT NULL DEFAULT 0,
    error_kind            TEXT NOT NULL DEFAULT '',
    error_message         TEXT NOT NULL DEFAULT '',
    error_history         TEXT NOT NULL DEFAULT '[]',
    created_at            TEXT NOT NULL,
    started_at            TEXT,
    finished_at           TEXT,
    updated_at            TEXT NOT NULL
);

CREATE INDEX publish_job_asset ON publish_job(asset_id);
CREATE INDEX publish_job_status ON publish_job(status);
CREATE INDEX publish_job_channel ON publish_job(channel_id);
CREATE INDEX publish_job_account ON publish_job(account_id);
CREATE INDEX publish_account_provider ON publish_account(provider);

CREATE TABLE publish_event (
    id                TEXT PRIMARY KEY,
    job_id            TEXT REFERENCES publish_job(id) ON DELETE CASCADE,
    at                TEXT NOT NULL,
    kind              TEXT NOT NULL,
    message           TEXT NOT NULL DEFAULT ''
);

CREATE INDEX publish_event_job ON publish_event(job_id);
""",
    # 3: custom thumbnails. ``thumbnail_path`` is the local image sent with ``thumbnails.set``;
    # ``thumbnail_status`` records whether YouTube accepted it (a rejected thumbnail never
    # invalidates the video that is already published).
    3: """
ALTER TABLE publish_job ADD COLUMN thumbnail_path TEXT NOT NULL DEFAULT '';
ALTER TABLE publish_job ADD COLUMN thumbnail_status TEXT NOT NULL DEFAULT '';
""",
    # 4: Zernio syndication. Zernio owns the platform connections and the per-platform upload,
    # so this is an audit trail of what was sent, not a token store or an upload session.
    4: """
CREATE TABLE zernio_post (
    id                TEXT PRIMARY KEY,
    asset_id          TEXT REFERENCES asset(id) ON DELETE SET NULL,
    render_id         TEXT REFERENCES render(id) ON DELETE SET NULL,
    title             TEXT NOT NULL DEFAULT '',
    content           TEXT NOT NULL DEFAULT '',
    media_path        TEXT NOT NULL DEFAULT '',
    media_url         TEXT NOT NULL DEFAULT '',
    accounts          TEXT NOT NULL DEFAULT '[]',
    platforms         TEXT NOT NULL DEFAULT '[]',
    status            TEXT NOT NULL DEFAULT 'draft',
    scheduled_for     TEXT,
    remote_id         TEXT NOT NULL DEFAULT '',
    error             TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX zernio_post_asset ON zernio_post(asset_id);
CREATE INDEX zernio_post_status ON zernio_post(status);
CREATE UNIQUE INDEX zernio_post_remote ON zernio_post(remote_id) WHERE remote_id <> '';
""",
    # 5: richer metadata. ``public_title`` is what a viewer sees while ``title`` stays the
    # internal label; ``series`` groups episodes; ``caption`` is the publishing blurb. Per-platform
    # text lives in its own table so a new platform never needs another column.
    5: """
ALTER TABLE asset ADD COLUMN public_title TEXT NOT NULL DEFAULT '';
ALTER TABLE asset ADD COLUMN series TEXT NOT NULL DEFAULT '';
ALTER TABLE asset ADD COLUMN caption TEXT NOT NULL DEFAULT '';

CREATE TABLE asset_platform_text (
    asset_id          TEXT NOT NULL REFERENCES asset(id) ON DELETE CASCADE,
    platform          TEXT NOT NULL,
    title             TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (asset_id, platform)
);

CREATE TABLE app_setting (
    key               TEXT PRIMARY KEY,
    value             TEXT NOT NULL DEFAULT ''
);
""",
    # 7: multi-project architecture (Python function below: table rebuilds need code).
    7: _migrate_7,
    # 10: project-scoped remote inventory + chapter-level review workspace.
    10: _migrate_10,
    # 11: human identity decisions (append-only) and the extra paths one video may live at.
    # Decisions never approve a chapter and never rewrite a filename: they only record what a
    # person concluded, so a later import can reuse the conclusion instead of re-asking.
    11: """
CREATE TABLE identity_decision (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    subject_kind      TEXT NOT NULL,
    subject_id        TEXT NOT NULL,
    action            TEXT NOT NULL,
    pattern_id        TEXT NOT NULL DEFAULT '',
    handbook          TEXT NOT NULL DEFAULT '',
    chapter           INTEGER,
    evidence          TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);

CREATE INDEX identity_decision_subject
    ON identity_decision(project_id, subject_kind, subject_id, created_at);

-- One video (asset row) may be reachable at several paths. The origin path stays on the asset;
-- additional paths are copies discovered by content, which is how a returned file restores
-- availability without duplicating the catalogue row or its decisions.
CREATE TABLE asset_location (
    asset_id          TEXT NOT NULL REFERENCES asset(id) ON DELETE CASCADE,
    path              TEXT NOT NULL,
    kind              TEXT NOT NULL DEFAULT 'copy',
    sha256            TEXT NOT NULL DEFAULT '',
    first_seen_at     TEXT NOT NULL,
    last_seen_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (asset_id, path)
);

CREATE INDEX asset_location_path ON asset_location(path);
CREATE INDEX asset_location_sha ON asset_location(sha256);
""",
    8: """
-- A project can remember how its last clip becomes the branded ending.
ALTER TABLE brand_kit ADD COLUMN outro_transition TEXT NOT NULL DEFAULT 'none';
ALTER TABLE brand_kit ADD COLUMN outro_transition_duration_s REAL NOT NULL DEFAULT 0.0;
ALTER TABLE brand_kit ADD COLUMN outro_transition_direction TEXT NOT NULL DEFAULT '';

-- Named endings are deliberately global: one branded outro is reused across projects
-- and across assemblies instead of being re-entered in every project.
CREATE TABLE outro_preset (
    id                TEXT PRIMARY KEY,
    name              TEXT NOT NULL UNIQUE,
    outro_path        TEXT NOT NULL DEFAULT '',
    outro_mode        TEXT NOT NULL DEFAULT 'append',
    outro_duration_s  REAL NOT NULL DEFAULT 4.0,
    transition        TEXT NOT NULL DEFAULT 'none',
    transition_duration_s REAL NOT NULL DEFAULT 0.0,
    transition_direction TEXT NOT NULL DEFAULT '',
    brand_name        TEXT NOT NULL DEFAULT '',
    cta_text          TEXT NOT NULL DEFAULT '',
    disclosure_text   TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
""",
    # 9: the outro library. A project may keep any number of outro videos, each with its own
    # variant label, tags, favourite flag and cut. Rows are references only: the media file is
    # never copied, moved or deleted, so removing an entry cannot destroy the user's footage.
    9: """
CREATE TABLE outro_clip (
    id                TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    name              TEXT NOT NULL,
    path              TEXT NOT NULL,
    duration_s        REAL NOT NULL DEFAULT 0,
    width             INTEGER,
    height            INTEGER,
    aspect            TEXT NOT NULL DEFAULT '',
    variant           TEXT NOT NULL DEFAULT '',
    tags              TEXT NOT NULL DEFAULT '',
    favorite          INTEGER NOT NULL DEFAULT 0,
    notes             TEXT NOT NULL DEFAULT '',
    source_size_bytes INTEGER NOT NULL DEFAULT 0,
    transition        TEXT NOT NULL DEFAULT 'none',
    transition_duration_s REAL NOT NULL DEFAULT 0.0,
    transition_direction TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (project_id, path)
);

CREATE INDEX outro_clip_project ON outro_clip(project_id);
CREATE INDEX outro_clip_favorite ON outro_clip(project_id, favorite);

-- One default ending per project *and platform*, so YouTube and Reels can end differently.
-- An empty outro_id is the explicit "No Outro" choice and is stored, never inferred.
CREATE TABLE outro_default (
    project_id        TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    platform          TEXT NOT NULL,
    outro_id          TEXT NOT NULL DEFAULT '',
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (project_id, platform)
);
""",
    # 6: Cloudflare R2. ``r2_object`` mirrors the remote bucket (keyed by object key, so
    # re-syncs refresh instead of duplicating); ``r2_transfer`` is the persistent upload /
    # download ledger. Asset columns keep the four independent states: editorial
    # ``review_status`` (existing), R2 transfer ``r2_status``, website ``website_status``
    # and YouTube (existing ``publish_job``).
    6: """
CREATE TABLE r2_object (
    key               TEXT PRIMARY KEY,
    bucket            TEXT NOT NULL DEFAULT '',
    size_bytes        INTEGER NOT NULL DEFAULT 0,
    etag              TEXT NOT NULL DEFAULT '',
    last_modified     TEXT NOT NULL DEFAULT '',
    pattern_slug      TEXT NOT NULL DEFAULT '',
    handbook          TEXT NOT NULL DEFAULT '',
    chapter           INTEGER,
    version           INTEGER,
    matched_asset_id  TEXT REFERENCES asset(id) ON DELETE SET NULL,
    match_method      TEXT NOT NULL DEFAULT '',
    match_confidence  REAL,
    updated_at        TEXT NOT NULL DEFAULT ''
);

CREATE INDEX r2_object_asset ON r2_object(matched_asset_id);
CREATE INDEX r2_object_pattern ON r2_object(pattern_slug, handbook, chapter);

CREATE TABLE r2_transfer (
    id                TEXT PRIMARY KEY,
    direction         TEXT NOT NULL DEFAULT 'upload',
    asset_id          TEXT REFERENCES asset(id) ON DELETE SET NULL,
    local_path        TEXT NOT NULL DEFAULT '',
    r2_key            TEXT NOT NULL DEFAULT '',
    size_bytes        INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'pending',
    progress          REAL NOT NULL DEFAULT 0,
    bytes_sent        INTEGER NOT NULL DEFAULT 0,
    bytes_total       INTEGER NOT NULL DEFAULT 0,
    attempts          INTEGER NOT NULL DEFAULT 0,
    error             TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX r2_transfer_asset ON r2_transfer(asset_id);
CREATE INDEX r2_transfer_status ON r2_transfer(status);

ALTER TABLE asset ADD COLUMN r2_key TEXT NOT NULL DEFAULT '';
ALTER TABLE asset ADD COLUMN r2_status TEXT NOT NULL DEFAULT 'local-only';
ALTER TABLE asset ADD COLUMN r2_error TEXT NOT NULL DEFAULT '';
ALTER TABLE asset ADD COLUMN website_status TEXT NOT NULL DEFAULT 'unlinked';
ALTER TABLE asset ADD COLUMN website_url TEXT NOT NULL DEFAULT '';
""",
}


# ---------------------------------------------------------------------- outro presets
def list_outro_presets(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Named branded endings, shared by every project."""
    return list(conn.execute("SELECT * FROM outro_preset ORDER BY name").fetchall())


def get_outro_preset(conn: sqlite3.Connection, preset_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM outro_preset WHERE id = ?", (preset_id,)).fetchone()


def save_outro_preset(
    conn: sqlite3.Connection,
    name: str,
    *,
    outro_path: str = "",
    outro_mode: str = "append",
    outro_duration_s: float = 4.0,
    transition: str = "none",
    transition_duration_s: float = 0.0,
    transition_direction: str = "",
    brand_name: str = "",
    cta_text: str = "",
    disclosure_text: str = "",
) -> sqlite3.Row:
    """Create or replace a named ending. Names are unique, so saving twice updates it."""
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("an outro preset needs a name")
    now = utc_now()
    with transaction(conn):
        existing = conn.execute("SELECT id FROM outro_preset WHERE name = ?", (cleaned,)).fetchone()
        if existing:
            preset_id = str(existing["id"])
            conn.execute(
                "UPDATE outro_preset SET outro_path = ?, outro_mode = ?, outro_duration_s = ?,"
                " transition = ?, transition_duration_s = ?, transition_direction = ?,"
                " brand_name = ?, cta_text = ?, disclosure_text = ?, updated_at = ? WHERE id = ?",
                (
                    outro_path, outro_mode, float(outro_duration_s), transition,
                    float(transition_duration_s), transition_direction, brand_name,
                    cta_text, disclosure_text, now, preset_id,
                ),
            )
        else:
            preset_id = new_id()
            conn.execute(
                "INSERT INTO outro_preset (id, name, outro_path, outro_mode, outro_duration_s,"
                " transition, transition_duration_s, transition_direction, brand_name, cta_text,"
                " disclosure_text, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    preset_id, cleaned, outro_path, outro_mode, float(outro_duration_s),
                    transition, float(transition_duration_s), transition_direction, brand_name,
                    cta_text, disclosure_text, now, now,
                ),
            )
    row = conn.execute("SELECT * FROM outro_preset WHERE id = ?", (preset_id,)).fetchone()
    assert row is not None
    return row


def delete_outro_preset(conn: sqlite3.Connection, preset_id: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM outro_preset WHERE id = ?", (preset_id,))


# ---------------------------------------------------------------------- outro library
def list_outro_clips(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    search: str = "",
    variant: str = "",
    tag: str = "",
    favorites_only: bool = False,
) -> list[sqlite3.Row]:
    """Every outro in one project, newest first, optionally filtered.

    Project scoping is mandatory: a library entry is never visible to another project.
    """
    sql = "SELECT * FROM outro_clip WHERE project_id = ?"
    params: list[Any] = [project_id]
    if search.strip():
        needle = f"%{search.strip().lower()}%"
        sql += " AND (LOWER(name) LIKE ? OR LOWER(tags) LIKE ? OR LOWER(variant) LIKE ?)"
        params += [needle, needle, needle]
    if variant.strip():
        sql += " AND variant = ?"
        params.append(variant.strip())
    if tag.strip():
        sql += " AND (',' || LOWER(tags) || ',') LIKE ?"
        params.append(f"%,{tag.strip().lower()},%")
    if favorites_only:
        sql += " AND favorite = 1"
    sql += " ORDER BY favorite DESC, name COLLATE NOCASE, created_at DESC"
    return list(conn.execute(sql, params).fetchall())


def get_outro_clip(conn: sqlite3.Connection, outro_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM outro_clip WHERE id = ?", (outro_id,)).fetchone()


def add_outro_clip(
    conn: sqlite3.Connection,
    project_id: str,
    name: str,
    path: str,
    *,
    duration_s: float = 0.0,
    width: int | None = None,
    height: int | None = None,
    aspect: str = "",
    variant: str = "",
    tags: str = "",
    source_size_bytes: int = 0,
    transition: str = "none",
    transition_duration_s: float = 0.0,
    transition_direction: str = "",
) -> sqlite3.Row:
    """Add or refresh one outro reference. Re-importing the same file updates it in place."""
    if not project_id:
        raise ValueError("an outro must belong to a project")
    cleaned = name.strip() or Path(path).stem
    if not cleaned:
        raise ValueError("an outro needs a name")
    clean_tags = ",".join(
        dict.fromkeys(tag.strip().lower() for tag in str(tags or "").split(",") if tag.strip())
    )
    absolute = str(Path(path).expanduser().resolve()) if path else ""
    if not absolute:
        raise ValueError("an outro needs a file path")
    now = utc_now()
    with transaction(conn):
        existing = conn.execute(
            "SELECT id FROM outro_clip WHERE project_id = ? AND path = ?", (project_id, absolute)
        ).fetchone()
        if existing:
            outro_id = str(existing["id"])
            conn.execute(
                "UPDATE outro_clip SET name = ?, duration_s = ?, width = ?, height = ?, aspect = ?,"
                " source_size_bytes = ?, updated_at = ? WHERE id = ?",
                (cleaned, float(duration_s), width, height, aspect, int(source_size_bytes), now, outro_id),
            )
        else:
            outro_id = new_id()
            conn.execute(
                "INSERT INTO outro_clip (id, project_id, name, path, duration_s, width, height, aspect,"
                " variant, tags, favorite, notes, source_size_bytes, transition, transition_duration_s,"
                " transition_direction, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?, ?, ?, ?)",
                (
                    outro_id, project_id, cleaned, absolute, float(duration_s), width, height,
                    aspect, variant.strip(), clean_tags, int(source_size_bytes), transition,
                    float(transition_duration_s), transition_direction, now, now,
                ),
            )
        audit(conn, "outro.imported", outro_id, {"path": absolute})
    row = get_outro_clip(conn, outro_id)
    assert row is not None
    return row


def update_outro_clip(conn: sqlite3.Connection, outro_id: str, **fields: Any) -> sqlite3.Row | None:
    """Rename/tag/favourite/cut an entry. Unknown fields are ignored, never written."""
    allowed = {
        "name", "variant", "tags", "favorite", "notes", "transition",
        "transition_duration_s", "transition_direction",
    }
    updates = {key: value for key, value in fields.items() if key in allowed}
    if "name" in updates:
        cleaned = str(updates["name"]).strip()
        if not cleaned:
            raise ValueError("an outro needs a name")
        updates["name"] = cleaned
    if "favorite" in updates:
        updates["favorite"] = 1 if updates["favorite"] else 0
    if "tags" in updates:
        # Normalised storage makes tag filtering and de-duplication predictable.
        updates["tags"] = ",".join(
            dict.fromkeys(
                tag.strip().lower()
                for tag in str(updates["tags"] or "").split(",")
                if tag.strip()
            )
        )
    if updates:
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with transaction(conn):
            conn.execute(
                f"UPDATE outro_clip SET {assignments}, updated_at = ? WHERE id = ?",
                (*updates.values(), utc_now(), outro_id),
            )
    return get_outro_clip(conn, outro_id)


def delete_outro_clip(conn: sqlite3.Connection, outro_id: str) -> None:
    """Forget the library reference. The media file on disk is deliberately untouched."""
    with transaction(conn):
        row = conn.execute("SELECT project_id FROM outro_clip WHERE id = ?", (outro_id,)).fetchone()
        conn.execute("DELETE FROM outro_clip WHERE id = ?", (outro_id,))
        # A platform default pointing at a forgotten entry becomes the explicit "No Outro".
        conn.execute("UPDATE outro_default SET outro_id = '', updated_at = ? WHERE outro_id = ?", (utc_now(), outro_id))
        audit(conn, "outro.removed", outro_id, {"project_id": row["project_id"] if row else ""})


def outro_variants(conn: sqlite3.Connection, project_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT variant FROM outro_clip WHERE project_id = ? AND variant <> ''"
        " ORDER BY variant COLLATE NOCASE",
        (project_id,),
    ).fetchall()
    return [str(row["variant"]) for row in rows]


def outro_tags(conn: sqlite3.Connection, project_id: str) -> list[str]:
    seen: set[str] = set()
    for row in conn.execute("SELECT tags FROM outro_clip WHERE project_id = ?", (project_id,)).fetchall():
        for tag in str(row["tags"] or "").split(","):
            cleaned = tag.strip().lower()
            if cleaned:
                seen.add(cleaned)
    return sorted(seen)


def set_outro_default(conn: sqlite3.Connection, project_id: str, platform: str, outro_id: str = "") -> None:
    """Remember this project's ending for one platform (``""`` means No Outro)."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO outro_default (project_id, platform, outro_id, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (project_id, platform) DO UPDATE SET outro_id = excluded.outro_id,"
            " updated_at = excluded.updated_at",
            (project_id, platform.strip().lower() or "default", outro_id, utc_now()),
        )


def get_outro_default(conn: sqlite3.Connection, project_id: str, platform: str) -> str:
    row = conn.execute(
        "SELECT outro_id FROM outro_default WHERE project_id = ? AND platform = ?",
        (project_id, platform.strip().lower() or "default"),
    ).fetchone()
    return str(row["outro_id"]) if row else ""


def outro_defaults(conn: sqlite3.Connection, project_id: str) -> dict[str, str]:
    return {
        str(row["platform"]): str(row["outro_id"])
        for row in conn.execute(
            "SELECT platform, outro_id FROM outro_default WHERE project_id = ?", (project_id,)
        ).fetchall()
    }


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return str(uuid.uuid4())


def slugify(value: str, fallback: str = "item") -> str:
    out: list[str] = []
    for ch in value.strip().lower():
        if ch.isalnum():
            out.append(ch)
        elif ch in (" ", "-", "_", "/", "."):
            if out and out[-1] != "-":
                out.append("-")
    slug = "".join(out).strip("-")
    return slug or fallback


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    db_path = Path(path) if path is not None else default_db_path()
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if str(db_path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone()
    if not row:
        return 0
    got = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_version").fetchone()
    return int(got["v"]) if got else 0


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations. Returns the resulting schema version.

    String migrations run statement-by-statement inside one explicit transaction that also
    records the version. Callable migrations manage their own transactions (they are needed
    for rebuilds that toggle ``PRAGMA foreign_keys``) and the version is recorded after a
    clean return, so a failed callable simply runs again next launch.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    version = current_version(conn)
    for target in sorted(_MIGRATIONS):
        if target <= version:
            continue
        migration = _MIGRATIONS[target]
        if callable(migration):
            migration(conn)
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)", (target, utc_now())
            )
        else:
            # ``executescript`` commits any open transaction, so the migration runs statement by
            # statement inside one explicit transaction that also records the version.
            with transaction(conn):
                for statement in _split_statements(migration):
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)", (target, utc_now())
                )
        version = target
    return version


def _split_statements(script: str) -> list[str]:
    statements = [chunk.strip() for chunk in script.split(";")]
    return [statement for statement in statements if statement]


def open_database(path: Path | str | None = None) -> sqlite3.Connection:
    conn = connect(path)
    migrate(conn)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit transaction. Nested calls reuse the outer transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def audit(conn: sqlite3.Connection, kind: str, subject: str = "", detail: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_event (id, at, kind, subject, detail) VALUES (?, ?, ?, ?, ?)",
        (new_id(), utc_now(), kind, subject, json.dumps(detail or {}, ensure_ascii=False)),
    )


def get_or_create_project(conn: sqlite3.Connection, name: str, slug: str | None = None) -> sqlite3.Row:
    slug = slug or slugify(name, "project")
    row = conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()
    if row:
        return row
    project_id = new_id()
    conn.execute(
        "INSERT INTO project (id, slug, name, created_at) VALUES (?, ?, ?, ?)",
        (project_id, slug, name, utc_now()),
    )
    return conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()


def get_or_create_collection(conn: sqlite3.Connection, project_id: str, name: str) -> sqlite3.Row:
    slug = slugify(name, "collection")
    row = conn.execute(
        "SELECT * FROM collection WHERE project_id = ? AND slug = ?", (project_id, slug)
    ).fetchone()
    if row:
        return row
    collection_id = new_id()
    conn.execute(
        "INSERT INTO collection (id, project_id, name, slug, created_at) VALUES (?, ?, ?, ?, ?)",
        (collection_id, project_id, name, slug, utc_now()),
    )
    return conn.execute("SELECT * FROM collection WHERE id = ?", (collection_id,)).fetchone()


def add_root(conn: sqlite3.Connection, project_id: str, path: Path | str, label: str = "") -> sqlite3.Row:
    resolved = str(Path(path).expanduser().resolve())
    # Uniqueness is per-project since schema 7: the same folder may feed several projects.
    row = conn.execute(
        "SELECT * FROM source_root WHERE project_id = ? AND path = ?", (project_id, resolved)
    ).fetchone()
    if row:
        return row
    root_id = new_id()
    with transaction(conn):
        conn.execute(
            "INSERT INTO source_root (id, project_id, path, label, added_at) VALUES (?, ?, ?, ?, ?)",
            (root_id, project_id, resolved, label, utc_now()),
        )
        audit(conn, "root.added", root_id, {"path": resolved})
    return conn.execute("SELECT * FROM source_root WHERE id = ?", (root_id,)).fetchone()


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = ("project", "source_root", "source_batch", "collection", "prompt_record", "asset", "conflict", "render")
    out: dict[str, int] = {}
    for name in names:
        out[name] = int(conn.execute(f"SELECT COUNT(*) AS c FROM {name}").fetchone()["c"])
    return out


def rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    return list(conn.execute(sql, params).fetchall())


def retry_locked(fn, attempts: int = 5, delay: float = 0.05):
    """Retry a callable while SQLite reports the database is busy."""
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            last = exc
            time.sleep(delay * (attempt + 1))
    if last:
        raise last


# ----------------------------------------------------------------------
# Cross-process coordination: atomic job claims, transfer leases, import guards.
#
# Rule: one job/transfer/root has exactly one owner at a time, recorded in the row.
# A claim is a single UPDATE ... WHERE status = <idle> executed under BEGIN IMMEDIATE:
# exactly one process sees rowcount 1. Leases expire; recovery only reclaims expired
# leases whose owner is gone, so an uncertain network response never double-publishes.
# ----------------------------------------------------------------------

def claim_publish_job(conn: sqlite3.Connection, job_id: str, owner: str, lease_s: int = LEASE_TTL_S) -> bool:
    """Atomically take a pending job. Returns True only for the winning process."""
    now = utc_now()
    with transaction(conn):
        cursor = conn.execute(
            "UPDATE publish_job SET status = 'uploading', owner = ?, leased_at = ?,"
            " lease_expires_at = ?, attempts = attempts + 1, started_at = COALESCE(started_at, ?)"
            " WHERE id = ? AND status = 'pending'",
            (owner, now, lease_expires_at(lease_s), now, job_id),
        )
        won = cursor.rowcount == 1
        if won:
            audit(conn, "publish.job.claimed", job_id, {"owner": owner})
    return won


def refresh_publish_lease(conn: sqlite3.Connection, job_id: str, owner: str, lease_s: int = LEASE_TTL_S) -> bool:
    """Heartbeat a job this worker still owns. False means ownership was lost."""
    with transaction(conn):
        cursor = conn.execute(
            "UPDATE publish_job SET leased_at = ?, lease_expires_at = ?"
            " WHERE id = ? AND owner = ? AND status = 'uploading'",
            (utc_now(), lease_expires_at(lease_s), job_id, owner),
        )
        return cursor.rowcount == 1


def recover_stale_publish_jobs(conn: sqlite3.Connection) -> list[str]:
    """Return uploading jobs whose lease expired and whose owner is gone to pending.

    Runs at window/process startup and keeps attempts/history, so a crashed uploader never
    blocks its queue and never silently re-sends: the resumed worker re-checks the remote
    state (session_uri / remote_video_id) before transmitting another byte.
    """
    now = utc_now()
    candidates = conn.execute(
        "SELECT id, owner FROM publish_job WHERE status = 'uploading' AND lease_expires_at <> ''"
        " AND lease_expires_at < ?",
        (now,),
    ).fetchall()
    # Pre-lease rows (crashed before the first heartbeat) carry an empty lease: reclaim those
    # whose owner is provably dead, never a row a live worker might still touch.
    ancient = conn.execute(
        "SELECT id, owner, started_at FROM publish_job WHERE status = 'uploading'"
        " AND (lease_expires_at = '' OR lease_expires_at IS NULL)",
    ).fetchall()
    recovered: list[str] = []
    with transaction(conn):
        for row in list(candidates) + list(ancient):
            if row["owner"] and owner_alive(row["owner"]):
                continue
            conn.execute(
                "UPDATE publish_job SET status = 'pending', owner = '', leased_at = '',"
                " lease_expires_at = '' WHERE id = ? AND status = 'uploading'",
                (row["id"],),
            )
            audit(conn, "publish.job.recovered", row["id"], {"owner": row["owner"]})
            recovered.append(row["id"])
    return recovered


def claim_r2_transfer(conn: sqlite3.Connection, transfer_id: str, owner: str, lease_s: int = LEASE_TTL_S) -> bool:
    """Atomically take a pending transfer. Returns True only for the winning process."""
    now = utc_now()
    with transaction(conn):
        cursor = conn.execute(
            "UPDATE r2_transfer SET status = 'running', owner = ?, leased_at = ?,"
            " lease_expires_at = ?, attempts = attempts + 1 WHERE id = ? AND status = 'pending'",
            (owner, now, lease_expires_at(lease_s), transfer_id),
        )
        won = cursor.rowcount == 1
        if won:
            audit(conn, "r2.transfer.claimed", transfer_id, {"owner": owner})
    return won


def refresh_r2_transfer_lease(conn: sqlite3.Connection, transfer_id: str, owner: str, lease_s: int = LEASE_TTL_S) -> bool:
    with transaction(conn):
        cursor = conn.execute(
            "UPDATE r2_transfer SET leased_at = ?, lease_expires_at = ?"
            " WHERE id = ? AND owner = ? AND status = 'running'",
            (utc_now(), lease_expires_at(lease_s), transfer_id, owner),
        )
        return cursor.rowcount == 1


def recover_stale_r2_transfers(conn: sqlite3.Connection) -> list[str]:
    """Return crashed transfers to pending. R2 uploads are content-addressed by key and the
    worker re-checks the remote size before resuming, so recovery never duplicates bytes."""
    now = utc_now()
    candidates = conn.execute(
        "SELECT id, owner FROM r2_transfer WHERE status = 'running' AND lease_expires_at <> ''"
        " AND lease_expires_at < ?",
        (now,),
    ).fetchall()
    ancient = conn.execute(
        "SELECT id, owner FROM r2_transfer WHERE status = 'running'"
        " AND (lease_expires_at = '' OR lease_expires_at IS NULL)",
    ).fetchall()
    recovered: list[str] = []
    with transaction(conn):
        for row in list(candidates) + list(ancient):
            if row["owner"] and owner_alive(row["owner"]):
                continue
            conn.execute(
                "UPDATE r2_transfer SET status = 'pending', owner = '', leased_at = '',"
                " lease_expires_at = '' WHERE id = ? AND status = 'running'",
                (row["id"],),
            )
            audit(conn, "r2.transfer.recovered", row["id"], {"owner": row["owner"]})
            recovered.append(row["id"])
    return recovered


def try_begin_import(conn: sqlite3.Connection, root_id: str, owner: str, mode: str = "incremental") -> str | None:
    """Claim one import run for a root. Returns the run id, or None when a live owner holds it.

    Stale runs (dead owner, or no heartbeat for IMPORT_STALE_S) are marked interrupted first,
    so a crashed import never blocks its folder forever.
    """
    now = utc_now()
    with transaction(conn):
        live = False
        stale: list[str] = []
        for row in conn.execute(
            "SELECT id, owner, heartbeat_at FROM import_run WHERE root_id = ? AND status = 'running'",
            (root_id,),
        ):
            heartbeat = str(row["heartbeat_at"] or "")
            fresh = bool(heartbeat) and heartbeat >= _stale_cutoff()
            if (row["owner"] and owner_alive(row["owner"])) or fresh:
                live = True
            else:
                stale.append(row["id"])
        for run_id in stale:
            conn.execute(
                "UPDATE import_run SET status = 'interrupted', finished_at = ? WHERE id = ?",
                (now, run_id),
            )
        if live:
            return None
        run_id = new_id()
        conn.execute(
            "INSERT INTO import_run (id, root_id, started_at, status, mode, owner, heartbeat_at)"
            " VALUES (?, ?, ?, 'running', ?, ?, ?)",
            (run_id, root_id, now, mode, owner, now),
        )
        return run_id


def _stale_cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=IMPORT_STALE_S)).isoformat(timespec="seconds")


def heartbeat_import(conn: sqlite3.Connection, run_id: str) -> None:
    conn.execute("UPDATE import_run SET heartbeat_at = ? WHERE id = ?", (utc_now(), run_id))


# ----------------------------------------------------------------------
# Per-project destinations, accounts and settings.
# ----------------------------------------------------------------------

def get_project_destination(conn: sqlite3.Connection, project_id: str, provider: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM project_destination WHERE project_id = ? AND provider = ?", (project_id, provider)
    ).fetchone()


def set_project_destination(
    conn: sqlite3.Connection,
    project_id: str,
    provider: str,
    *,
    account_id: str | None = None,
    bucket: str | None = None,
    prefix: str | None = None,
    defaults: dict[str, Any] | None = None,
) -> sqlite3.Row:
    """Assign a destination for one project. Missing fields keep their current values so the
    UI can update a single control without reading everything back first."""
    with transaction(conn):
        existing = get_project_destination(conn, project_id, provider)
        merged_defaults = dict(json.loads((existing["defaults_json"] if existing else "{}") or "{}"))
        if defaults:
            merged_defaults.update(defaults)
        conn.execute(
            "INSERT INTO project_destination (project_id, provider, account_id, bucket, prefix,"
            " defaults_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(project_id, provider) DO UPDATE SET"
            " account_id = excluded.account_id, bucket = excluded.bucket, prefix = excluded.prefix,"
            " defaults_json = excluded.defaults_json, updated_at = excluded.updated_at",
            (
                project_id,
                provider,
                account_id if account_id is not None else (existing["account_id"] if existing else None),
                bucket if bucket is not None else (existing["bucket"] if existing else ""),
                prefix if prefix is not None else (existing["prefix"] if existing else ""),
                json.dumps(merged_defaults, ensure_ascii=False),
                utc_now(),
            ),
        )
        audit(conn, "project.destination", project_id, {"provider": provider})
    row = get_project_destination(conn, project_id, provider)
    assert row is not None
    return row


def destination_defaults(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    try:
        data = json.loads(row["defaults_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def project_accounts(conn: sqlite3.Connection, project_id: str, provider: str) -> list[sqlite3.Row]:
    """Accounts explicitly assigned to this project. Unassigned accounts are invisible here:
    a project never inherits another project's destination without an explicit assignment."""
    return list(
        conn.execute(
            "SELECT a.* FROM publish_account a JOIN project_destination d"
            " ON d.account_id = a.id AND d.project_id = ? AND d.provider = ?"
            " WHERE a.provider = ? ORDER BY a.channel_title, a.channel_id",
            (project_id, provider, provider),
        )
    )


def unassigned_accounts(conn: sqlite3.Connection, provider: str) -> list[sqlite3.Row]:
    """Connected accounts no project has claimed yet — the assignment pool."""
    return list(
        conn.execute(
            "SELECT * FROM publish_account WHERE provider = ? AND id NOT IN"
            " (SELECT account_id FROM project_destination WHERE account_id IS NOT NULL)"
            " ORDER BY channel_title, channel_id",
            (provider,),
        )
    )


def assign_account(conn: sqlite3.Connection, project_id: str, provider: str, account_id: str) -> None:
    """Assign a channel to one project. A channel belongs to at most one project per provider:
    assigning it elsewhere moves it, so two projects can never publish to the same place."""
    with transaction(conn):
        account = conn.execute("SELECT * FROM publish_account WHERE id = ?", (account_id,)).fetchone()
        if account is None:
            raise ValueError(f"unknown account {account_id!r}")
        conn.execute(
            "UPDATE project_destination SET account_id = NULL"
            " WHERE provider = ? AND account_id = ? AND project_id <> ?",
            (provider, account_id, project_id),
        )
        set_project_destination(conn, project_id, provider, account_id=account_id)
        audit(conn, "project.account.assigned", project_id, {"provider": provider, "account": account_id})


def unassign_account(conn: sqlite3.Connection, project_id: str, provider: str) -> None:
    with transaction(conn):
        set_project_destination(conn, project_id, provider, account_id=None)
        audit(conn, "project.account.unassigned", project_id, {"provider": provider})


def get_project_setting(conn: sqlite3.Connection, project_id: str, key: str, default: str = "") -> str:
    row = conn.execute(
        "SELECT value FROM project_setting WHERE project_id = ? AND key = ?", (project_id, key)
    ).fetchone()
    return row["value"] if row else default


def set_project_setting(conn: sqlite3.Connection, project_id: str, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO project_setting (project_id, key, value) VALUES (?, ?, ?)"
        " ON CONFLICT(project_id, key) DO UPDATE SET value = excluded.value",
        (project_id, key, value),
    )


# ----------------------------------------------------------------------
# Project custom fields (metadata schemas) and per-asset custom values.
#
# Definitions live in project_custom_field; values live in asset_custom.
# Bodies: BodySignal's handbook fields come from its template; other projects
# define their own. Base columns (pattern/guide/chapter/series) stay queryable
# for every project; custom fields extend them without schema changes.
# ----------------------------------------------------------------------

def list_custom_fields(conn: sqlite3.Connection, project_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM project_custom_field WHERE project_id = ? ORDER BY position, key",
            (project_id,),
        )
    )


def set_custom_field(
    conn: sqlite3.Connection,
    project_id: str,
    key: str,
    label: str,
    field_type: str = "text",
    *,
    options_json: str = "",
    required: bool = False,
) -> sqlite3.Row:
    """Add or update a metadata field definition for one project."""
    cleaned = re.sub(r"[^a-z0-9_]", "_", key.strip().lower())[:64].strip("_")
    if not cleaned:
        raise ValueError("field key must contain letters or digits")
    if field_type not in ("text", "number", "choice", "bool"):
        raise ValueError(f"unknown field type {field_type!r}")
    with transaction(conn):
        row = conn.execute(
            "SELECT position FROM project_custom_field WHERE project_id = ? AND key = ?",
            (project_id, cleaned),
        ).fetchone()
        position = row["position"] if row else conn.execute(
            "SELECT COUNT(*) AS c FROM project_custom_field WHERE project_id = ?", (project_id,)
        ).fetchone()["c"]
        conn.execute(
            "INSERT INTO project_custom_field"
            " (project_id, key, label, field_type, options_json, required, position)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(project_id, key) DO UPDATE SET label = excluded.label,"
            " field_type = excluded.field_type, options_json = excluded.options_json,"
            " required = excluded.required",
            (project_id, cleaned, label.strip() or cleaned, field_type,
             options_json, 1 if required else 0, position),
        )
        audit(conn, "project.field.defined", project_id, {"key": cleaned, "type": field_type})
    row = conn.execute(
        "SELECT * FROM project_custom_field WHERE project_id = ? AND key = ?", (project_id, cleaned)
    ).fetchone()
    assert row is not None
    return row


def delete_custom_field(conn: sqlite3.Connection, project_id: str, key: str) -> None:
    with transaction(conn):
        conn.execute(
            "DELETE FROM asset_custom WHERE field = ? AND asset_id IN"
            " (SELECT id FROM asset WHERE project_id = ?)",
            (key, project_id),
        )
        conn.execute(
            "DELETE FROM project_custom_field WHERE project_id = ? AND key = ?", (project_id, key)
        )
        audit(conn, "project.field.deleted", project_id, {"key": key})


def get_asset_custom(conn: sqlite3.Connection, asset_id: str) -> dict[str, str]:
    return {
        row["field"]: row["value"]
        for row in conn.execute("SELECT field, value FROM asset_custom WHERE asset_id = ?", (asset_id,))
    }


def set_asset_custom(conn: sqlite3.Connection, asset_id: str, values: dict[str, str]) -> None:
    with transaction(conn):
        for field, value in values.items():
            if value is None or str(value) == "":
                conn.execute(
                    "DELETE FROM asset_custom WHERE asset_id = ? AND field = ?", (asset_id, field)
                )
            else:
                conn.execute(
                    "INSERT INTO asset_custom (asset_id, field, value) VALUES (?, ?, ?)"
                    " ON CONFLICT(asset_id, field) DO UPDATE SET value = excluded.value",
                    (asset_id, field, str(value)),
                )


def get_recent_projects(conn: sqlite3.Connection, limit: int = 8) -> list[str]:
    try:
        row = conn.execute("SELECT value FROM app_setting WHERE key = 'recent_projects'").fetchone()
    except sqlite3.Error:
        return []
    if not row:
        return []
    try:
        ids = json.loads(row["value"] or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(item) for item in ids if isinstance(item, str)][:limit]


def push_recent_project(conn: sqlite3.Connection, project_id: str, limit: int = 8) -> None:
    ids = [project_id] + [item for item in get_recent_projects(conn, limit) if item != project_id]
    conn.execute(
        "INSERT INTO app_setting (key, value) VALUES ('recent_projects', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (json.dumps(ids[:limit]),),
    )
