"""Where a catalogued video actually lives, as media keeps arriving in pieces.

The collection is intentionally incomplete and grows folder by folder. A catalogue row keeps
the path it was imported from; ``asset_location`` records *additional* paths that hold the same
bytes, discovered by SHA-256. That is what lets an identical file returning in a new folder
restore a missing video's availability **without** re-creating the row, re-asking the reviewer,
or touching the chapter decisions attached to it.

Nothing here deletes a row, a decision or a file. Availability is always read live from the
filesystem, so a stale row can never claim a file exists. Media that has simply not been
uploaded to R2 yet is *not* missing: it is a local clip with no object key, which coverage and
the manifest already understand.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import db


@dataclass
class Location:
    path: str
    kind: str  # "origin" | "copy"
    present: bool
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "kind": self.kind, "present": self.present, "sha256": self.sha256}


def _present(path: str) -> bool:
    if not path:
        return False
    try:
        return os.path.isfile(path) and os.stat(path).st_size > 0
    except OSError:
        return False


def link_copy(conn, asset_id: str, path: str, sha256: str = "") -> bool:
    """Record that ``asset_id`` can also be read from ``path``. Idempotent, never a move."""
    cleaned = str(path or "").strip()
    if not asset_id or not cleaned:
        return False
    now = db.utc_now()
    existing = conn.execute(
        "SELECT 1 FROM asset_location WHERE asset_id = ? AND path = ?", (asset_id, cleaned)
    ).fetchone()
    with db.transaction(conn):
        if existing:
            conn.execute(
                "UPDATE asset_location SET last_seen_at = ? WHERE asset_id = ? AND path = ?",
                (now, asset_id, cleaned),
            )
            return False
        conn.execute(
            "INSERT INTO asset_location (asset_id, path, kind, sha256, first_seen_at, last_seen_at)"
            " VALUES (?, ?, 'copy', ?, ?, ?)",
            (asset_id, cleaned, str(sha256 or ""), now, now),
        )
        db.audit(conn, "asset.copy.linked", asset_id, {"path": cleaned})
    return True


def locations_for(conn, asset_id: str, origin: str = "") -> list[Location]:
    """The origin path plus every recorded copy, with filesystem presence checked now."""
    rows = conn.execute(
        "SELECT path, kind, sha256 FROM asset_location WHERE asset_id = ? ORDER BY first_seen_at",
        (asset_id,),
    ).fetchall()
    out: list[Location] = []
    if origin:
        out.append(Location(path=origin, kind="origin", present=_present(origin)))
    for row in rows:
        path = str(row["path"])
        if origin and path == origin:
            continue
        out.append(
            Location(path=path, kind=str(row["kind"]), present=_present(path), sha256=str(row["sha256"] or ""))
        )
    return out


def playback_path(conn, asset_id: str, origin: str = "") -> str:
    """A path that exists for this video right now, or ``""``. Origin first, then copies."""
    for location in locations_for(conn, asset_id, origin):
        if location.present:
            return location.path
    return ""


def availability(conn, project_id: str) -> dict[str, dict[str, Any]]:
    """Per-asset availability for one project. Read-only and always live."""
    out: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT id, path, sha256 FROM asset WHERE project_id = ?", (project_id,)
    ).fetchall():
        locations = locations_for(conn, str(row["id"]), str(row["path"]))
        out[str(row["id"])] = {
            "present": any(location.present for location in locations),
            "origin_present": bool(locations and locations[0].present),
            "via_copy": any(location.present for location in locations if location.kind == "copy"),
            "paths": [location.to_dict() for location in locations],
            "sha256": str(row["sha256"] or ""),
        }
    return out


def reconcile(conn, project_id: str) -> dict[str, Any]:
    """Link missing rows to present files with identical bytes.

    Only content evidence is used: same non-empty SHA-256. A filename match is not evidence and
    is never relinked automatically. Returns counts; callers decide whether to surface them.
    """
    rows = conn.execute(
        "SELECT id, path, filename, sha256 FROM asset WHERE project_id = ?", (project_id,)
    ).fetchall()
    present_by_sha: dict[str, str] = {}
    for row in rows:
        sha = str(row["sha256"] or "")
        if sha and _present(str(row["path"])):
            present_by_sha.setdefault(sha, str(row["path"]))
    linked = 0
    still_missing = 0
    restored_rows: list[dict[str, Any]] = []
    for row in rows:
        origin = str(row["path"])
        sha = str(row["sha256"] or "")
        if _present(origin):
            continue
        copy = present_by_sha.get(sha, "")
        if not copy:
            still_missing += 1
            continue
        if link_copy(conn, str(row["id"]), copy, sha):
            linked += 1
        if not any(location.present for location in locations_for(conn, str(row["id"]), origin)):
            still_missing += 1
        else:
            restored_rows.append(
                {
                    "asset_id": str(row["id"]),
                    "filename": str(row["filename"]),
                    "origin": origin,
                    "now_at": copy,
                }
            )
    return {
        "project_id": project_id,
        "rows": len(rows),
        "linked": linked,
        "still_missing": still_missing,
        "restored": restored_rows,
        "note": (
            "A copy is linked only when its SHA-256 is identical. No row, decision or file was "
            "moved or deleted; the origin path stays on the asset for audit."
        ),
    }


def duplicate_names(conn, project_id: str) -> list[dict[str, Any]]:
    """Files that share a name but not their bytes — the dangerous kind of duplicate."""
    rows = conn.execute(
        "SELECT filename, COUNT(DISTINCT sha256) AS contents, COUNT(*) AS files,"
        " GROUP_CONCAT(path, ' | ') AS paths"
        " FROM asset WHERE project_id = ? AND sha256 <> ''"
        " GROUP BY filename HAVING contents > 1",
        (project_id,),
    ).fetchall()
    return [
        {
            "filename": str(row["filename"]),
            "distinct_contents": int(row["contents"]),
            "files": int(row["files"]),
            "paths": str(row["paths"] or "").split(" | "),
        }
        for row in rows
    ]


def missing_note(conn, project_id: str, asset_id: str, origin: str = "") -> str:
    """Plain-language availability for one clip: never calls a pending upload an error."""
    locations = locations_for(conn, asset_id, origin)
    if any(location.present for location in locations):
        copy = next((l for l in locations if l.present and l.kind == "copy"), None)
        return f"Available at {copy.path}" if copy else ""
    if not locations:
        return "No path recorded."
    parents = {str(Path(location.path).parent) for location in locations}
    return (
        "Nothing at the recorded path(s) right now ("
        + ", ".join(sorted(parents)[:2])
        + "). This is an unavailable file, not a deleted decision: the row and its history stay."
    )


__all__ = [
    "Location",
    "availability",
    "duplicate_names",
    "link_copy",
    "locations_for",
    "missing_note",
    "playback_path",
    "reconcile",
]
