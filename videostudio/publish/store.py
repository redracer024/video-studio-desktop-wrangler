"""Persistence for publishing: accounts, jobs, events and upload targets.

The catalogue database is the single source of truth for publishing history. Credentials stay
in the OS credential store; only the opaque ``token_key`` is written here, so a copied or
backed-up database never contains a refresh token.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from .. import db, media
from .types import (
    DEFAULT_CATEGORY,
    DEFAULT_DAILY_UPLOAD_LIMIT,
    PublishError,
    THUMBNAIL_QUOTA_COST,
    UPLOAD_QUOTA_COST,
    VALIDATION,
    UploadMetadata,
    can_transition,
    dedupe_tags,
    thumbnail_problem,
)

ACCOUNT_STATUSES = ("connected", "revoked", "error", "expired")
JOB_FIELDS = {
    "status",
    "progress",
    "bytes_sent",
    "bytes_total",
    "session_uri",
    "remote_video_id",
    "remote_url",
    "processing_status",
    "attempts",
    "error_kind",
    "error_message",
    "started_at",
    "finished_at",
    "visibility",
    "title",
    "description",
    "tags",
    "category_id",
    "made_for_kids",
    "synthetic_disclosure",
    "publish_at",
    "thumbnail_path",
    "thumbnail_status",
    "account_id",
    "channel_id",
    "channel_title",
    "source_path",
    "source_bytes",
    "source_duration_s",
    "source_sha256",
    "render_id",
    "source_kind",
    "error_history",
}


# ---------------------------------------------------------------------- accounts
def upsert_account(
    conn: sqlite3.Connection,
    provider: str,
    channel_id: str,
    *,
    title: str = "",
    handle: str = "",
    token_key: str = "",
    scopes: Sequence[str] = (),
    status: str = "connected",
    error: str = "",
) -> sqlite3.Row:
    now = db.utc_now()
    with db.transaction(conn):
        existing = conn.execute(
            "SELECT * FROM publish_account WHERE provider = ? AND channel_id = ?", (provider, channel_id)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE publish_account SET channel_title = ?, channel_handle = ?, token_key = ?, scopes = ?,"
                " status = ?, last_checked_at = ?, last_error = ? WHERE id = ?",
                (
                    title or existing["channel_title"],
                    handle or existing["channel_handle"],
                    token_key or existing["token_key"],
                    " ".join(scopes) if scopes else existing["scopes"],
                    status,
                    now,
                    error,
                    existing["id"],
                ),
            )
            account_id = existing["id"]
        else:
            account_id = db.new_id()
            conn.execute(
                "INSERT INTO publish_account (id, provider, channel_id, channel_title, channel_handle, token_key,"
                " scopes, status, connected_at, last_checked_at, last_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    account_id,
                    provider,
                    channel_id,
                    title,
                    handle,
                    token_key,
                    " ".join(scopes),
                    status,
                    now,
                    now,
                    error,
                ),
            )
        db.audit(conn, "publish.account.connected", account_id, {"provider": provider, "channel_id": channel_id})
    row = conn.execute("SELECT * FROM publish_account WHERE id = ?", (account_id,)).fetchone()
    assert row is not None
    return row


def account_rows(conn: sqlite3.Connection, provider: str | None = None) -> list[sqlite3.Row]:
    if provider:
        return list(
            conn.execute(
                "SELECT * FROM publish_account WHERE provider = ? ORDER BY channel_title, channel_id", (provider,)
            )
        )
    return list(conn.execute("SELECT * FROM publish_account ORDER BY provider, channel_title, channel_id"))


def account(conn: sqlite3.Connection, account_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM publish_account WHERE id = ?", (account_id,)).fetchone()


def account_for_channel(conn: sqlite3.Connection, provider: str, channel_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM publish_account WHERE provider = ? AND channel_id = ?", (provider, channel_id)
    ).fetchone()


def set_account_status(conn: sqlite3.Connection, account_id: str, status: str, *, error: str = "") -> None:
    if status not in ACCOUNT_STATUSES:
        raise ValueError(f"unknown account status {status!r}")
    with db.transaction(conn):
        conn.execute(
            "UPDATE publish_account SET status = ?, last_checked_at = ?, last_error = ? WHERE id = ?",
            (status, db.utc_now(), error[:2000], account_id),
        )
        db.audit(conn, "publish.account." + status, account_id, {"error": error[:400]})


def delete_account(conn: sqlite3.Connection, account_id: str) -> None:
    with db.transaction(conn):
        conn.execute("DELETE FROM publish_account WHERE id = ?", (account_id,))
        db.audit(conn, "publish.account.disconnected", account_id, {})


# ---------------------------------------------------------------------- upload targets
@dataclass
class TargetFile:
    """The exact file that will be uploaded, validated with ffprobe."""

    path: Path
    kind: str = "original"
    asset_id: str = ""
    render_id: str = ""
    label: str = ""
    size_bytes: int = 0
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    sha256: str = ""

    @property
    def exists(self) -> bool:
        return self.path.is_file()

    def describe(self) -> str:
        bits = [self.path.name, f"{self.size_bytes / (1024 * 1024):.1f} MB"]
        if self.duration_s:
            bits.append(f"{self.duration_s:.2f}s")
        if self.width and self.height:
            bits.append(f"{self.width}×{self.height}")
        return " · ".join(bits)


def validate_target(path: Path | str, **kwargs: Any) -> TargetFile:
    """Probe a candidate upload and refuse anything YouTube would reject."""
    target = Path(path)
    if not target.is_file():
        raise PublishError(f"File to upload does not exist: {target}", VALIDATION)
    size = target.stat().st_size
    if size <= 0:
        raise PublishError(f"{target.name} is empty (0 bytes).", VALIDATION)
    try:
        info = media.probe(target)
    except Exception as exc:  # noqa: BLE001 - MediaError or missing toolchain
        raise PublishError(f"{target.name} is not a readable video: {exc}", VALIDATION) from exc
    if not info.vcodec:
        raise PublishError(f"{target.name} has no video stream.", VALIDATION)
    return TargetFile(
        path=target,
        size_bytes=size,
        duration_s=info.duration_s,
        width=info.width,
        height=info.height,
        sha256=media.sha256_file(target),
        **kwargs,
    )


def validate_thumbnail(path: Path | str) -> Path:
    """Refuse a custom thumbnail before it is stored on a job."""
    problem = thumbnail_problem(path)
    if problem:
        raise PublishError(problem, VALIDATION)
    return Path(path)


def render_targets(conn: sqlite3.Connection, project_id: str | None, limit: int = 40) -> list[sqlite3.Row]:
    """Finished renders, newest first — the "edited / branded / multi-clip" options."""
    sql = (
        "SELECT r.*, p.name AS plan_name FROM render r LEFT JOIN edit_plan p ON p.id = r.edit_plan_id"
        " WHERE r.status = 'ok'"
    )
    params: list[Any] = []
    if project_id:
        sql += " AND r.project_id = ?"
        params.append(project_id)
    sql += " ORDER BY r.started_at DESC LIMIT ?"
    params.append(limit)
    return list(conn.execute(sql, params).fetchall())


def assets_for_render(conn: sqlite3.Connection, render_id: str) -> list[str]:
    """Assets that appear in a render's edit plan (used to attach history to clips)."""
    row = conn.execute("SELECT edl FROM edit_plan WHERE id = (SELECT edit_plan_id FROM render WHERE id = ?)", (render_id,)).fetchone()
    if row is None or not row["edl"]:
        return []
    try:
        plan = json.loads(row["edl"])
    except (TypeError, json.JSONDecodeError):
        return []
    out: list[str] = []
    for segment in plan.get("segments") or []:
        asset_id = str(segment.get("asset_id") or "")
        if asset_id:
            out.append(asset_id)
    return out


# ---------------------------------------------------------------------- jobs
def create_job(
    conn: sqlite3.Connection,
    *,
    provider: str,
    account: sqlite3.Row,
    target: TargetFile,
    metadata: UploadMetadata,
    asset_id: str | None = None,
) -> sqlite3.Row:
    problems = metadata.validate()
    if problems:
        raise PublishError(" ".join(problems), VALIDATION)
    if not target.exists:
        raise PublishError(f"File to upload does not exist: {target.path}", VALIDATION)
    now = db.utc_now()
    job_id = db.new_id()
    # Ownership: a job always belongs to exactly one project, derived from its source.
    # Renders carry their project; clip jobs resolve through the asset.
    project_id = ""
    if target.render_id:
        owner_row = conn.execute(
            "SELECT project_id FROM render WHERE id = ?", (target.render_id,)
        ).fetchone()
        project_id = str(owner_row["project_id"] or "") if owner_row else ""
    if not project_id and asset_id:
        owner_row = conn.execute("SELECT project_id FROM asset WHERE id = ?", (asset_id,)).fetchone()
        project_id = str(owner_row["project_id"] or "") if owner_row else ""
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO publish_job (id, project_id, provider, account_id, channel_id, channel_title, asset_id, render_id,"
            " source_kind, source_path, source_sha256, source_bytes, source_duration_s, title, description, tags,"
            " category_id, visibility, made_for_kids, synthetic_disclosure, publish_at, thumbnail_path, status,"
            " bytes_total, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
            (
                job_id,
                project_id,
                provider,
                account["id"],
                account["channel_id"],
                account["channel_title"],
                asset_id,
                target.render_id or None,
                target.kind,
                str(target.path),
                target.sha256,
                target.size_bytes,
                target.duration_s,
                metadata.title,
                metadata.description,
                json.dumps(dedupe_tags(metadata.tags), ensure_ascii=False),
                metadata.category_id or DEFAULT_CATEGORY,
                metadata.visibility,
                1 if metadata.made_for_kids else 0,
                1 if metadata.synthetic_disclosure else 0,
                metadata.publish_at or None,
                metadata.thumbnail_path or "",
                target.size_bytes,
                now,
                now,
            ),
        )
        db.audit(conn, "publish.job.created", job_id, {"asset_id": asset_id, "channel": account["channel_id"]})
    row = job(conn, job_id)
    assert row is not None
    return row


def job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT j.*, a.channel_title AS account_title, ast.filename AS asset_filename,"
        " ast.title AS asset_title, r.path AS render_path"
        " FROM publish_job j"
        " LEFT JOIN publish_account a ON a.id = j.account_id"
        " LEFT JOIN asset ast ON ast.id = j.asset_id"
        " LEFT JOIN render r ON r.id = j.render_id"
        " WHERE j.id = ?",
        (job_id,),
    ).fetchone()


def jobs(
    conn: sqlite3.Connection,
    *,
    statuses: Iterable[str] | None = None,
    limit: int = 200,
    channel_id: str | None = None,
    project_id: str | None = None,
) -> list[sqlite3.Row]:
    clauses: list[str] = []
    params: list[Any] = []
    if statuses:
        values = list(statuses)
        clauses.append(f"j.status IN ({','.join('?' for _ in values)})")
        params.extend(values)
    if channel_id:
        clauses.append("j.channel_id = ?")
        params.append(channel_id)
    if project_id is not None:
        clauses.append("j.project_id = ?")
        params.append(project_id)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    return list(
        conn.execute(
            "SELECT j.*, a.channel_title AS account_title, ast.filename AS asset_filename,"
            " ast.title AS asset_title"
            " FROM publish_job j"
            " LEFT JOIN publish_account a ON a.id = j.account_id"
            " LEFT JOIN asset ast ON ast.id = j.asset_id"
            f"{where} ORDER BY j.created_at DESC, j.rowid DESC LIMIT ?",
            params,
        ).fetchall()
    )


def queued_jobs(conn: sqlite3.Connection, project_id: str | None = None) -> list[sqlite3.Row]:
    """Pending jobs in the order the user added them (FIFO), unlike the newest-first history.

    Pass a project id to drain one project's queue; ``None`` keeps the legacy global order
    (used by the CLI and by tests that do not model projects).
    """
    clauses = ["j.status = 'pending'"]
    params: list[Any] = []
    if project_id is not None:
        clauses.append("j.project_id = ?")
        params.append(project_id)
    return list(
        conn.execute(
            "SELECT j.*, a.channel_title AS account_title, ast.filename AS asset_filename,"
            " ast.title AS asset_title"
            " FROM publish_job j"
            " LEFT JOIN publish_account a ON a.id = j.account_id"
            " LEFT JOIN asset ast ON ast.id = j.asset_id"
            f" WHERE {' AND '.join(clauses)} ORDER BY j.created_at ASC, j.rowid ASC LIMIT 500",
            params,
        ).fetchall()
    )


def history_for_asset(conn: sqlite3.Connection, asset_id: str, limit: int = 20) -> list[sqlite3.Row]:
    """Publication history for a clip, including uploads of renders that contain it."""
    rows = list(
        conn.execute(
            "SELECT j.*, a.channel_title AS account_title FROM publish_job j"
            " LEFT JOIN publish_account a ON a.id = j.account_id"
            " WHERE j.asset_id = ? ORDER BY j.created_at DESC LIMIT ?",
            (asset_id, limit),
        ).fetchall()
    )
    seen = {row["id"] for row in rows}
    for render_row in conn.execute(
        "SELECT id FROM render WHERE status = 'ok' AND started_at > datetime('now', '-90 days')"
    ):
        if asset_id not in assets_for_render(conn, render_row["id"]):
            continue
        for row in conn.execute(
            "SELECT j.*, a.channel_title AS account_title FROM publish_job j"
            " LEFT JOIN publish_account a ON a.id = j.account_id"
            " WHERE j.render_id = ? ORDER BY j.created_at DESC LIMIT ?",
            (render_row["id"], limit),
        ):
            if row["id"] not in seen:
                rows.append(row)
                seen.add(row["id"])
    rows.sort(key=lambda r: str(r["created_at"]), reverse=True)
    return rows[:limit]


def published_for_asset(conn: sqlite3.Connection, asset_id: str, channel_id: str = "") -> list[sqlite3.Row]:
    sql = "SELECT * FROM publish_job WHERE asset_id = ? AND status = 'published' AND remote_video_id <> ''"
    params: list[Any] = [asset_id]
    if channel_id:
        sql += " AND channel_id = ?"
        params.append(channel_id)
    return list(conn.execute(sql, params).fetchall())


def duplicate_warning(conn: sqlite3.Connection, asset_id: str, channel_id: str = "") -> str:
    rows = published_for_asset(conn, asset_id, channel_id)
    if not rows:
        return ""
    titles = ", ".join(f"\"{row['title'][:40]}\" ({row['remote_video_id']})" for row in rows[:3])
    return f"This clip is already on YouTube: {titles}."


def update_job(conn: sqlite3.Connection, job_id: str, **fields: Any) -> sqlite3.Row | None:
    current = conn.execute("SELECT * FROM publish_job WHERE id = ?", (job_id,)).fetchone()
    if current is None:
        return None
    updates = {key: value for key, value in fields.items() if key in JOB_FIELDS}
    if "status" in updates and updates["status"] != current["status"]:
        if not can_transition(current["status"], str(updates["status"])):
            raise ValueError(f"cannot move publishing job from {current['status']} to {updates['status']}")
    if "tags" in updates and not isinstance(updates["tags"], str):
        updates["tags"] = json.dumps(dedupe_tags(updates["tags"]), ensure_ascii=False)
    if not updates:
        return job(conn, job_id)
    updates["updated_at"] = db.utc_now()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    with db.transaction(conn):
        conn.execute(f"UPDATE publish_job SET {assignments} WHERE id = ?", (*updates.values(), job_id))
    return job(conn, job_id)


def set_status(conn: sqlite3.Connection, job_id: str, status: str, **extra: Any) -> sqlite3.Row | None:
    fields = {"status": status, **extra}
    if status in ("published", "failed", "canceled", "unverified") and "finished_at" not in fields:
        fields["finished_at"] = db.utc_now()
    row = update_job(conn, job_id, **fields)
    record_event(conn, job_id, "status." + status, str(extra.get("error_message") or ""))
    return row


def record_event(conn: sqlite3.Connection, job_id: str, kind: str, message: str = "") -> None:
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO publish_event (id, job_id, at, kind, message) VALUES (?, ?, ?, ?, ?)",
            (db.new_id(), job_id, db.utc_now(), kind, message[:2000]),
        )


def events(conn: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM publish_event WHERE job_id = ? ORDER BY at, rowid", (job_id,)).fetchall()
    )


def append_error(conn: sqlite3.Connection, job_id: str, kind: str, message: str) -> None:
    row = conn.execute("SELECT error_history FROM publish_job WHERE id = ?", (job_id,)).fetchone()
    history: list[dict[str, Any]] = []
    if row and row["error_history"]:
        try:
            loaded = json.loads(row["error_history"])
            history = loaded if isinstance(loaded, list) else []
        except json.JSONDecodeError:
            history = []
    history.append({"at": db.utc_now(), "kind": kind, "message": message[:1000]})
    update_job(conn, job_id, error_history=json.dumps(history[-20:], ensure_ascii=False), error_kind=kind,
               error_message=message[:2000])
    record_event(conn, job_id, "error." + kind, message)


def error_history(conn: sqlite3.Connection, job_id: str) -> list[dict[str, Any]]:
    row = conn.execute("SELECT error_history FROM publish_job WHERE id = ?", (job_id,)).fetchone()
    if row is None or not row["error_history"]:
        return []
    try:
        loaded = json.loads(row["error_history"])
    except json.JSONDecodeError:
        return []
    return loaded if isinstance(loaded, list) else []


def job_metadata(row: sqlite3.Row | dict[str, Any]) -> UploadMetadata:
    tags = row["tags"]
    if isinstance(tags, str):
        try:
            tags = json.loads(tags or "[]")
        except json.JSONDecodeError:
            tags = []
    return UploadMetadata(
        title=str(row["title"] or ""),
        description=str(row["description"] or ""),
        tags=list(tags or []),
        category_id=str(row["category_id"] or DEFAULT_CATEGORY),
        visibility=str(row["visibility"] or "private"),
        made_for_kids=bool(row["made_for_kids"]),
        synthetic_disclosure=bool(row["synthetic_disclosure"]),
        publish_at=str(row["publish_at"] or ""),
        thumbnail_path=str(row["thumbnail_path"] or ""),
    )


# ---------------------------------------------------------------------- quota
def uploads_started(conn: sqlite3.Connection, hours: int = 24) -> int:
    """Uploads started in the window — the count YouTube bills against its upload bucket."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM publish_job WHERE started_at IS NOT NULL"
        " AND started_at >= datetime('now', ?)",
        (f"-{int(hours)} hours",),
    ).fetchone()
    return int(row["c"] if row else 0)


def quota_units_used(conn: sqlite3.Connection, hours: int = 24) -> int:
    """Units billed in the window: one per upload, plus 50 per custom thumbnail."""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM publish_job WHERE started_at IS NOT NULL"
        " AND thumbnail_path <> '' AND started_at >= datetime('now', ?)",
        (f"-{int(hours)} hours",),
    ).fetchone()
    thumbnails = int(row["c"] if row else 0)
    return uploads_started(conn, hours) * UPLOAD_QUOTA_COST + thumbnails * THUMBNAIL_QUOTA_COST


def quota_remaining(conn: sqlite3.Connection, daily_units: int, hours: int = 24) -> int:
    return max(0, int(daily_units) - quota_units_used(conn, hours))


def can_upload_now(
    conn: sqlite3.Connection,
    daily_units: int,
    upload_limit: int = DEFAULT_DAILY_UPLOAD_LIMIT,
    *,
    thumbnail: bool = False,
) -> tuple[bool, str]:
    """Check both documented limits before starting another upload."""
    uploads = uploads_started(conn)
    if upload_limit and uploads >= int(upload_limit):
        return False, (
            f"Daily upload limit reached: {uploads} of {int(upload_limit)} uploads in the last 24h "
            "(YouTube's Video Uploads bucket). Raise the limit in Settings only if your project "
            "has a higher allowance."
        )
    used = quota_units_used(conn)
    projected = used + UPLOAD_QUOTA_COST + (THUMBNAIL_QUOTA_COST if thumbnail else 0)
    if projected > int(daily_units):
        return False, (
            f"Daily YouTube quota guard: {used:,} of {int(daily_units):,} units used in the last "
            f"24h, and the next upload needs {projected - used} more unit(s). Raise the budget in "
            "Settings only if your Google project has a higher quota."
        )
    return True, ""


@dataclass
class QueueSummary:
    pending: int = 0
    uploading: int = 0
    published: int = 0
    failed: int = 0
    unverified: int = 0
    canceled: int = 0
    needs_auth: int = 0
    blocked_quota: int = 0
    extra: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_rows(cls, rows: Iterable[sqlite3.Row]) -> "QueueSummary":
        summary = cls()
        for row in rows:
            name = str(row["status"])
            if hasattr(summary, name):
                setattr(summary, name, getattr(summary, name) + 1)
            else:  # pragma: no cover - defensive
                summary.extra[name] = summary.extra.get(name, 0) + 1
        return summary

    def describe(self) -> str:
        parts = [
            f"{self.pending} queued",
            f"{self.uploading} uploading",
            f"{self.published} published",
        ]
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.unverified:
            parts.append(f"{self.unverified} unverified")
        if self.needs_auth:
            parts.append(f"{self.needs_auth} need re-auth")
        if self.blocked_quota:
            parts.append(f"{self.blocked_quota} blocked by quota")
        return " · ".join(parts)
