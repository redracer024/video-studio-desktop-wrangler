"""Chapter coverage: which videos exist for which handbook chapter, and what was approved.

The library answers "what clips do I have"; this module answers "which chapter does each clip
belong to, which candidate did I pick, and which chapters are still empty". It is deliberately
independent of any single brand: patterns, handbooks and chapters all come from the project's own
catalogue and R2 inventory, and every decision is scoped to one project.

Two kinds of state, never conflated
-----------------------------------
* ``asset.review_status`` — is this *clip* fit to use at all.
* ``chapter_assignment`` — is this *exact object key* the chosen video for this chapter, and has a
  human approved it after checking playback. Automatic filename matching fills candidates only.

Remote-only objects are first-class: an approved chapter assignment can point at a key that has
no local file, which is what makes it possible to publish existing R2 footage.

Removing a candidate or assignment never deletes media: rows are references and decisions.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import db, r2

HANDBOOKS = ("brutal", "recovery")
HANDBOOK_LABELS = {
    "brutal": "Satirical / Brutal",
    "recovery": "Recovery",
}

STATUS_LABELS = {
    "missing": "No candidate",
    "candidate": "Candidate found",
    "multiple": "Multiple candidates",
    "selected": "Selected — not approved",
    "approved": "Approved",
}
STATUS_ORDER = ("missing", "candidate", "multiple", "selected", "approved")

ASSIGNMENT_STATES = ("selected", "approved")


class CoverageError(ValueError):
    """A review action would create an inconsistent assignment."""


# ---------------------------------------------------------------------- normalisation
def normalize_handbook(value: object) -> str:
    """Map free text (``Brutal``, ``Satirical / Brutal``, ``Recovery``) to a handbook id."""
    cleaned = str(value or "").strip().lower()
    if "brut" in cleaned or "satir" in cleaned:
        return "brutal"
    if "recov" in cleaned:
        return "recovery"
    return ""


def chapter_number(value: object) -> int | None:
    """The chapter *number* inside a stored chapter string (``Ch.4: The Fuse`` → 4).

    Chapter titles are free text and may contain their own digits, so an explicit ``Ch.`` anchor
    wins; otherwise the first number is used. This is intentionally the same rule the manifest
    exporter uses.
    """
    text = str(value or "").strip()
    if not text:
        return None
    anchored = re.search(r"\bch(?:apter)?\.?\s*(\d{1,3})\b", text, re.IGNORECASE)
    match = anchored or re.search(r"(\d{1,3})", text)
    if not match:
        return None
    try:
        number = int(match.group(1))
    except ValueError:
        return None
    return number if number >= 1 else None


def pattern_slug(value: object) -> str:
    return db.slugify(str(value or "").strip(), "pattern")


def _slug_key(value: object) -> str:
    """Comparison key: slugs are already normalised, but remote folders may contain spaces."""
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _version_from_key(key: str) -> int | None:
    match = re.search(r"-v(\d+)\.[a-z0-9]+$", str(key or ""), re.IGNORECASE)
    if match:
        return int(match.group(1))
    ref = r2.parse_handbook_filename(key)
    return ref.version if ref else None


# ---------------------------------------------------------------------- rows
@dataclass
class Candidate:
    """One possible video for a chapter, local, remote, or both."""

    key: str = ""
    asset_id: str = ""
    filename: str = ""
    sha256: str = ""
    source: str = "local"  # "remote" | "local"
    local_path: str = ""
    size_bytes: int = 0
    etag: str = ""
    modified: str = ""
    version: int | None = None
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    confidence: float | None = None
    method: str = ""
    reason: str = ""
    matched: bool = False
    rejected: bool = False
    reject_reason: str = ""

    @property
    def label(self) -> str:
        return self.filename or Path(self.key).name or self.asset_id

    @property
    def playable(self) -> bool:
        return bool(self.key)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "asset_id": self.asset_id,
            "filename": self.label,
            "sha256": self.sha256,
            "source": self.source,
            "local_path": self.local_path,
            "size_bytes": self.size_bytes,
            "etag": self.etag,
            "modified": self.modified,
            "version": self.version,
            "duration_s": self.duration_s,
            "width": self.width,
            "height": self.height,
            "confidence": self.confidence,
            "method": self.method,
            "reason": self.reason,
            "matched": self.matched,
            "rejected": self.rejected,
            "reject_reason": self.reject_reason,
        }


@dataclass
class ChapterRow:
    """One pattern × handbook × chapter cell of the review matrix."""

    pattern_slug: str
    pattern_name: str
    handbook: str
    chapter: int
    candidates: list[Candidate] = field(default_factory=list)
    assignment: dict[str, Any] | None = None

    @property
    def selected_key(self) -> str:
        return str((self.assignment or {}).get("r2_key") or "")

    @property
    def version(self) -> int | None:
        value = (self.assignment or {}).get("version")
        return int(value) if value is not None else (self.selected and _version_from_key(self.selected_key))

    @property
    def status(self) -> str:
        if self.assignment and self.assignment.get("status") == "approved":
            return "approved"
        if self.assignment:
            return "selected"
        live = [c for c in self.candidates if not c.rejected]
        if len(live) > 1:
            return "multiple"
        if len(live) == 1:
            return "candidate"
        return "missing"

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def needs_attention(self) -> bool:
        return self.status != "approved"

    @property
    def playback_verified(self) -> bool:
        return bool((self.assignment or {}).get("playback_verified"))

    @property
    def selected_remote_known(self) -> bool:
        return any(c.key == self.selected_key for c in self.candidates if c.key)

    @property
    def selected(self) -> Candidate | None:
        """The chosen candidate, including a local-only clip that has no key yet."""
        chosen_asset = str((self.assignment or {}).get("asset_id") or "")
        for candidate in self.candidates:
            if self.selected_key and candidate.key == self.selected_key:
                return candidate
            if not self.selected_key and chosen_asset and candidate.asset_id == chosen_asset:
                return candidate
        return None


# ---------------------------------------------------------------------- gathering
def _project(conn: sqlite3.Connection, project_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise CoverageError("unknown project")
    return row


def _declared_total(conn: sqlite3.Connection, project_id: str, handbook: str) -> int:
    """An explicit chapter count for this project, if the user set one.

    Observed chapters are a lower bound only — a handbook may have chapters that have no clip at
    all yet. ``project_setting`` lets the operator state the real total without inventing rows.
    """
    row = conn.execute(
        "SELECT value FROM project_setting WHERE project_id = ? AND key = ?",
        (project_id, f"coverage.chapters.{handbook}"),
    ).fetchone()
    try:
        return max(0, int(str(row["value"]))) if row else 0
    except (TypeError, ValueError):
        return 0


def set_chapter_total(conn: sqlite3.Connection, project_id: str, handbook: str, total: int) -> None:
    """Record the real chapter count for a handbook (0 removes the override)."""
    cleaned = normalize_handbook(handbook)
    if not cleaned:
        raise CoverageError("handbook must be 'brutal' or 'recovery'")
    if total < 0:
        raise CoverageError("chapter total cannot be negative")
    with db.transaction(conn):
        if total == 0:
            conn.execute(
                "DELETE FROM project_setting WHERE project_id = ? AND key = ?",
                (project_id, f"coverage.chapters.{cleaned}"),
            )
        else:
            conn.execute(
                "INSERT INTO project_setting (project_id, key, value) VALUES (?, ?, ?)"
                " ON CONFLICT (project_id, key) DO UPDATE SET value = excluded.value",
                (project_id, f"coverage.chapters.{cleaned}", str(int(total))),
            )
        db.audit(conn, "coverage.total", project_id, {"handbook": cleaned, "total": int(total)})


def chapter_totals(conn: sqlite3.Connection, project_id: str) -> dict[str, int]:
    """Per-handbook chapter count: declared total, or the highest chapter actually observed."""
    totals = {handbook: _declared_total(conn, project_id, handbook) for handbook in HANDBOOKS}
    for row in conn.execute(
        "SELECT guide, chapter FROM asset WHERE project_id = ? AND guide <> ''", (project_id,)
    ).fetchall():
        handbook = normalize_handbook(row["guide"])
        number = chapter_number(row["chapter"])
        if handbook and number:
            totals[handbook] = max(totals[handbook], number)
    for row in conn.execute(
        "SELECT filename FROM asset WHERE project_id = ? AND (guide = '' OR chapter = '')",
        (project_id,),
    ).fetchall():
        ref = r2.parse_handbook_filename(str(row["filename"] or ""))
        if ref is not None:
            totals[ref.handbook] = max(totals[ref.handbook], ref.chapter)
    for row in conn.execute(
        "SELECT handbook, chapter FROM r2_object WHERE project_id = ? AND chapter IS NOT NULL",
        (project_id,),
    ).fetchall():
        handbook = normalize_handbook(row["handbook"])
        if handbook and row["chapter"]:
            totals[handbook] = max(totals[handbook], int(row["chapter"]))
    for row in conn.execute(
        "SELECT handbook, chapter FROM chapter_assignment WHERE project_id = ?", (project_id,)
    ).fetchall():
        handbook = normalize_handbook(row["handbook"])
        if handbook and row["chapter"]:
            totals[handbook] = max(totals[handbook], int(row["chapter"]))
    return totals


def patterns(conn: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    """Patterns seen in the local catalogue, the remote inventory or previous decisions."""
    found: dict[str, dict[str, Any]] = {}

    def remember(name: object, weight: int = 1) -> None:
        display = str(name or "").strip()
        if not display:
            return
        key = _slug_key(display)
        if not key:
            return
        entry = found.setdefault(key, {"slug": pattern_slug(display), "name": display, "weight": 0})
        entry["weight"] += weight
        # Prefer a human capitalisation over an all-lowercase folder slug.
        if entry["name"] == entry["name"].lower() and display != display.lower():
            entry["name"] = display

    for row in conn.execute(
        "SELECT pattern, COUNT(*) AS n FROM asset WHERE project_id = ? AND pattern <> ''"
        " GROUP BY pattern",
        (project_id,),
    ).fetchall():
        remember(row["pattern"], int(row["n"]))
    # Clips imported without classification still name their pattern in the filename.
    for row in conn.execute(
        "SELECT filename FROM asset WHERE project_id = ? AND pattern = ''", (project_id,)
    ).fetchall():
        ref = r2.parse_handbook_filename(str(row["filename"] or ""))
        if ref is not None:
            remember(ref.pattern_slug)
    for row in conn.execute(
        "SELECT pattern_slug, COUNT(*) AS n FROM r2_object WHERE project_id = ? AND pattern_slug <> ''"
        " GROUP BY pattern_slug",
        (project_id,),
    ).fetchall():
        remember(row["pattern_slug"], int(row["n"]))
    for row in conn.execute(
        "SELECT pattern_slug, pattern_name, COUNT(*) AS n FROM chapter_assignment"
        " WHERE project_id = ? GROUP BY pattern_slug, pattern_name",
        (project_id,),
    ).fetchall():
        remember(row["pattern_name"] or row["pattern_slug"], int(row["n"]))
    # A pattern confirmed in identity review must appear in the matrix even when every clip
    # carrying it has empty classification columns (the filename code was not canonical).
    for row in conn.execute(
        "SELECT pattern_id, COUNT(*) AS n FROM identity_decision WHERE project_id = ?"
        " AND subject_kind = 'asset' AND action IN ('confirm', 'select') AND pattern_id <> ''"
        " GROUP BY pattern_id",
        (project_id,),
    ).fetchall():
        remember(row["pattern_id"], int(row["n"]))
    return sorted(
        ({"slug": entry["slug"], "name": entry["name"]} for entry in found.values()),
        key=lambda item: item["name"].lower(),
    )


def _remote_rows(conn: sqlite3.Connection, project_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT o.*, a.filename AS asset_filename, a.path AS asset_path,"
            " a.duration_s AS asset_duration_s, a.width AS asset_width, a.height AS asset_height,"
            " a.review_status AS asset_review_status"
            " FROM r2_object o LEFT JOIN asset a ON a.id = o.matched_asset_id"
            " WHERE o.project_id = ?",
            (project_id,),
        ).fetchall()
    )


def _asset_rows(conn: sqlite3.Connection, project_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT id, path, filename, pattern, guide, chapter, r2_key, size_bytes, duration_s,"
            " width, height, sha256, review_status, probe_status, r2_status"
            " FROM asset WHERE project_id = ?",
            (project_id,),
        ).fetchall()
    )


def asset_identity(
    row: sqlite3.Row, override: dict[str, Any] | None = None
) -> tuple[str, str, int, bool] | None:
    """Where a catalogued clip belongs: stored columns, a human decision, then its filename.

    Returns ``(pattern_slug, handbook, chapter, from_filename)`` or ``None``. A recorded
    identity decision outranks the evidence, because it is the only thing here that a person
    asserted. ``None`` for a clip marked as not handbook footage, so it can never enter the
    matrix. A resolved identity is still only a *candidate*: selection and approval remain
    separate actions.
    """
    if override is not None:
        if str(override.get("status")) == "unrelated":
            return None
        if str(override.get("status")) == "identity":
            slug = _slug_key(override.get("pattern"))
            handbook = normalize_handbook(override.get("handbook"))
            number = override.get("chapter")
            if slug and handbook and number:
                return slug, handbook, int(number), False
    slug = _slug_key(row["pattern"])
    handbook = normalize_handbook(row["guide"])
    number = chapter_number(row["chapter"])
    if slug and handbook and number:
        return slug, handbook, number, False
    ref = r2.parse_handbook_filename(str(row["filename"] or ""))
    if ref is None:
        return None
    slug = slug or _slug_key(ref.pattern_slug)
    handbook = handbook or ref.handbook
    number = number or ref.chapter
    if not (slug and handbook and number):
        return None
    return slug, handbook, number, True


def _dispositions(conn: sqlite3.Connection, project_id: str) -> dict[str, sqlite3.Row]:
    return {
        str(row["r2_key"]): row
        for row in conn.execute(
            "SELECT * FROM chapter_candidate_state WHERE project_id = ?", (project_id,)
        ).fetchall()
    }


def _assignments(conn: sqlite3.Connection, project_id: str) -> dict[tuple[str, str, int], dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM chapter_assignment WHERE project_id = ?", (project_id,)
    ).fetchall()
    return {
        (str(row["pattern_slug"]), str(row["handbook"]), int(row["chapter"])): dict(row)
        for row in rows
    }


def _reason_for_remote(row: sqlite3.Row) -> tuple[str, float | None, str, bool]:
    """Explain a proposed match in plain language. Never implies approval."""
    method = str(row["match_method"] or "")
    matched = bool(row["matched_asset_id"])
    confidence = row["match_confidence"]
    if method == "exact-r2-key":
        return (
            "This object key is already recorded on a local clip.",
            float(confidence) if confidence is not None else 1.0,
            method,
            True,
        )
    if method == "handbook-metadata":
        return (
            "Filename and the clip's pattern / handbook / chapter agree.",
            float(confidence) if confidence is not None else 0.8,
            method,
            True,
        )
    if matched:
        return ("Linked to a local clip.", float(confidence) if confidence is not None else None, method, True)
    return (
        "Remote only: the filename encodes this pattern and chapter, but no local clip matches.",
        None,
        method,
        False,
    )


def _gather(conn: sqlite3.Connection, project_id: str) -> tuple[
    list[dict[str, Any]], dict[str, int], list[sqlite3.Row], list[sqlite3.Row], dict[str, sqlite3.Row],
    dict[tuple[str, str, int], dict[str, Any]],
]:
    return (
        patterns(conn, project_id),
        {handbook: _declared_total(conn, project_id, handbook) for handbook in HANDBOOKS},
        _remote_rows(conn, project_id),
        _asset_rows(conn, project_id),
        _dispositions(conn, project_id),
        _assignments(conn, project_id),
    )


def _candidate_from_remote(row: sqlite3.Row, rejected: sqlite3.Row | None) -> Candidate:
    reason, confidence, method, matched = _reason_for_remote(row)
    version = row["version"]
    if version is None:
        version = _version_from_key(row["key"])
    candidate = Candidate(
        key=str(row["key"]),
        asset_id=str(row["matched_asset_id"] or ""),
        filename=str(row["asset_filename"] or Path(str(row["key"])).name),
        source="remote",
        local_path=str(row["asset_path"] or ""),
        size_bytes=int(row["size_bytes"] or 0),
        etag=str(row["etag"] or ""),
        modified=str(row["last_modified"] or ""),
        version=int(version) if version is not None else None,
        duration_s=row["asset_duration_s"],
        width=row["asset_width"],
        height=row["asset_height"],
        confidence=confidence,
        method=method,
        reason=reason,
        matched=matched,
    )
    if rejected is not None and str(rejected["disposition"]) == "rejected":
        candidate.rejected = True
        candidate.reject_reason = str(rejected["reason"] or "")
    return candidate


def _candidate_from_asset(
    row: sqlite3.Row,
    *,
    from_filename: bool = False,
    rejected: sqlite3.Row | None = None,
    reviewed: bool = False,
) -> Candidate:
    key = str(row["r2_key"] or "")
    filename = str(row["filename"] or Path(str(row["path"])).name)
    if reviewed:
        version = _version_from_key(key) if key else None
        confidence = 1.0
        method = "identity-review"
        reason = (
            "A person confirmed this clip's identity in the identity review. That is not an "
            "approval: select it for the chapter and approve it after watching."
        )
    elif from_filename:
        ref = r2.parse_handbook_filename(filename)
        version = ref.version if ref else None
        confidence = 0.6
        method = "filename"
        reason = (
            "The filename encodes this pattern, handbook and chapter, but the clip has no "
            "classification metadata yet. Confirm by watching it before approving."
        )
    elif key:
        version = _version_from_key(key)
        confidence = 1.0
        method = "local-catalogue"
        reason = "Local clip already linked to this R2 key."
    else:
        version = None
        confidence = None
        method = "local-catalogue"
        reason = "Local clip in this project's catalogue (not uploaded yet)."
    candidate = Candidate(
        key=key,
        asset_id=str(row["id"]),
        filename=filename,
        sha256=str(row["sha256"] or ""),
        source="remote" if key else "local",
        local_path=str(row["path"] or ""),
        size_bytes=int(row["size_bytes"] or 0),
        version=version,
        duration_s=row["duration_s"],
        width=row["width"],
        height=row["height"],
        confidence=confidence,
        method=method,
        reason=reason,
        matched=True,
    )
    if rejected is not None and str(rejected["disposition"]) == "rejected":
        candidate.rejected = True
        candidate.reject_reason = str(rejected["reason"] or "")
    return candidate


def chapter_rows(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    pattern: str = "",
    handbook: str = "",
    needs_attention: bool = False,
    include_rejected: bool = True,
) -> list[ChapterRow]:
    """The review matrix: one row per pattern × handbook × chapter."""
    _project(conn, project_id)
    pattern_list, totals, remotes, assets, dispositions, assignments = _gather(conn, project_id)
    if not pattern_list:
        return []

    wanted_pattern = _slug_key(pattern)
    wanted_handbook = normalize_handbook(handbook)

    remotes_by: dict[tuple[str, str, int], list[sqlite3.Row]] = {}
    for row in remotes:
        key = _slug_key(row["pattern_slug"])
        number = row["chapter"]
        hb = normalize_handbook(row["handbook"])
        if key and hb and number:
            remotes_by.setdefault((key, hb, int(number)), []).append(row)

    # A human decision is the only override; it is read once for the whole matrix.
    from . import identity as identity_mod

    overrides = identity_mod.asset_overrides(conn, project_id)
    assets_by: dict[tuple[str, str, int], list[tuple[sqlite3.Row, bool, bool]]] = {}
    for row in assets:
        override = overrides.get(str(row["id"]))
        identity = asset_identity(row, override)
        if identity is None:
            continue
        key, hb, number, from_filename = identity
        reviewed = bool(override and str(override.get("status")) == "identity")
        assets_by.setdefault((key, hb, number), []).append((row, from_filename, reviewed))

    # Default rows: the highest chapter this pattern actually has. A global maximum would invent
    # hundreds of empty chapters for patterns with fewer chapters, and every one of them would be
    # reported as "missing a video". A declared total still wins, because that is a real claim.
    observed: dict[tuple[str, str], int] = {}
    for group_key, group_handbook, number in (
        *remotes_by.keys(), *assets_by.keys(), *assignments.keys()
    ):
        pair = (group_key, group_handbook)
        observed[pair] = max(observed.get(pair, 0), int(number))

    rows: list[ChapterRow] = []
    for entry in pattern_list:
        key = _slug_key(entry["slug"])
        if wanted_pattern and key != wanted_pattern:
            continue
        for hb in HANDBOOKS:
            if wanted_handbook and hb != wanted_handbook:
                continue
            total = int(totals.get(hb, 0)) or observed.get((key, hb), 0)
            for chapter in range(1, total + 1):
                candidates: list[Candidate] = []
                seen: set[str] = set()
                for remote in remotes_by.get((key, hb, chapter), []):
                    # A clip rejected while it was still local must stay rejected once the sync
                    # links its object key: the decision was about the clip, not the key.
                    matched_asset = str(remote["matched_asset_id"] or "")
                    disposition = dispositions.get(str(remote["key"])) or dispositions.get(
                        _asset_marker(matched_asset)
                    )
                    candidate = _candidate_from_remote(remote, disposition)
                    if candidate.key in seen:
                        continue
                    seen.add(candidate.key)
                    candidates.append(candidate)
                linked_sha = {c.sha256 for c in candidates if c.key and c.sha256}
                unlinked_sha: set[str] = set()
                for asset, from_filename, reviewed in assets_by.get((key, hb, chapter), []):
                    candidate = _candidate_from_asset(
                        asset,
                        from_filename=from_filename,
                        rejected=dispositions.get(_asset_marker(str(asset["id"]))),
                        reviewed=reviewed,
                    )
                    if candidate.sha256 and not candidate.key and (
                        candidate.sha256 in linked_sha or candidate.sha256 in unlinked_sha
                    ):
                        # The same file was imported twice from two folders. Once one copy is
                        # linked to an object key, the other is not a competing version.
                        continue
                    if candidate.sha256 and not candidate.key:
                        unlinked_sha.add(candidate.sha256)
                    if candidate.key:
                        if candidate.key in seen:
                            # The remote row already carries size/etag; keep the local path so the
                            # candidate stays playable offline.
                            for existing in candidates:
                                if existing.key == candidate.key and not existing.local_path:
                                    existing.local_path = candidate.local_path
                                    existing.asset_id = existing.asset_id or candidate.asset_id
                            continue
                        seen.add(candidate.key)
                        candidates.append(candidate)
                    else:
                        # Local-only entries are keyed by asset so several drafts stay distinct.
                        marker = f"asset:{candidate.asset_id}"
                        if marker in seen:
                            continue
                        seen.add(marker)
                        candidates.append(candidate)

                # A clip whose origin path is temporarily gone may still be available through
                # an identical copy discovered by content. Point playback at that copy; the
                # selection and approval logic stays exactly the same.
                for candidate in candidates:
                    if (
                        candidate.local_path
                        and not Path(candidate.local_path).is_file()
                        and candidate.asset_id
                    ):
                        from . import locations as locations_mod

                        copy_path = locations_mod.playback_path(
                            conn, candidate.asset_id, candidate.local_path
                        )
                        if copy_path:
                            candidate.local_path = copy_path
                candidates.sort(
                    key=lambda c: (
                        c.rejected,
                        not c.key,
                        -(c.version or 0),
                        c.label.lower(),
                    )
                )
                assignment = assignments.get((entry["slug"], hb, chapter))
                row = ChapterRow(
                    pattern_slug=entry["slug"],
                    pattern_name=entry["name"],
                    handbook=hb,
                    chapter=chapter,
                    candidates=candidates if include_rejected else [c for c in candidates if not c.rejected],
                    assignment=assignment,
                )
                if needs_attention and not row.needs_attention:
                    continue
                rows.append(row)
    return rows


def candidates_for(
    conn: sqlite3.Connection, project_id: str, *, pattern: str, handbook: str, chapter: int
) -> list[Candidate]:
    for row in chapter_rows(conn, project_id, pattern=pattern, handbook=handbook):
        if row.chapter == int(chapter):
            return row.candidates
    return []


# ---------------------------------------------------------------------- dashboard
def coverage_summary(conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """Honest totals for the dashboard. Nothing is inferred as approved."""
    _project(conn, project_id)
    rows = chapter_rows(conn, project_id)
    totals = {handbook: _declared_total(conn, project_id, handbook) for handbook in HANDBOOKS}

    local_clips = int(
        conn.execute("SELECT COUNT(*) AS c FROM asset WHERE project_id = ?", (project_id,)).fetchone()["c"]
    )
    remote_objects = int(
        conn.execute("SELECT COUNT(*) AS c FROM r2_object WHERE project_id = ?", (project_id,)).fetchone()["c"]
    )
    matched_remote = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM r2_object WHERE project_id = ?"
            " AND matched_asset_id IS NOT NULL AND matched_asset_id <> ''",
            (project_id,),
        ).fetchone()["c"]
    )
    reviewed = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM asset WHERE project_id = ? AND review_status NOT IN ('imported', 'new')",
            (project_id,),
        ).fetchone()["c"]
    )
    failed = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM asset WHERE project_id = ?"
            " AND (r2_status = 'failed' OR probe_status IN ('error', 'failed'))",
            (project_id,),
        ).fetchone()["c"]
    )
    competing = sum(1 for row in rows if sum(1 for c in row.candidates if not c.rejected) > 1)
    approved = sum(1 for row in rows if row.status == "approved")
    # Exportable means: a human approved an exact object key. Whether the local cache has seen
    # that key yet is irrelevant to the contract, and checking it here would hide fresh uploads.
    ready = sum(1 for row in rows if row.status == "approved" and row.selected_key)
    keyless = sum(1 for row in rows if row.status == "approved" and not row.selected_key)
    without_video = sum(
        1 for row in rows if row.status != "approved" and not any(not c.rejected for c in row.candidates)
    )
    per_handbook: dict[str, dict[str, int]] = {}
    for handbook in HANDBOOKS:
        selected = [row for row in rows if row.handbook == handbook]
        per_handbook[handbook] = {
            "total": len(selected),
            "declared": int(totals.get(handbook, 0)),
            "rows": len(selected),
            "with_candidate": sum(
                1 for row in selected if any(not c.rejected for c in row.candidates)
            ),
            "approved": sum(1 for row in selected if row.status == "approved"),
            "without_video": sum(
                1
                for row in selected
                if row.status != "approved" and not any(not c.rejected for c in row.candidates)
            ),
        }
    return {
        "patterns": len({row.pattern_slug for row in rows}),
        "local_clips": local_clips,
        "remote_objects": remote_objects,
        "matched_remote": matched_remote,
        "unmatched_remote": remote_objects - matched_remote,
        "competing_chapters": competing,
        "reviewed_clips": reviewed,
        "approved_assignments": approved,
        "chapters_without_video": without_video,
        "failed_media": failed,
        "ready_for_manifest": ready,
        "approved_without_key": keyless,
        "chapters": per_handbook,
    }


# ---------------------------------------------------------------------- decisions
def _require(conn: sqlite3.Connection, project_id: str, pattern: str, handbook: str, chapter: int):
    _project(conn, project_id)
    cleaned_handbook = normalize_handbook(handbook)
    if not cleaned_handbook:
        raise CoverageError("handbook must be 'brutal' or 'recovery'")
    if not str(pattern or "").strip():
        raise CoverageError("a pattern is required")
    if int(chapter) < 1:
        raise CoverageError("chapter must be a positive number")
    return pattern_slug(pattern), cleaned_handbook, int(chapter)


def _display_name(conn: sqlite3.Connection, project_id: str, slug: str, fallback: str = "") -> str:
    for entry in patterns(conn, project_id):
        if entry["slug"] == slug:
            return entry["name"]
    return fallback or slug


def _event(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    pattern: str,
    handbook: str,
    chapter: int,
    key: str,
    action: str,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO chapter_event (id, project_id, pattern_slug, handbook, chapter, r2_key,"
        " action, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            db.new_id(), project_id, pattern, handbook, int(chapter), key, action,
            json.dumps(detail or {}, ensure_ascii=False), db.utc_now(),
        ),
    )


BLOCKED_ACTIONS = ("unrelated", "leave", "reject")


def _identity_blocked(conn: sqlite3.Connection, project_id: str, asset_id: str, key: str) -> str:
    """Why an unresolved or excluded clip may not enter a chapter, or ``""``.

    Such a clip keeps its row, its file and its decision history, but it can never be silently
    assigned to a chapter: that would turn "not resolved" into an approval. A newer decision
    (confirm/select) supersedes the block immediately.
    """
    rows = conn.execute(
        "SELECT id FROM asset WHERE project_id = ? AND (id = ? OR (r2_key = ? AND r2_key <> ''))",
        (project_id, asset_id or "", key or ""),
    ).fetchall()
    for row in rows:
        decision = conn.execute(
            "SELECT action FROM identity_decision WHERE project_id = ? AND subject_kind = 'asset'"
            " AND subject_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_id, str(row["id"])),
        ).fetchone()
        if decision is not None and str(decision["action"]) in BLOCKED_ACTIONS:
            return str(decision["action"])
    return ""


def _validate_key(conn: sqlite3.Connection, project_id: str, key: str, asset_id: str = "") -> None:
    """A key must be this project's footage, either catalogued locally or present remotely.

    A clip that is catalogued but not uploaded yet has no key. That is not an error: the chapter
    can be reviewed, selected and approved offline, and the manifest reports the chapter as
    skipped (``no-r2-key``) until the object exists. Nothing invents a key.
    """
    cleaned = str(key or "").strip()
    blocked = _identity_blocked(conn, project_id, asset_id, cleaned)
    if blocked:
        raise CoverageError(
            "this clip is unresolved in identity review ("
            + ("marked as not handbook footage" if blocked == "unrelated" else blocked)
            + "); confirm its identity before assigning it to a chapter"
        )
    if not cleaned:
        if not asset_id:
            raise CoverageError("this clip has no R2 key yet — upload it before assigning the chapter")
        row = conn.execute(
            "SELECT 1 FROM asset WHERE id = ? AND project_id = ?", (asset_id, project_id)
        ).fetchone()
        if row is None:
            raise CoverageError("that clip belongs to another project")
        return
    if asset_id:
        row = conn.execute(
            "SELECT r2_key FROM asset WHERE id = ? AND project_id = ?", (asset_id, project_id)
        ).fetchone()
        if row is None:
            raise CoverageError("that clip belongs to another project")
        if str(row["r2_key"] or "").strip() and str(row["r2_key"]) != cleaned:
            raise CoverageError("the selected clip's R2 key changed; refresh and try again")
    known = conn.execute(
        "SELECT 1 FROM r2_object WHERE project_id = ? AND key = ?", (project_id, cleaned)
    ).fetchone()
    if not known:
        local = conn.execute(
            "SELECT 1 FROM asset WHERE project_id = ? AND r2_key = ? AND r2_key <> ''",
            (project_id, cleaned),
        ).fetchone()
        if not local:
            raise CoverageError(
                "that object key is not part of this project's inventory; sync R2 or pick a candidate"
            )


def _assignment_row(conn, project_id, slug, handbook, chapter) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM chapter_assignment WHERE project_id = ? AND pattern_slug = ?"
        " AND handbook = ? AND chapter = ?",
        (project_id, slug, handbook, int(chapter)),
    ).fetchone()


def choose(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    pattern: str,
    handbook: str,
    chapter: int,
    r2_key: str = "",
    asset_id: str = "",
    notes: str = "",
) -> sqlite3.Row:
    """Select an object for a chapter. This grants no editorial approval.

    Re-selecting a different key resets approval and playback verification, because the previous
    approval was about the previous file.
    """
    slug, hb, number = _require(conn, project_id, pattern, handbook, chapter)
    key = str(r2_key or "").strip()
    if not key and asset_id:
        row = conn.execute(
            "SELECT r2_key FROM asset WHERE id = ? AND project_id = ?", (asset_id, project_id)
        ).fetchone()
        if row is None:
            raise CoverageError("that clip belongs to another project")
        key = str(row["r2_key"] or "")
    _validate_key(conn, project_id, key, asset_id)
    version = _version_from_key(key)
    name = _display_name(conn, project_id, slug, pattern)
    now = db.utc_now()
    existing = _assignment_row(conn, project_id, slug, hb, number)
    changed_file = existing is not None and str(existing["r2_key"]) != key
    with db.transaction(conn):
        if existing is None:
            conn.execute(
                "INSERT INTO chapter_assignment (project_id, pattern_slug, pattern_name, handbook,"
                " chapter, r2_key, asset_id, version, status, playback_verified, notes, updated_at,"
                " approved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'selected', 0, ?, ?, NULL)",
                (project_id, slug, name, hb, number, key, asset_id or None, version,
                 str(notes or ""), now),
            )
        else:
            conn.execute(
                "UPDATE chapter_assignment SET pattern_name = ?, r2_key = ?,"
                " asset_id = COALESCE(?, asset_id), version = ?, notes = ?,"
                " status = ?, playback_verified = ?, approved_at = ?, updated_at = ?"
                " WHERE project_id = ? AND pattern_slug = ? AND handbook = ? AND chapter = ?",
                (
                    name, key, asset_id or None, version, str(notes or ""),
                    "selected" if changed_file else str(existing["status"]),
                    0 if changed_file else int(existing["playback_verified"]),
                    None if changed_file else existing["approved_at"],
                    now, project_id, slug, hb, number,
                ),
            )
        _event(
            conn, project_id, pattern=slug, handbook=hb, chapter=number, key=key,
            action="chose",
            detail={"replaced": str(existing["r2_key"]) if existing else "", "reset": changed_file},
        )
        db.audit(conn, "chapter.choose", project_id, {"pattern": slug, "handbook": hb, "chapter": number, "key": key})
    row = _assignment_row(conn, project_id, slug, hb, number)
    assert row is not None
    return row


def approve(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    pattern: str,
    handbook: str,
    chapter: int,
    notes: str = "",
) -> sqlite3.Row:
    """Editorial approval of the selected key. Requires an existing selection."""
    slug, hb, number = _require(conn, project_id, pattern, handbook, chapter)
    existing = _assignment_row(conn, project_id, slug, hb, number)
    if existing is None:
        raise CoverageError("select a video for this chapter before approving it")
    if not (str(existing["asset_id"] or "").strip() or str(existing["r2_key"] or "").strip()):
        raise CoverageError("select a video for this chapter before approving it")
    _validate_key(conn, project_id, str(existing["r2_key"]), str(existing["asset_id"] or ""))
    now = db.utc_now()
    with db.transaction(conn):
        conn.execute(
            "UPDATE chapter_assignment SET status = 'approved', approved_at = ?, updated_at = ?,"
            " notes = CASE WHEN ? = '' THEN notes ELSE ? END"
            " WHERE project_id = ? AND pattern_slug = ? AND handbook = ? AND chapter = ?",
            (now, now, str(notes or ""), str(notes or ""), project_id, slug, hb, number),
        )
        _event(
            conn, project_id, pattern=slug, handbook=hb, chapter=number,
            key=str(existing["r2_key"]), action="approved",
        )
        db.audit(conn, "chapter.approve", project_id, {"pattern": slug, "handbook": hb, "chapter": number})
    row = _assignment_row(conn, project_id, slug, hb, number)
    assert row is not None
    return row


def unapprove(
    conn: sqlite3.Connection, project_id: str, *, pattern: str, handbook: str, chapter: int
) -> sqlite3.Row | None:
    slug, hb, number = _require(conn, project_id, pattern, handbook, chapter)
    existing = _assignment_row(conn, project_id, slug, hb, number)
    if existing is None:
        return None
    with db.transaction(conn):
        conn.execute(
            "UPDATE chapter_assignment SET status = 'selected', approved_at = NULL, updated_at = ?"
            " WHERE project_id = ? AND pattern_slug = ? AND handbook = ? AND chapter = ?",
            (db.utc_now(), project_id, slug, hb, number),
        )
        _event(
            conn, project_id, pattern=slug, handbook=hb, chapter=number,
            key=str(existing["r2_key"]), action="unapproved",
        )
        db.audit(conn, "chapter.unapprove", project_id, {"pattern": slug, "handbook": hb, "chapter": number})
    return _assignment_row(conn, project_id, slug, hb, number)


def set_verified(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    pattern: str,
    handbook: str,
    chapter: int,
    verified: bool = True,
) -> sqlite3.Row | None:
    """Record that a human has actually watched the selected video for this chapter."""
    slug, hb, number = _require(conn, project_id, pattern, handbook, chapter)
    existing = _assignment_row(conn, project_id, slug, hb, number)
    if existing is None:
        raise CoverageError("select a video before marking playback verified")
    with db.transaction(conn):
        conn.execute(
            "UPDATE chapter_assignment SET playback_verified = ?, updated_at = ?"
            " WHERE project_id = ? AND pattern_slug = ? AND handbook = ? AND chapter = ?",
            (1 if verified else 0, db.utc_now(), project_id, slug, hb, number),
        )
        _event(
            conn, project_id, pattern=slug, handbook=hb, chapter=number,
            key=str(existing["r2_key"]),
            action="playback-verified" if verified else "playback-unverified",
        )
    return _assignment_row(conn, project_id, slug, hb, number)


def unassign(conn: sqlite3.Connection, project_id: str, *, pattern: str, handbook: str, chapter: int) -> bool:
    """Forget the chapter's selection. The media file and the R2 object are untouched."""
    slug, hb, number = _require(conn, project_id, pattern, handbook, chapter)
    existing = _assignment_row(conn, project_id, slug, hb, number)
    if existing is None:
        return False
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM chapter_assignment WHERE project_id = ? AND pattern_slug = ?"
            " AND handbook = ? AND chapter = ?",
            (project_id, slug, hb, number),
        )
        _event(
            conn, project_id, pattern=slug, handbook=hb, chapter=number,
            key=str(existing["r2_key"]), action="unassigned",
            detail={"was": str(existing["status"])},
        )
        db.audit(conn, "chapter.unassign", project_id, {"pattern": slug, "handbook": hb, "chapter": number})
    return True


def _asset_marker(asset_id: str = "") -> str:
    """Stable disposition key for a candidate that has no object key yet."""
    cleaned = str(asset_id or "").strip()
    return f"asset:{cleaned}" if cleaned else ""


def reject_candidate(
    conn: sqlite3.Connection,
    project_id: str,
    r2_key: str = "",
    *,
    asset_id: str = "",
    reason: str = "",
) -> None:
    """Reject a candidate for this project. A later sync will not resurface it as a suggestion.

    A clip that is not uploaded yet has no key; it is rejected by asset id instead and stored
    under the marker ``asset:<id>`` so the decision survives re-syncs and re-imports.
    """
    key = str(r2_key or "").strip()
    marker = ""
    if not key:
        marker = _asset_marker(asset_id)
        if not marker:
            raise CoverageError("a candidate needs an object key or a catalogued clip")
        if conn.execute(
            "SELECT 1 FROM asset WHERE id = ? AND project_id = ?", (str(asset_id), project_id)
        ).fetchone() is None:
            raise CoverageError("that clip belongs to another project")
        key = marker
    _project(conn, project_id)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO chapter_candidate_state (project_id, r2_key, disposition, reason, updated_at)"
            " VALUES (?, ?, 'rejected', ?, ?) ON CONFLICT (project_id, r2_key) DO UPDATE SET"
            " disposition = 'rejected', reason = excluded.reason, updated_at = excluded.updated_at",
            (project_id, key, str(reason or ""), db.utc_now()),
        )
        # Rejecting the selected video must not leave an approved chapter pointing at it.
        if marker:
            stale = conn.execute(
                "SELECT * FROM chapter_assignment WHERE project_id = ? AND (r2_key = ? OR asset_id = ?)",
                (project_id, key, str(asset_id)),
            ).fetchall()
        else:
            stale = conn.execute(
                "SELECT * FROM chapter_assignment WHERE project_id = ? AND r2_key = ?",
                (project_id, key),
            ).fetchall()
        for row in stale:
            conn.execute(
                "DELETE FROM chapter_assignment WHERE project_id = ? AND pattern_slug = ?"
                " AND handbook = ? AND chapter = ?",
                (project_id, row["pattern_slug"], row["handbook"], row["chapter"]),
            )
            _event(
                conn, project_id, pattern=str(row["pattern_slug"]), handbook=str(row["handbook"]),
                chapter=int(row["chapter"]), key=key, action="cleared-after-reject",
                detail={"was": str(row["status"])},
            )
        db.audit(conn, "chapter.reject", project_id, {"key": key, "reason": str(reason or "")[:200]})


def restore_candidate(
    conn: sqlite3.Connection, project_id: str, r2_key: str = "", *, asset_id: str = ""
) -> None:
    key = str(r2_key or "").strip() or _asset_marker(asset_id)
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM chapter_candidate_state WHERE project_id = ? AND r2_key = ?",
            (project_id, key),
        )
        db.audit(conn, "chapter.restore", project_id, {"key": key})


def rejected_keys(conn: sqlite3.Connection, project_id: str) -> list[str]:
    return [
        str(row["r2_key"])
        for row in conn.execute(
            "SELECT r2_key FROM chapter_candidate_state WHERE project_id = ? AND disposition = 'rejected'"
            " ORDER BY updated_at DESC",
            (project_id,),
        ).fetchall()
    ]


def history(conn: sqlite3.Connection, project_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM chapter_event WHERE project_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (project_id, max(1, int(limit))),
    ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------- manifest bridge
def approved_assignments(conn: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    """Approved chapter decisions shaped exactly like manifest v1 assignments.

    Remote-only objects are included: the manifest contract only needs the exact key and the
    editorial identity, not a local file.
    """
    rows = conn.execute(
        "SELECT ca.*, o.size_bytes AS object_size, o.etag AS object_etag,"
        " o.last_modified AS object_modified, o.matched_asset_id AS object_asset,"
        " a.filename AS asset_filename, a.duration_s AS asset_duration,"
        " a.width AS asset_width, a.height AS asset_height, a.chapter AS asset_chapter"
        " FROM chapter_assignment ca"
        " LEFT JOIN r2_object o ON o.project_id = ca.project_id AND o.key = ca.r2_key"
        # A chapter may be assigned by key before (or without) the local clip being linked, so the
        # matched asset is the fallback source of duration/resolution/chapter label.
        " LEFT JOIN asset a ON a.id = COALESCE(ca.asset_id, o.matched_asset_id)"
        " AND a.project_id = ca.project_id"
        " WHERE ca.project_id = ? AND ca.status = 'approved' AND ca.r2_key <> ''"
        " ORDER BY ca.pattern_name COLLATE NOCASE, ca.handbook, ca.chapter",
        (project_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        key = str(row["r2_key"])
        version = row["version"]
        if version is None:
            version = _version_from_key(key)
        chapter = int(row["chapter"])
        label = str(row["asset_chapter"] or "").strip() or f"Ch.{chapter}"
        out.append(
            {
                "pattern_id": str(row["pattern_slug"]),
                "pattern_name": str(row["pattern_name"] or row["pattern_slug"]),
                "handbook_type": str(row["handbook"]),
                "chapter_id": chapter,
                "chapter_label": label,
                "version": int(version) if version is not None else None,
                "asset_id": str(row["asset_id"] or row["object_asset"] or ""),
                "r2_key": key,
                "filename": str(row["asset_filename"] or Path(key).name),
                "duration_s": row["asset_duration"],
                "width": row["asset_width"],
                "height": row["asset_height"],
                "approval": {
                    "status": "approved",
                    "review_status": "approved",
                    "playback_verified": bool(row["playback_verified"]),
                    "approved_at": str(row["approved_at"] or ""),
                    "source": "chapter-assignment",
                },
            }
        )
    return out


def keyless_approvals(conn: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    """Approved chapters whose video is local only, so there is no object key to export yet.

    They are real decisions and must be visible in the export report, not silently dropped.
    """
    rows = conn.execute(
        "SELECT ca.*, a.filename AS asset_filename FROM chapter_assignment ca"
        " LEFT JOIN asset a ON a.id = ca.asset_id AND a.project_id = ca.project_id"
        " WHERE ca.project_id = ? AND ca.status = 'approved' AND TRIM(COALESCE(ca.r2_key, '')) = ''"
        " ORDER BY ca.pattern_name COLLATE NOCASE, ca.handbook, ca.chapter",
        (project_id,),
    ).fetchall()
    return [
        {
            "asset_id": str(row["asset_id"] or ""),
            "reason": "no-r2-key",
            "pattern_id": str(row["pattern_slug"]),
            "handbook_type": str(row["handbook"]),
            "chapter_id": int(row["chapter"]),
            "filename": str(row["asset_filename"] or ""),
        }
        for row in rows
    ]


def assignment_identities(assignments: Iterable[dict[str, Any]]) -> set[tuple[str, str, int]]:
    out: set[tuple[str, str, int]] = set()
    for item in assignments:
        try:
            out.add((str(item["pattern_id"]), str(item["handbook_type"]), int(item["chapter_id"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out
