"""Library queries, review mutations and metadata export."""

from __future__ import annotations

import csv
import io
import json
import random
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import agnes, db

REVIEW_STATUSES = ("imported", "needs_review", "approved", "rejected", "editing", "ready", "exported", "published")
RIGHTS_STATUSES = ("unknown", "owned", "licensed", "third_party", "do_not_publish")

ASSET_SELECT = """
SELECT a.*,
       p.prompt_number        AS prompt_number,
       p.bracketed_id         AS bracketed_id,
       p.task_id              AS task_id,
       p.url                  AS source_url,
       p.prompt_text          AS prompt_text,
       p.pattern              AS prompt_pattern,
       p.guide                AS prompt_guide,
       p.chapter              AS prompt_chapter,
       p.status               AS source_status,
       b.label                AS batch_label,
       b.id                   AS batch_id,
       c.name                 AS collection_name,
       r.path                 AS root_path
FROM asset a
LEFT JOIN prompt_record p ON p.id = a.prompt_record_id
LEFT JOIN source_batch b  ON b.id = a.batch_id
LEFT JOIN collection c    ON c.id = a.collection_id
LEFT JOIN source_root r   ON r.id = b.root_id
"""

#: Characters each platform accepts. The editor shows a live counter against these limits.
PLATFORM_TEXT_LIMITS: dict[str, dict[str, int]] = {
    "youtube": {"title": 100, "description": 5000},
    "tiktok": {"title": 150, "description": 2200},
    "instagram": {"title": 125, "description": 2200},
    "zernio": {"title": 150, "description": 2200},
}
PLATFORMS = tuple(PLATFORM_TEXT_LIMITS)

SORTS = {
    "newest": "COALESCE(a.created_at, a.imported_at) DESC, a.filename ASC",
    "oldest": "COALESCE(a.created_at, a.imported_at) ASC, a.filename ASC",
    "filename": "a.filename ASC",
    "title": "COALESCE(NULLIF(a.title, ''), a.filename) COLLATE NOCASE ASC",
    "duration": "a.duration_s DESC",
    "duration_short": "a.duration_s ASC",
    "size": "a.size_bytes DESC",
    "smallest": "a.size_bytes ASC",
    "status": "a.review_status ASC, a.filename ASC",
    "pattern": "COALESCE(NULLIF(a.pattern, ''), '~') ASC, p.prompt_number ASC",
    "batch": "b.label ASC, p.prompt_number ASC",
    "prompt": "p.prompt_number ASC",
    "random": "random()",
}


@dataclass
class AssetFilter:
    project_id: str | None = None
    collection_id: str | None = None
    batch_id: str | None = None
    root_id: str | None = None
    review_status: Sequence[str] | None = None
    pattern: str | None = None
    guide: str | None = None
    chapter: str | None = None
    search: str | None = None
    #: Like ``search`` but also matches pattern, handbook, chapter and folder, which is what the
    #: Viewer's file browser promises. Kept separate so Library search stays predictable.
    wide_search: str | None = None
    favorite: bool | None = None
    publishable: bool | None = None
    unmatched_only: bool = False
    approved_only: bool = False
    #: Clips with no title, teaser, description or pattern: the ones that need attention before
    #: they can be published.
    missing_metadata: bool = False
    #: ISO timestamp lower bound on the import date, used by the "recently imported" filter.
    imported_since: str | None = None
    #: Case-insensitive filename/title substring that must *not* match.
    exclude_search: str | None = None
    min_duration: float | None = None
    max_duration: float | None = None
    aspect: str | None = None
    tag: str | None = None
    sort: str = "newest"
    limit: int | None = None
    offset: int = 0
    seed: int | None = None

    def where(self) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if self.project_id:
            clauses.append("a.project_id = ?")
            params.append(self.project_id)
        if self.collection_id:
            clauses.append("a.collection_id = ?")
            params.append(self.collection_id)
        if self.batch_id:
            clauses.append("a.batch_id = ?")
            params.append(self.batch_id)
        if self.root_id:
            clauses.append("r.id = ?")
            params.append(self.root_id)
        if self.review_status:
            clauses.append(f"a.review_status IN ({','.join('?' for _ in self.review_status)})")
            params.extend(self.review_status)
        if self.approved_only:
            clauses.append("a.review_status = 'approved'")
        if self.pattern:
            clauses.append("a.pattern = ?")
            params.append(self.pattern)
        if self.guide:
            clauses.append("a.guide = ?")
            params.append(self.guide)
        if self.chapter:
            clauses.append("a.chapter = ?")
            params.append(self.chapter)
        if self.search:
            like = f"%{self.search.strip()}%"
            clauses.append(
                "(a.filename LIKE ? OR a.title LIKE ? OR a.teaser LIKE ? OR a.description LIKE ?"
                " OR p.prompt_text LIKE ? OR p.bracketed_id LIKE ? OR p.task_id LIKE ?)"
            )
            params.extend([like] * 7)
        if self.wide_search and self.wide_search.strip():
            like = f"%{self.wide_search.strip()}%"
            clauses.append(
                "(a.filename LIKE ? OR a.title LIKE ? OR a.pattern LIKE ? OR a.guide LIKE ?"
                " OR a.chapter LIKE ? OR a.path LIKE ? OR c.name LIKE ? OR b.label LIKE ?"
                " OR r.path LIKE ?)"
            )
            params.extend([like] * 9)
        if self.favorite is not None:
            clauses.append("a.favorite = ?")
            params.append(1 if self.favorite else 0)
        if self.publishable is not None:
            clauses.append("a.publishable = ?")
            params.append(1 if self.publishable else 0)
        if self.unmatched_only:
            clauses.append("a.prompt_record_id IS NULL")
        if self.missing_metadata:
            clauses.append(
                "(COALESCE(a.title, '') = '' OR COALESCE(a.teaser, '') = ''"
                " OR COALESCE(a.description, '') = '' OR COALESCE(a.pattern, '') = '')"
            )
        if self.imported_since:
            clauses.append("COALESCE(a.created_at, a.imported_at) >= ?")
            params.append(self.imported_since)
        if self.exclude_search:
            not_like = f"%{self.exclude_search.strip()}%"
            clauses.append("a.filename NOT LIKE ? AND COALESCE(a.title, '') NOT LIKE ?")
            params.extend([not_like, not_like])
        if self.min_duration is not None:
            clauses.append("a.duration_s >= ?")
            params.append(self.min_duration)
        if self.max_duration is not None:
            clauses.append("a.duration_s <= ?")
            params.append(self.max_duration)
        if self.aspect == "vertical":
            clauses.append("a.height > a.width")
        elif self.aspect == "horizontal":
            clauses.append("a.width > a.height")
        elif self.aspect == "square":
            clauses.append("a.width = a.height")
        if self.tag:
            clauses.append("EXISTS (SELECT 1 FROM asset_tag t WHERE t.asset_id = a.id AND t.tag = ?)")
            params.append(self.tag)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def order(self) -> str:
        if self.sort == "random_seeded":
            # Stable SQL order first; the seeded shuffle is applied in Python so that the same
            # seed always yields the same sequence.
            return "a.id ASC"
        if self.sort == "random":
            return "random()"
        return SORTS.get(self.sort, SORTS["newest"])


def count(conn: sqlite3.Connection, filt: AssetFilter) -> int:
    where, params = filt.where()
    sql = f"SELECT COUNT(*) AS c FROM asset a {ASSET_SELECT.split('FROM asset a', 1)[1]}{where}"
    return int(conn.execute(sql, params).fetchone()["c"])


def query(conn: sqlite3.Connection, filt: AssetFilter) -> list[sqlite3.Row]:
    where, params = filt.where()
    sql = f"{ASSET_SELECT}{where} ORDER BY {filt.order()}"
    if filt.limit is not None:
        sql += " LIMIT ?"
        params.append(filt.limit)
        if filt.offset:
            sql += " OFFSET ?"
            params.append(filt.offset)
    rows = list(conn.execute(sql, params).fetchall())
    if filt.sort == "random_seeded":
        rng = random.Random(filt.seed if filt.seed is not None else 0)
        rng.shuffle(rows)
    return rows


def get_asset(conn: sqlite3.Connection, asset_id: str) -> sqlite3.Row | None:
    return conn.execute(f"{ASSET_SELECT} WHERE a.id = ?", (asset_id,)).fetchone()


def neighbors(
    conn: sqlite3.Connection, filt: AssetFilter, asset_id: str, pattern_only: bool = False
) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
    """Previous/next rows within the current filter (used by the vertical viewer)."""
    ordered = [row["id"] for row in query(conn, AssetFilter(**{**filt.__dict__, "limit": None, "offset": 0}))]
    if asset_id not in ordered:
        return None, None
    index = ordered.index(asset_id)
    previous = get_asset(conn, ordered[index - 1]) if index > 0 else None
    following = get_asset(conn, ordered[index + 1]) if index + 1 < len(ordered) else None
    return previous, following


def pattern_pool(conn: sqlite3.Connection, filt: AssetFilter, asset_id: str) -> list[sqlite3.Row]:
    """Clips sharing the active tag/pattern, for left/right navigation."""
    row = get_asset(conn, asset_id)
    if row is None:
        return []
    if row["pattern"]:
        sibling = AssetFilter(**{**filt.__dict__, "pattern": row["pattern"], "limit": None})
        return [r for r in query(conn, sibling) if r["id"] != asset_id]
    if row["collection_id"]:
        sibling = AssetFilter(**{**filt.__dict__, "collection_id": row["collection_id"], "limit": None})
        return [r for r in query(conn, sibling) if r["id"] != asset_id]
    return []


def projects(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM project ORDER BY name").fetchall())


def collections(conn: sqlite3.Connection, project_id: str | None) -> list[sqlite3.Row]:
    if project_id:
        return list(
            conn.execute(
                "SELECT c.*, (SELECT COUNT(*) FROM asset a WHERE a.collection_id = c.id) AS asset_count"
                " FROM collection c WHERE c.project_id = ? ORDER BY c.name",
                (project_id,),
            )
        )
    return list(
        conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM asset a WHERE a.collection_id = c.id) AS asset_count"
            " FROM collection c ORDER BY c.name"
        )
    )


def batches(conn: sqlite3.Connection, project_id: str | None) -> list[sqlite3.Row]:
    sql = (
        "SELECT b.*, r.path AS root_path, r.project_id,"
        " (SELECT COUNT(*) FROM asset a WHERE a.batch_id = b.id) AS asset_count"
        " FROM source_batch b JOIN source_root r ON r.id = b.root_id"
    )
    params: list[Any] = []
    if project_id:
        sql += " WHERE r.project_id = ?"
        params.append(project_id)
    sql += " ORDER BY b.label"
    return list(conn.execute(sql, params).fetchall())


def patterns(conn: sqlite3.Connection, project_id: str | None) -> list[tuple[str, int]]:
    sql = "SELECT pattern, COUNT(*) AS c FROM asset WHERE pattern <> ''"
    params: list[Any] = []
    if project_id:
        sql += " AND project_id = ?"
        params.append(project_id)
    sql += " GROUP BY pattern ORDER BY c DESC"
    return [(row["pattern"], int(row["c"])) for row in conn.execute(sql, params)]


def guides(conn: sqlite3.Connection, project_id: str | None) -> list[tuple[str, int]]:
    sql = "SELECT guide, COUNT(*) AS c FROM asset WHERE guide <> ''"
    params: list[Any] = []
    if project_id:
        sql += " AND project_id = ?"
        params.append(project_id)
    sql += " GROUP BY guide ORDER BY c DESC"
    return [(row["guide"], int(row["c"])) for row in conn.execute(sql, params)]


def chapters(conn: sqlite3.Connection, project_id: str | None, limit: int = 60) -> list[tuple[str, int]]:
    sql = "SELECT chapter, COUNT(*) AS c FROM asset WHERE chapter <> ''"
    params: list[Any] = []
    if project_id:
        sql += " AND project_id = ?"
        params.append(project_id)
    sql += " GROUP BY chapter ORDER BY chapter LIMIT ?"
    params.append(limit)
    return [(row["chapter"], int(row["c"])) for row in conn.execute(sql, params)]


def status_counts(conn: sqlite3.Connection, project_id: str | None) -> dict[str, int]:
    sql = "SELECT review_status, COUNT(*) AS c FROM asset"
    params: list[Any] = []
    if project_id:
        sql += " WHERE project_id = ?"
        params.append(project_id)
    sql += " GROUP BY review_status"
    return {row["review_status"]: int(row["c"]) for row in conn.execute(sql, params)}


def conflicts(conn: sqlite3.Connection, *, include_resolved: bool = False, kind: str | None = None) -> list[sqlite3.Row]:
    clauses = [] if include_resolved else ["c.resolved_at IS NULL"]
    params: list[Any] = []
    if kind:
        clauses.append("c.kind = ?")
        params.append(kind)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return list(
        conn.execute(
            f"SELECT c.*, a.filename AS asset_filename, b.label AS batch_label"
            f" FROM conflict c LEFT JOIN asset a ON a.id = c.asset_id"
            f" LEFT JOIN source_batch b ON b.id = c.batch_id{where}"
            f" ORDER BY CASE c.severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, c.created_at DESC",
            params,
        ).fetchall()
    )


def resolve_conflict(conn: sqlite3.Connection, conflict_id: str, resolution: str = "dismissed") -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE conflict SET resolved_at = ?, resolution = ? WHERE id = ?",
            (db.utc_now(), resolution, conflict_id),
        )


def update_asset(conn: sqlite3.Connection, asset_id: str, **fields: Any) -> None:
    allowed = {
        "review_status",
        "rights_status",
        "favorite",
        "publishable",
        "title",
        "teaser",
        "description",
        "notes",
        "pattern",
        "chapter",
        "public_title",
        "series",
        "caption",
        "collection_id",
        "prompt_record_id",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = db.utc_now()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    with db.transaction(conn):
        conn.execute(f"UPDATE asset SET {assignments} WHERE id = ?", (*updates.values(), asset_id))
        db.audit(conn, "asset.updated", asset_id, {k: v for k, v in fields.items() if k in allowed})


def set_tags(conn: sqlite3.Connection, asset_id: str, tags: Iterable[str], kind: str = "tag") -> None:
    cleaned = sorted({t.strip() for t in tags if t.strip()})
    with db.transaction(conn):
        conn.execute("DELETE FROM asset_tag WHERE asset_id = ? AND kind = ?", (asset_id, kind))
        conn.executemany(
            "INSERT OR IGNORE INTO asset_tag (asset_id, tag, kind) VALUES (?, ?, ?)",
            [(asset_id, tag, kind) for tag in cleaned],
        )


def tags_for(conn: sqlite3.Connection, asset_id: str, kind: str = "tag") -> list[str]:
    return [
        row["tag"]
        for row in conn.execute("SELECT tag FROM asset_tag WHERE asset_id = ? AND kind = ? ORDER BY tag", (asset_id, kind))
    ]


def platform_text(conn: sqlite3.Connection, asset_id: str) -> dict[str, dict[str, str]]:
    """Per-platform title/description overrides for one clip."""
    rows = conn.execute(
        "SELECT platform, title, description FROM asset_platform_text WHERE asset_id = ?", (asset_id,)
    ).fetchall()
    return {row["platform"]: {"title": row["title"], "description": row["description"]} for row in rows}


def set_platform_text(
    conn: sqlite3.Connection,
    asset_id: str,
    platform: str,
    *,
    title: str = "",
    description: str = "",
) -> None:
    """Store a platform override, refusing text longer than that platform accepts."""
    limits = PLATFORM_TEXT_LIMITS.get(platform)
    if limits is None:
        raise ValueError(f"unknown platform {platform!r}")
    if len(title) > limits["title"]:
        raise ValueError(f"{platform} titles are limited to {limits['title']} characters")
    if len(description) > limits["description"]:
        raise ValueError(f"{platform} descriptions are limited to {limits['description']} characters")
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO asset_platform_text (asset_id, platform, title, description, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(asset_id, platform) DO UPDATE SET"
            " title = excluded.title, description = excluded.description, updated_at = excluded.updated_at",
            (asset_id, platform, title.strip(), description.strip(), db.utc_now()),
        )
        db.audit(conn, "asset.platform_text", asset_id, {"platform": platform})


def publish_title(row: Any) -> str:
    """The title a viewer should see: the public title, falling back to the internal one."""
    try:
        public = str(row["public_title"] or "").strip()
    except (IndexError, KeyError):
        public = ""
    if public:
        return public
    title = str(row["title"] or "").strip()
    return title or title_fallback(row)


def manual_link(conn: sqlite3.Connection, asset_id: str, prompt_record_id: str | None) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE asset SET prompt_record_id = ?, match_method = ?, match_confidence = 1.0, updated_at = ? WHERE id = ?",
            (prompt_record_id, "manual" if prompt_record_id else "unmatched", db.utc_now(), asset_id),
        )
        conn.execute(
            "UPDATE conflict SET resolved_at = ?, resolution = 'manual link' WHERE asset_id = ? AND kind = 'unmatched_media'",
            (db.utc_now(), asset_id),
        )
        db.audit(conn, "asset.linked", asset_id, {"prompt_record_id": prompt_record_id})


def prompts_for_batch(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM prompt_record WHERE batch_id = ? ORDER BY prompt_number IS NULL, prompt_number", (batch_id,)
        ).fetchall()
    )


def metadata_export(conn: sqlite3.Connection, filt: AssetFilter) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in query(conn, filt):
        record = dict(row)
        record["tags"] = tags_for(conn, row["id"])
        out.append(record)
    return out


def to_csv(records: Sequence[dict[str, Any]]) -> str:
    if not records:
        return ""
    columns = [
        "id",
        "filename",
        "title",
        "teaser",
        "description",
        "pattern",
        "review_status",
        "rights_status",
        "favorite",
        "publishable",
        "duration_s",
        "width",
        "height",
        "batch_label",
        "collection_name",
        "prompt_number",
        "bracketed_id",
        "task_id",
        "source_url",
        "sha256",
        "path",
    ]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for record in records:
        writer.writerow(record)
    return buffer.getvalue()


def to_json(records: Sequence[dict[str, Any]]) -> str:
    return json.dumps(list(records), indent=2, ensure_ascii=False, default=str)


def write_metadata(conn: sqlite3.Connection, filt: AssetFilter, destination: Path, fmt: str = "json") -> Path:
    records = metadata_export(conn, filt)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "csv":
        destination.write_text(to_csv(records), encoding="utf-8")
    else:
        destination.write_text(to_json(records), encoding="utf-8")
    return destination


def search_prompts(conn: sqlite3.Connection, text: str, limit: int = 30) -> list[sqlite3.Row]:
    like = f"%{text.strip()}%"
    return list(
        conn.execute(
            "SELECT p.*, b.label AS batch_label FROM prompt_record p"
            " LEFT JOIN source_batch b ON b.id = p.batch_id"
            " WHERE p.prompt_text LIKE ? OR p.bracketed_id LIKE ? OR p.task_id LIKE ?"
            " ORDER BY p.prompt_number LIMIT ?",
            (like, like, like, limit),
        ).fetchall()
    )


def title_fallback(row: sqlite3.Row) -> str:
    """Display label for a clip when the user has not set a title."""
    if row["title"]:
        return row["title"]
    try:
        chapter = row["chapter"]
    except (KeyError, IndexError):
        chapter = ""
    if chapter:
        return str(chapter)
    prompt = row["prompt_text"]
    if prompt:
        title, _code, _family = agnes.derive_title_and_code(prompt)
        if title:
            return title
    return Path(row["filename"]).stem
