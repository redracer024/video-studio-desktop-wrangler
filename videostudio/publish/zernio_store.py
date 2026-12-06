"""Persistence for Zernio posts.

Zernio keeps the canonical post, so this table is the local audit trail: which file went out,
to which accounts, what Zernio answered, and when. The API key is never stored here (it lives in
the OS credential store), so the catalogue can be copied or backed up safely.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Sequence

from .. import db
from .types import VALIDATION, PublishError

POST_STATUSES = ("draft", "uploading", "scheduled", "publishing", "published", "partial", "failed")
UPDATABLE = {
    "title",
    "content",
    "media_path",
    "media_url",
    "accounts",
    "platforms",
    "status",
    "scheduled_for",
    "remote_id",
    "error",
    "asset_id",
    "render_id",
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _accounts_payload(accounts: Sequence[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for account in accounts:
        if isinstance(account, dict):
            out.append({"id": str(account.get("id") or ""), "platform": str(account.get("platform") or "")})
        else:
            out.append({"id": str(getattr(account, "id", "")), "platform": str(getattr(account, "platform", ""))})
    return out


def create_post(
    conn: sqlite3.Connection,
    *,
    title: str = "",
    content: str = "",
    media_path: str = "",
    accounts: Sequence[Any] = (),
    status: str = "draft",
    scheduled_for: str = "",
    asset_id: str = "",
    render_id: str = "",
) -> sqlite3.Row:
    if status not in POST_STATUSES:
        raise PublishError(f"Unknown Zernio post status {status!r}", VALIDATION)
    stored_accounts = _accounts_payload(accounts)
    now = db.utc_now()
    post_id = db.new_id()
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO zernio_post (id, asset_id, render_id, title, content, media_path, media_url,"
            " accounts, platforms, status, scheduled_for, remote_id, error, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, '', '', ?, ?)",
            (
                post_id,
                asset_id or None,
                render_id or None,
                title,
                content,
                media_path,
                _json(stored_accounts),
                _json(sorted({entry["platform"] for entry in stored_accounts if entry["platform"]})),
                status,
                scheduled_for,
                now,
                now,
            ),
        )
        db.audit(conn, "zernio.post.created", post_id, {"status": status, "media": media_path})
    return get_post(conn, post_id)  # type: ignore[return-value]


def update_post(conn: sqlite3.Connection, post_id: str, **fields: Any) -> sqlite3.Row:
    unknown = set(fields) - UPDATABLE
    if unknown:
        raise PublishError(f"Cannot update Zernio post field(s): {', '.join(sorted(unknown))}", VALIDATION)
    if "status" in fields and fields["status"] not in POST_STATUSES:
        raise PublishError(f"Unknown Zernio post status {fields['status']!r}", VALIDATION)
    if not fields:
        return get_post(conn, post_id)  # type: ignore[return-value]
    fields["updated_at"] = db.utc_now()
    assignments = ", ".join(f"{name} = ?" for name in fields)
    values = [fields[name] for name in fields]
    with db.transaction(conn):
        conn.execute(f"UPDATE zernio_post SET {assignments} WHERE id = ?", (*values, post_id))
    row = get_post(conn, post_id)
    if row is None:
        raise PublishError(f"No Zernio post {post_id!r} in the catalogue", VALIDATION)
    return row


def mark_uploaded(
    conn: sqlite3.Connection,
    post_id: str,
    *,
    media_url: str,
    remote_id: str,
    status: str,
    scheduled_for: str = "",
) -> sqlite3.Row:
    return update_post(
        conn,
        post_id,
        media_url=media_url,
        remote_id=remote_id,
        status=status,
        scheduled_for=scheduled_for,
        error="",
    )


def mark_failed(conn: sqlite3.Connection, post_id: str, message: str) -> sqlite3.Row:
    return update_post(conn, post_id, status="failed", error=str(message)[:600])


def get_post(conn: sqlite3.Connection, post_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM zernio_post WHERE id = ?", (post_id,)).fetchone()


def recent_posts(conn: sqlite3.Connection, limit: int = 25) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM zernio_post ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall())


def posts_for_asset(conn: sqlite3.Connection, asset_id: str, limit: int = 20) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM zernio_post WHERE asset_id = ? ORDER BY created_at DESC LIMIT ?",
            (asset_id, limit),
        ).fetchall()
    )


def duplicate_of(conn: sqlite3.Connection, media_path: str, accounts: Sequence[Any]) -> sqlite3.Row | None:
    """A local, human-readable warning before re-sending the same file to the same accounts.

    Zernio itself also refuses identical content with a 409; this check just makes the risk
    visible before anything is uploaded.
    """
    if not media_path:
        return None
    wanted = {entry["id"] for entry in _accounts_payload(accounts) if entry["id"]}
    if not wanted:
        return None
    for row in conn.execute(
        "SELECT * FROM zernio_post WHERE media_path = ? AND status <> 'failed' ORDER BY created_at DESC LIMIT 20",
        (media_path,),
    ).fetchall():
        try:
            stored = json.loads(row["accounts"] or "[]")
        except json.JSONDecodeError:
            continue
        if wanted & {str(entry.get("id") or "") for entry in stored if isinstance(entry, dict)}:
            return row
    return None


def platforms_label(row: sqlite3.Row) -> str:
    try:
        platforms = json.loads(row["platforms"] or "[]")
    except json.JSONDecodeError:
        return ""
    return ", ".join(str(name) for name in platforms)
