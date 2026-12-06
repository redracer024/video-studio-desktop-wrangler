"""Project workspace manager: templates, lifecycle, export and backup.

One catalogue database holds every project; isolation is by ``project_id`` on every
project-scoped row plus per-project destinations and settings. This module owns everything
that treats a project as a unit: creating from a template, renaming, archiving, deleting
(project rows only — shared original media files on disk are never touched), exporting a
project's rows to JSON (no secrets: tokens live only in the OS credential store), and
verified full-catalogue backups.

Media sharing rule: ``media_file``/``media_path`` are content identities keyed by hash.
Deleting a project removes its rows; media identities stay because other projects (or a
future re-import) may reference the same bytes.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import db

TEMPLATES: dict[str, dict[str, Any]] = {
    "behavioral-handbook": {
        "label": "Behavioral Handbook",
        "description": (
            "Pattern / guide / chapter metadata with Brutal and Recovery handbooks, "
            "R2 handbook-destination mapping and website chapter association."
        ),
        "r2_prefix": "video/handbooks/",
        "youtube_defaults": {"visibility": "private", "category": "22", "tags": []},
        "metadata_rules": {
            "kind": "handbook",
            "fields": ["pattern", "guide", "chapter"],
            "filename_pattern": "handbook",
        },
    },
    "animated-comedy": {
        "label": "Animated Comedy",
        "description": (
            "Series / event / sketch metadata with generation-prompt tracking and "
            "YouTube Shorts publishing defaults."
        ),
        "r2_prefix": "video/comedy/",
        "youtube_defaults": {"visibility": "unlisted", "category": "23", "tags": ["shorts"]},
        "metadata_rules": {
            "kind": "comedy",
            "fields": ["series", "pattern", "chapter"],
            "filename_pattern": "generic",
        },
    },
    "general": {
        "label": "General Video Publishing",
        "description": "Folders, tags, titles and descriptions. No BodySignal-specific assumptions.",
        "r2_prefix": "video/",
        "youtube_defaults": {"visibility": "private", "category": "22", "tags": []},
        "metadata_rules": {"kind": "generic", "fields": [], "filename_pattern": "generic"},
    },
}


def template_ids() -> list[str]:
    return list(TEMPLATES)


def template_label(template_id: str) -> str:
    return str(TEMPLATES.get(template_id, {}).get("label", template_id))


def ensure_destinations(conn: sqlite3.Connection, project_id: str, template: str = "general") -> None:
    """Seed youtube + r2 destination rows for a project (idempotent, never overwrites configured values)."""
    prefix = str(TEMPLATES.get(template, TEMPLATES["general"]).get("r2_prefix", "video/"))
    youtube_defaults = dict(TEMPLATES.get(template, TEMPLATES["general"]).get("youtube_defaults", {}))
    for provider in ("youtube", "r2"):
        if db.get_project_destination(conn, project_id, provider) is not None:
            continue
        db.set_project_destination(
            conn,
            project_id,
            provider,
            bucket="",
            prefix=prefix if provider == "r2" else "",
            defaults=youtube_defaults if provider == "youtube" else {},
        )


def create_project(
    conn: sqlite3.Connection,
    name: str,
    *,
    template: str = "general",
    description: str = "",
    slug: str | None = None,
) -> sqlite3.Row:
    """Create a project from a template, seeding its destinations. No catalogue rows are touched."""
    if template not in TEMPLATES:
        raise ValueError(f"unknown template {template!r} (expected one of {', '.join(TEMPLATES)})")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("project name must not be empty")
    with db.transaction(conn):
        row = db.get_or_create_project(conn, cleaned, slug)
        conn.execute(
            "UPDATE project SET template = ?, description = ?, status = 'active', archived_at = NULL WHERE id = ?",
            (template, description.strip(), row["id"]),
        )
        ensure_destinations(conn, row["id"], template)
        db.push_recent_project(conn, row["id"])
        db.audit(conn, "project.created", row["id"], {"name": cleaned, "template": template})
    row = conn.execute("SELECT * FROM project WHERE id = ?", (row["id"],)).fetchone()
    assert row is not None
    return row


def rename_project(conn: sqlite3.Connection, project_id: str, name: str) -> sqlite3.Row:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("project name must not be empty")
    with db.transaction(conn):
        existing = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        if existing is None:
            raise ValueError(f"unknown project {project_id!r}")
        slug = db.slugify(cleaned, "project")
        clash = conn.execute(
            "SELECT id FROM project WHERE slug = ? AND id <> ?", (slug, project_id)
        ).fetchone()
        if clash:
            slug = f"{slug}-{project_id[:8]}"
        conn.execute("UPDATE project SET name = ?, slug = ? WHERE id = ?", (cleaned, slug, project_id))
        db.audit(conn, "project.renamed", project_id, {"name": cleaned})
    row = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
    assert row is not None
    return row


def archive_project(conn: sqlite3.Connection, project_id: str) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET status = 'archived', archived_at = ? WHERE id = ?",
            (db.utc_now(), project_id),
        )
        db.audit(conn, "project.archived", project_id, {})


def unarchive_project(conn: sqlite3.Connection, project_id: str) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET status = 'active', archived_at = NULL WHERE id = ?",
            (project_id,),
        )
        db.audit(conn, "project.unarchived", project_id, {})


def list_projects(conn: sqlite3.Connection, *, include_archived: bool = False) -> list[dict[str, Any]]:
    sql = (
        "SELECT p.*, (SELECT COUNT(*) FROM asset a WHERE a.project_id = p.id) AS clips,"
        " (SELECT COUNT(*) FROM publish_job j WHERE j.project_id = p.id) AS jobs"
        " FROM project p"
    )
    if not include_archived:
        sql += " WHERE p.status <> 'archived'"
    sql += " ORDER BY p.name"
    return [dict(row) for row in conn.execute(sql).fetchall()]


def delete_project(conn: sqlite3.Connection, project_id: str) -> dict[str, int]:
    """Delete one project's rows. Shared original media files on disk are never touched, and
    ``media_file``/``media_path`` identities are kept: they are content hashes, not project data,
    and other projects (or a re-import) may reference the same bytes."""
    with db.transaction(conn):
        project = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            raise ValueError(f"unknown project {project_id!r}")
        removed: dict[str, int] = {}
        # Children first (foreign keys are enforced).
        conn.execute(
            "DELETE FROM asset_custom WHERE asset_id IN (SELECT id FROM asset WHERE project_id = ?)",
            (project_id,),
        )
        conn.execute("DELETE FROM asset_tag WHERE asset_id IN (SELECT id FROM asset WHERE project_id = ?)", (project_id,))
        conn.execute(
            "DELETE FROM asset_platform_text WHERE asset_id IN (SELECT id FROM asset WHERE project_id = ?)",
            (project_id,),
        )
        # Zernio posts link to this project's clips, not to the project itself: remove them
        # before the assets so the association is still visible.
        cursor = conn.execute(
            "DELETE FROM zernio_post WHERE asset_id IN (SELECT id FROM asset WHERE project_id = ?)",
            (project_id,),
        )
        removed["zernio_post"] = cursor.rowcount
        for table in ("asset", "publish_job", "r2_transfer"):
            cursor = conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_id,))
            removed[table] = cursor.rowcount
        conn.execute(
            "DELETE FROM publish_event WHERE job_id NOT IN (SELECT id FROM publish_job)",
        )
        # Review decisions and inventory belong to this project only. Other projects keep
        # their own r2_object rows and chapter assignments untouched.
        for table in ("chapter_assignment", "chapter_candidate_state", "chapter_event"):
            cursor = conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_id,))
            removed[table] = cursor.rowcount
        conn.execute(
            "DELETE FROM r2_object WHERE project_id = ?",
            (project_id,),
        )
        conn.execute(
            "DELETE FROM prompt_record WHERE batch_id IN"
            " (SELECT b.id FROM source_batch b JOIN source_root r ON r.id = b.root_id WHERE r.project_id = ?)",
            (project_id,),
        )
        conn.execute(
            "DELETE FROM conflict WHERE batch_id IN"
            " (SELECT b.id FROM source_batch b JOIN source_root r ON r.id = b.root_id WHERE r.project_id = ?)",
            (project_id,),
        )
        conn.execute(
            "DELETE FROM source_batch WHERE root_id IN (SELECT id FROM source_root WHERE project_id = ?)",
            (project_id,),
        )
        cursor = conn.execute("DELETE FROM source_root WHERE project_id = ?", (project_id,))
        removed["source_root"] = cursor.rowcount
        for table in ("collection", "edit_plan", "render", "brand_kit", "project_destination",
                      "project_setting", "project_custom_field"):
            cursor = conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_id,))
            removed[table] = cursor.rowcount
        conn.execute("DELETE FROM media_path WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM project WHERE id = ?", (project_id,))
        removed["project"] = 1
        db.audit(conn, "project.deleted", project_id, {"name": project["name"], "removed": removed})
    return removed


def export_project(conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """Portable snapshot of one project's rows. Never includes secrets: tokens live only in the
    OS credential store, and destinations export the account's channel — never its token key."""

    def dump(table: str, where: str = "project_id = ?") -> list[dict[str, Any]]:
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE {where}", (project_id,))]

    project = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
    if project is None:
        raise ValueError(f"unknown project {project_id!r}")
    destinations = []
    for row in conn.execute("SELECT * FROM project_destination WHERE project_id = ?", (project_id,)):
        entry = dict(row)
        account = (
            conn.execute(
                "SELECT provider, channel_id, channel_title, channel_handle FROM publish_account WHERE id = ?",
                (entry["account_id"],),
            ).fetchone()
            if entry["account_id"]
            else None
        )
        entry["account"] = dict(account) if account else None
        del entry["account_id"]
        destinations.append(entry)
    return {
        "format": "video-studio-project/1",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "project": dict(project),
        "destinations": destinations,
        "settings": dump("project_setting"),
        "custom_fields": dump("project_custom_field"),
        "collections": dump("collection"),
        "assets": dump("asset"),
        "asset_tags": [
            dict(row)
            for row in conn.execute(
                "SELECT t.* FROM asset_tag t JOIN asset a ON a.id = t.asset_id WHERE a.project_id = ?",
                (project_id,),
            )
        ],
        "asset_custom": [
            dict(row)
            for row in conn.execute(
                "SELECT c.* FROM asset_custom c JOIN asset a ON a.id = c.asset_id WHERE a.project_id = ?",
                (project_id,),
            )
        ],
        "platform_text": [
            dict(row)
            for row in conn.execute(
                "SELECT p.* FROM asset_platform_text p JOIN asset a ON a.id = p.asset_id WHERE a.project_id = ?",
                (project_id,),
            )
        ],
        "edit_plans": dump("edit_plan"),
        "renders": dump("render"),
        "brand_kits": dump("brand_kit"),
        "publish_jobs": dump("publish_job"),
    }


def backup_catalog(db_path: str | Path, dest_dir: str | Path | None = None) -> dict[str, str]:
    """Verified full backup via the SQLite backup API (safe on a live database).

    Returns paths; raises on integrity failure. Never touches the production file in place.
    """
    from .paths import data_dir

    source = Path(db_path)
    target_dir = Path(dest_dir) if dest_dir else data_dir() / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"library-backup-{stamp}.sqlite3"
    source_conn = sqlite3.connect(f"file:{source}?mode=ro", timeout=30.0)
    try:
        dest_conn = sqlite3.connect(str(target))
        try:
            with dest_conn:
                source_conn.backup(dest_conn)
        finally:
            dest_conn.close()
    finally:
        source_conn.close()
    check = sqlite3.connect(f"file:{target}?mode=ro")
    try:
        ok = check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        check.close()
    if not ok:
        target.unlink(missing_ok=True)
        raise RuntimeError(f"backup of {source} failed its integrity check")
    counts = count_backup(target)
    counts_path = target.with_suffix("").with_suffix(".counts.json")
    counts_path = target.parent / (target.stem + ".counts.json")
    counts_path.write_text(json.dumps(counts, indent=2), encoding="utf-8")
    return {"backup": str(target), "counts": str(counts_path)}


def count_backup(path: str | Path) -> dict[str, int | str]:
    from . import db as _db

    conn = sqlite3.connect(f"file:{path}?mode=ro", timeout=30.0)
    try:
        conn.row_factory = sqlite3.Row
        out: dict[str, int | str] = dict(_db.table_counts(conn))
        out["schema"] = _db.current_version(conn)
    finally:
        conn.close()
    return out


def get_last_project_id(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute("SELECT value FROM app_setting WHERE key = 'last_project_id'").fetchone()
    except sqlite3.Error:
        return ""
    return str(row["value"]) if row and row["value"] else ""


def set_last_project_id(conn: sqlite3.Connection, project_id: str) -> None:
    conn.execute(
        "INSERT INTO app_setting (key, value) VALUES ('last_project_id', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (project_id,),
    )
