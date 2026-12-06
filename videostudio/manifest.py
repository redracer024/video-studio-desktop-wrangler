"""Versioned JSON manifest of approved video → handbook-chapter assignments.

This is the contract between the Linux studio and the (separately deployed) web application. It
is deliberately a *file*: no shared database, no shared filesystem, no publishing API. The studio
writes it, the web app validates and merges it. A future authenticated sync service can serve the
same payload unchanged.

Guarantees
----------
* Only editorially approved clips with a real Cloudflare R2 key are exported as assignments.
* The object key is copied verbatim; the manifest never guesses or rewrites a key.
* Delta exports contain only assignments that are new/changed since the previous manifest, plus
  explicit ``removals``. The importer should treat absent entries as untouched, never as deleted.
* ``checksum`` covers everything except itself and ``checksum_payload``, so a truncated or
  hand-edited file is rejected.
* ``checksum_payload`` is the exact canonical string that was hashed. A website-side adapter must
  not re-serialise the manifest to verify it (Python and JavaScript format floats differently): it
  hashes the string the studio signed, and checks that the string describes this manifest.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import coverage, db, r2

MANIFEST_KIND = "bodysignal.video-manifest"
MANIFEST_VERSION = 1
HANDBOOKS = ("brutal", "recovery")
APPROVED_STATES = ("approved",)


class ManifestError(ValueError):
    """The manifest is malformed or inconsistent."""


@dataclass
class ManifestBuild:
    payload: dict[str, Any]
    assignments: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def _chapter_number(text: object) -> int | None:
    return coverage.chapter_number(text)


def _handbook(value: object) -> str:
    return coverage.normalize_handbook(value)


def _version_from_key(key: str) -> int | None:
    match = re.search(r"-v(\d+)\.mp4$", key or "", re.IGNORECASE)
    return int(match.group(1)) if match else None


def assignment_identity(assignment: dict[str, Any]) -> str:
    return f"{assignment['pattern_id']}:{assignment['handbook_type']}:{assignment['chapter_id']}"


def _row_identity(conn, row) -> str:
    """``pattern:handbook:chapter`` for a catalogue row, or "" when it cannot be placed."""
    pattern = str(row["pattern"] or "").strip()
    handbook = _handbook(row["guide"])
    chapter = _chapter_number(row["chapter"])
    if not pattern or not handbook or chapter is None:
        return ""
    return f"{db.slugify(pattern, 'pattern')}:{handbook}:{chapter}"


def _assignment_for(conn, row) -> tuple[dict[str, Any] | None, str]:
    """Turn one approved asset row into a manifest assignment, or explain why not."""
    if str(row["review_status"] or "") not in APPROVED_STATES:
        return None, "not-approved"
    key = str(row["r2_key"] or "").strip()
    if not key:
        return None, "no-r2-key"
    pattern = str(row["pattern"] or "").strip()
    if not pattern:
        return None, "missing-pattern"
    handbook = _handbook(row["guide"])
    if not handbook:
        return None, "missing-handbook"
    chapter = _chapter_number(row["chapter"])
    if chapter is None:
        return None, "missing-chapter"
    pattern_id = db.slugify(pattern, "pattern")
    version = _version_from_key(key)
    if version is None:
        parsed = r2.parse_handbook_filename(key)
        version = parsed.version if parsed else None
    return (
        {
            "pattern_id": pattern_id,
            "pattern_name": pattern,
            "handbook_type": handbook,
            "chapter_id": chapter,
            "chapter_label": str(row["chapter"] or ""),
            "version": version,
            "asset_id": str(row["id"]),
            "r2_key": key,
            "filename": str(row["filename"] or Path(key).name),
            "duration_s": float(row["duration_s"]) if row["duration_s"] is not None else None,
            "width": row["width"],
            "height": row["height"],
            "approval": {
                "status": "approved",
                "review_status": str(row["review_status"]),
            },
        },
        "",
    )


def build_manifest(
    conn,
    project_id: str,
    *,
    bucket: str = "",
    prefix: str = "",
    public_base: str = "",
    delta: bool = False,
    generated_at: str | None = None,
) -> ManifestBuild:
    """Build the manifest payload for one project.

    ``delta`` compares against the last manifest saved by :func:`remember`, exporting only added
    or changed identities plus explicit removals.
    """
    project = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
    if project is None:
        raise ManifestError("unknown project")
    rows = conn.execute(
        "SELECT id, pattern, guide, chapter, review_status, r2_key, filename, duration_s,"
        " width, height, updated_at FROM asset WHERE project_id = ?"
        " ORDER BY pattern COLLATE NOCASE, guide, chapter, filename",
        (project_id,),
    ).fetchall()

    # Explicit chapter decisions are authoritative: they were made in the review workspace, may
    # point at remote-only objects, and survive a re-sync. Asset-level approval is the fallback for
    # projects that have not used the workspace yet, so existing exports keep working unchanged.
    explicit = coverage.approved_assignments(conn, project_id)
    assignments: list[dict[str, Any]] = list(explicit)
    skipped: list[dict[str, str]] = []
    seen: dict[str, str] = {assignment_identity(item): item["asset_id"] for item in explicit}
    explicit_ids = set(seen)
    for row in rows:
        assignment, reason = _assignment_for(conn, row)
        if assignment is None:
            # A chapter approved by key can still hold a local clip that was never approved on its
            # own; that clip is not a skipped record, its chapter is exported already.
            if reason == "not-approved" and _row_identity(conn, row) in explicit_ids:
                continue
            # A clip that cannot be placed is reported, never exported as a guess.
            if reason != "not-approved" or str(row["r2_key"] or "").strip():
                skipped.append({"asset_id": str(row["id"]), "reason": reason})
            continue
        identity = assignment_identity(assignment)
        if identity in seen:
            # An explicit chapter decision deliberately supersedes asset-level approval; report
            # that as a choice, not as a defect. Genuine duplicate approvals stay visible.
            skipped.append(
                {
                    "asset_id": str(row["id"]),
                    "reason": "chapter-assignment-wins" if identity in explicit_ids
                    else f"duplicate-of-{seen[identity]}",
                }
            )
            continue
        seen[identity] = str(row["id"])
        assignments.append(assignment)
    # An approved chapter that points at a clip which is still local-only is a real decision with
    # no object to publish. It is reported, never exported, and never silently dropped.
    skipped.extend(coverage.keyless_approvals(conn, project_id))
    assignments.sort(
        key=lambda item: (
            str(item.get("pattern_name") or "").lower(),
            str(item.get("handbook_type") or ""),
            int(item.get("chapter_id") or 0),
        )
    )

    previous = previous_manifest(conn, project_id) if delta else None
    changes: dict[str, Any] = {}
    exported = assignments
    removals: list[dict[str, Any]] = []
    if delta:
        old = {
            assignment_identity(item): item
            for item in (previous or {}).get("assignments", [])
            if isinstance(item, dict) and {"pattern_id", "handbook_type", "chapter_id"} <= set(item)
        }
        added, changed, unchanged = [], [], 0
        for assignment in assignments:
            identity = assignment_identity(assignment)
            before = old.get(identity)
            if before is None:
                added.append(identity)
            elif _comparable(before) != _comparable(assignment):
                changed.append(identity)
            else:
                unchanged += 1
        current_ids = {assignment_identity(item) for item in assignments}
        removals = [
            {
                "pattern_id": item.get("pattern_id"),
                "handbook_type": item.get("handbook_type"),
                "chapter_id": item.get("chapter_id"),
                "asset_id": item.get("asset_id"),
                "r2_key": item.get("r2_key"),
            }
            for identity, item in old.items()
            if identity not in current_ids
        ]
        keep = set(added) | set(changed)
        exported = [item for item in assignments if assignment_identity(item) in keep]
        changes = {
            "added": added,
            "changed": changed,
            "removed": [assignment_identity(item) for item in removals if "handbook_type" in item],
            "unchanged": unchanged,
        }

    stamp = generated_at or db.utc_now()
    payload: dict[str, Any] = {
        "kind": MANIFEST_KIND,
        "version": MANIFEST_VERSION,
        "generated_at": stamp,
        "mode": "delta" if delta else "full",
        "generator": {"app": "Video Studio", "producer": "videostudio.manifest"},
        "project": {
            "id": str(project["id"]),
            "slug": str(project["slug"]),
            "name": str(project["name"]),
        },
        "storage": {
            "provider": "cloudflare-r2",
            "bucket": bucket or r2.DEFAULT_BUCKET,
            "prefix": prefix or r2.DEFAULT_PREFIX,
            "public_base": public_base or r2.DEFAULT_PUBLIC_BASE,
        },
        "chapters": {"handbooks": list(HANDBOOKS)},
        "assignments": exported,
        "removals": removals,
        "summary": {
            "assignments": len(exported),
            "explicit": len(explicit),
            "total_approved": len(assignments),
            "skipped": len(skipped),
            "removed": len(removals),
            "changes": {key: len(value) if isinstance(value, list) else value for key, value in changes.items()},
        },
        "skipped": skipped,
        "previous": (
            {
                "generated_at": (previous or {}).get("generated_at", ""),
                "checksum": (previous or {}).get("checksum", ""),
            }
            if delta
            else None
        ),
    }
    if changes:
        payload["changes"] = changes
    payload["checksum_payload"] = checksum_payload(payload)
    payload["checksum"] = "sha256:" + _digest(payload["checksum_payload"])
    return ManifestBuild(payload=payload, assignments=exported, skipped=skipped)


def _comparable(assignment: dict[str, Any]) -> tuple:
    return (
        assignment.get("r2_key"),
        assignment.get("asset_id"),
        assignment.get("version"),
        (assignment.get("approval") or {}).get("status"),
        bool((assignment.get("approval") or {}).get("playback_verified")),
    )


SIGNED_EXCLUSIONS = ("checksum", "checksum_payload")


def checksum_payload(payload: dict[str, Any]) -> str:
    """The canonical JSON the checksum covers (everything except the checksum fields)."""
    body = {key: value for key, value in payload.items() if key not in SIGNED_EXCLUSIONS}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def checksum(payload: dict[str, Any]) -> str:
    return "sha256:" + _digest(checksum_payload(payload))


def validate_manifest(payload: Any) -> list[str]:
    """Return every problem in a manifest; empty means it is safe to import."""
    problems: list[str] = []
    if not isinstance(payload, dict):
        return ["the manifest is not a JSON object"]
    if payload.get("kind") != MANIFEST_KIND:
        problems.append(f"kind must be {MANIFEST_KIND!r}")
    if payload.get("version") != MANIFEST_VERSION:
        problems.append(f"unsupported version {payload.get('version')!r} (expected {MANIFEST_VERSION})")
    if not isinstance(payload.get("project"), dict) or not payload["project"].get("id"):
        problems.append("project.id is required")
    assignments = payload.get("assignments")
    if not isinstance(assignments, list):
        problems.append("assignments must be a list")
        assignments = []
    removals = payload.get("removals", [])
    if not isinstance(removals, list):
        problems.append("removals must be a list")
        removals = []
    seen: set[str] = set()
    for index, item in enumerate(assignments):
        where = f"assignments[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} is not an object")
            continue
        # ``asset_id`` is optional: a chapter may be approved from a remote-only R2 object that
        # has never been imported locally. The exact ``r2_key`` is what the web app needs.
        for key in ("pattern_id", "handbook_type", "chapter_id", "r2_key"):
            if item.get(key) in (None, ""):
                problems.append(f"{where}.{key} is required")
        handbook = item.get("handbook_type")
        if handbook not in HANDBOOKS:
            problems.append(f"{where}.handbook_type must be one of {', '.join(HANDBOOKS)}")
        chapter = item.get("chapter_id")
        if not isinstance(chapter, int) or chapter < 1:
            problems.append(f"{where}.chapter_id must be a positive integer")
        key = str(item.get("r2_key") or "")
        if key and not key.lower().endswith((".mp4", ".mov", ".webm")):
            problems.append(f"{where}.r2_key is not a video object key")
        approval = item.get("approval")
        if not isinstance(approval, dict) or approval.get("status") != "approved":
            problems.append(f"{where}.approval.status must be 'approved'")
        if item.get("pattern_id") and handbook and isinstance(chapter, int):
            identity = f"{item['pattern_id']}:{handbook}:{chapter}"
            if identity in seen:
                problems.append(f"{where} duplicates {identity}")
            seen.add(identity)
    for index, item in enumerate(removals):
        where = f"removals[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} is not an object")
            continue
        for key in ("pattern_id", "handbook_type", "chapter_id"):
            if item.get(key) in (None, ""):
                problems.append(f"{where}.{key} is required")
    if "checksum" in payload:
        expected = payload.get("checksum")
        actual = checksum(payload)
        if expected != actual:
            problems.append("checksum does not match the payload")
    signed = payload.get("checksum_payload")
    if signed is not None:
        if not isinstance(signed, str):
            problems.append("checksum_payload must be the canonical string that was hashed")
        else:
            if payload.get("checksum") != "sha256:" + _digest(signed):
                problems.append("checksum_payload does not hash to the declared checksum")
            try:
                decoded = json.loads(signed)
            except json.JSONDecodeError:
                decoded = None
            if not isinstance(decoded, dict):
                problems.append("checksum_payload is not a JSON object")
            else:
                body = {key: value for key, value in payload.items() if key not in SIGNED_EXCLUSIONS}
                if decoded != body:
                    problems.append("checksum_payload does not describe this manifest")
    return problems


def import_plan(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Describe what a web-side merge would do, without touching anything.

    ``existing`` is the current ``{identity: entry}`` mapping. The rule the importer must follow:
    only identities present in the manifest are written; everything else is left untouched.
    """
    problems = validate_manifest(payload)
    if problems:
        raise ManifestError("; ".join(problems))
    existing = existing or {}
    updates, additions, unchanged = [], [], 0
    for item in payload.get("assignments", []):
        identity = assignment_identity(item)
        if identity in existing:
            if _comparable(existing[identity]) == _comparable(item):
                unchanged += 1
            else:
                updates.append(item)
        else:
            additions.append(item)
    removals = [
        item
        for item in payload.get("removals", [])
        if assignment_identity(item) in existing
    ]
    return {
        "additions": additions,
        "updates": updates,
        "unchanged": unchanged,
        "removals": removals,
        "untouched": len(set(existing) - {assignment_identity(i) for i in payload.get("assignments", [])}),
    }


def write_manifest(path: Path | str, payload: dict[str, Any]) -> Path:
    problems = validate_manifest(payload)
    if problems:
        raise ManifestError("; ".join(problems))
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target


def load_manifest(path: Path | str) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(str(exc)) from exc
    problems = validate_manifest(payload)
    if problems:
        raise ManifestError("; ".join(problems))
    return payload


# ---------------------------------------------------------------------- remembered state
def _remember_key(project_id: str) -> str:
    return f"manifest.last.{project_id}"


def previous_manifest(conn, project_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (_remember_key(project_id),)).fetchone()
    if not row or not row["value"]:
        return None
    try:
        payload = json.loads(row["value"])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def remember(conn, project_id: str, payload: dict[str, Any]) -> None:
    """Store the manifest as the baseline for the next delta export."""
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO app_setting (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (_remember_key(project_id), json.dumps(payload, ensure_ascii=False)),
        )


def forget(conn, project_id: str) -> None:
    with db.transaction(conn):
        conn.execute("DELETE FROM app_setting WHERE key = ?", (_remember_key(project_id),))
