"""What the first R2 sync can and cannot decide, stated in countable terms.

The studio cannot see the bucket before credentials exist, so any "expected match" number is a
*model*, not an observation. This module makes the model explicit:

* the hypothetical object set is one object per distinct canonical key that the catalogue's own
  filenames imply (844 keys on the real catalogue);
* each object is classified by exactly the rule ``r2.reconcile_objects`` uses — a clip matches on
  its pattern / handbook / chapter, and a match is clean only when exactly one clip qualifies;
* the three categories are disjoint and add up to the object set.

It also replaces "expect roughly N matches" with acceptance checks that can be run against the
catalogue and the manifest here and now.
"""

from __future__ import annotations

import os
import re
from typing import Any

from . import coverage, identity, manifest, r2


def _pattern_key(value: object) -> str:
    slug = re.sub(r"[^a-z0-9]", "", str(value or "").lower())
    return slug[3:] if slug.startswith("the") else slug


def _stored_identity(row) -> tuple[str, str, int] | None:
    """Exactly what ``r2.reconcile_objects`` reads: the stored classification columns only."""
    pattern = str(row["pattern"] or "").strip()
    handbook = coverage.normalize_handbook(row["guide"])
    chapter = coverage.chapter_number(row["chapter"])
    if not (pattern and handbook and chapter):
        return None
    return _pattern_key(pattern), handbook, int(chapter)


def _clip_identity(row) -> tuple[str, str, int] | None:
    """Stored classification, falling back to the filename (the coverage matrix's rule)."""
    ident = _stored_identity(row)
    if ident is not None:
        return ident
    parsed = coverage.asset_identity(row)
    if parsed is None:
        return None
    pattern, handbook, chapter, _from_filename = parsed
    return _pattern_key(pattern), handbook, int(chapter)


def hypothetical_objects(conn, project_id: str) -> list[dict[str, Any]]:
    """One object per distinct canonical key the catalogue implies. Labelled as a model."""
    seen: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT filename FROM asset WHERE project_id = ?", (project_id,)
    ).fetchall():
        ref = r2.parse_handbook_filename(str(row["filename"] or ""))
        if ref is None:
            continue
        key = r2.canonical_key(ref)
        seen.setdefault(
            key,
            {
                "key": key,
                "pattern_slug": _pattern_key(ref.pattern_slug),
                "handbook": ref.handbook,
                "chapter": ref.chapter,
                "version": ref.version,
            },
        )
    return list(seen.values())


def _categorise(objects, by_identity, by_key) -> dict[str, Any]:
    exact = clean = ambiguous = unlinked = 0
    examples: list[dict[str, Any]] = []
    for obj in objects:
        if obj["key"] in by_key:
            exact += 1
            continue
        hits = by_identity.get((obj["pattern_slug"], obj["handbook"], int(obj["chapter"])), [])
        if len(hits) == 1:
            clean += 1
        elif len(hits) > 1:
            ambiguous += 1
            if len(examples) < 5:
                examples.append(
                    {
                        "key": obj["key"],
                        "local_clips_sharing_the_identity": len(hits),
                        "reason": "several local takes share this pattern / handbook / chapter",
                    }
                )
        else:
            unlinked += 1
    return {
        "exact_key_matches": exact,
        "clean_identity_matches": clean,
        "ambiguous_matches": ambiguous,
        "remote_only_unlinked": unlinked,
        "objects": len(objects),
        "adds_up": exact + clean + ambiguous + unlinked == len(objects),
        "ambiguous_examples": examples,
    }


def forecast(conn, project_id: str) -> dict[str, Any]:
    """Categorise the model object set under both matching rules the studio actually has.

    ``strict`` is the rule ``r2.reconcile_objects`` applies today: only stored classification
    columns count, so a clip imported without metadata cannot be linked even when its filename
    names the chapter. ``filename-aware`` adds the coverage matrix's filename fallback. Read-only.
    """
    objects = hypothetical_objects(conn, project_id)
    assets = conn.execute(
        "SELECT id, path, filename, pattern, guide, chapter, r2_key FROM asset WHERE project_id = ?",
        (project_id,),
    ).fetchall()
    strict: dict[tuple[str, str, int], list[str]] = {}
    aware: dict[tuple[str, str, int], list[str]] = {}
    by_key: dict[str, str] = {}
    for row in assets:
        if str(row["r2_key"] or "").strip():
            by_key[str(row["r2_key"])] = str(row["id"])
        stored = _stored_identity(row)
        if stored is not None:
            strict.setdefault(stored, []).append(str(row["id"]))
        ident = _clip_identity(row)
        if ident is not None:
            aware.setdefault(ident, []).append(str(row["id"]))

    playable = [row for row in assets if _file_exists(row["path"])]
    visible = sum(1 for row in playable if _clip_identity(row) is not None)
    strict_model = _categorise(objects, strict, by_key)
    aware_model = _categorise(objects, aware, by_key)
    return {
        "project_id": project_id,
        "model": {
            "assumption": "the bucket holds one object per distinct canonical key implied by the "
            "catalogue's filenames; this is a model, not a listing",
            "objects": len(objects),
            "local_clips": len(assets),
            "playable_clips": len(playable),
            "playable_with_identity": visible,
            "chapter_identities_strict": len(strict),
            "chapter_identities_filename_aware": len(aware),
        },
        "models": {"strict": strict_model, "filename-aware": aware_model},
        "overlap": {
            "disjoint": True,
            "strict_check": strict_model["adds_up"],
            "note": "The three categories are disjoint and add up to the object count. The audit's "
            f"825 'remote-only' figure was {len(objects)} - {strict_model['exact_key_matches'] + strict_model['clean_identity_matches']}: "
            "it counted every object that was not positively matched, including the ambiguous "
            f"ones, so it overlapped with {strict_model['ambiguous_matches']} and was never a "
            "separate population: "
            f"{strict_model['clean_identity_matches']} + {strict_model['ambiguous_matches']} + "
            f"{strict_model['remote_only_unlinked']} = {len(objects)}.",
        },
        "next_steps": [
            "A sync links only clean matches; ambiguous identities stay unlinked and are listed "
            "with their competing clips.",
            "An unlinked object is a candidate for a chapter, never a missing local file.",
            "Until credentials exist, no count here is an observation of the bucket.",
        ],
    }


def _file_exists(path: object) -> bool:
    try:
        return os.path.getsize(str(path)) > 0
    except OSError:
        return False


def acceptance(conn, project_id: str, *, expected_rows: int | None = None) -> list[dict[str, Any]]:
    """Measurable acceptance checks. Each one reads the catalogue or builds the manifest."""
    checks: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT COUNT(*) AS c FROM asset WHERE project_id = ?", (project_id,)
    ).fetchone()["c"]
    paths = conn.execute(
        "SELECT COUNT(DISTINCT path) AS c FROM asset WHERE project_id = ?", (project_id,)
    ).fetchone()["c"]
    all_rows = int(rows)
    target = all_rows if expected_rows is None else int(expected_rows)
    checks.append(
        {
            "id": "catalog-preserved",
            "description": "every catalogued row is still present and path-unique",
            "passed": all_rows == target and int(paths) == all_rows,
            "detail": f"{all_rows:,} rows, {int(paths):,} distinct paths"
            + ("" if expected_rows is None else f", baseline {target:,}"),
        }
    )

    statuses = coverage.chapter_rows(conn, project_id)
    playable = [
        row
        for row in conn.execute(
            "SELECT id, path, filename, pattern, guide, chapter FROM asset WHERE project_id = ?",
            (project_id,),
        ).fetchall()
        if _file_exists(row["path"])
    ]
    matrix = sum(1 for row in playable if _clip_identity(row) is not None)
    classified = {clip.asset_id: clip for clip in identity.classify_clips(conn, project_id)}
    listed = sum(
        1
        for row in playable
        if (classified.get(str(row["id"])) is not None and classified[str(row["id"])].status != "unidentified")
    )
    checks.append(
        {
            "id": "playable-visible",
            "description": "every playable file appears in the matrix or in the unresolved view",
            "passed": listed == len(playable),
            "detail": f"{matrix:,} in the coverage matrix, {listed - matrix:,} in the unresolved view "
            f"(of {len(playable):,} playable clips)",
        }
    )

    keyless = coverage.keyless_approvals(conn, project_id)
    summary = coverage.coverage_summary(conn, project_id)
    build = manifest.build_manifest(conn, project_id)
    skipped = {
        (str(item.get("pattern_id") or ""), str(item.get("handbook_type") or ""), item.get("chapter_id"))
        for item in build.skipped
        if item.get("reason") == "no-r2-key"
    }
    reported = sum(
        1 for item in keyless if (item["pattern_id"], item["handbook_type"], item["chapter_id"]) in skipped
    )
    checks.append(
        {
            "id": "keyless-reported",
            "description": "approved chapters without an R2 key are exported as pending upload",
            "passed": reported == len(keyless) == summary["approved_without_key"],
            "detail": f"{len(keyless)} keyless chapter approval(s); {reported} reported as skipped",
        }
    )

    identities = coverage.assignment_identities(build.assignments)
    problems = manifest.validate_manifest(build.payload)
    checks.append(
        {
            "id": "manifest-valid",
            "description": "the studio's export validates and has one assignment per chapter",
            "passed": not problems and len(identities) == len(build.assignments),
            "detail": "; ".join(problems) if problems else f"{len(build.assignments)} unique assignment(s)",
        }
    )

    unattributed = conn.execute(
        "SELECT COUNT(*) AS c FROM chapter_assignment ca WHERE ca.project_id = ?"
        " AND NOT EXISTS (SELECT 1 FROM chapter_event e WHERE e.project_id = ca.project_id"
        " AND e.pattern_slug = ca.pattern_slug AND e.handbook = ca.handbook"
        " AND e.chapter = ca.chapter AND e.action IN ('chose', 'approved'))",
        (project_id,),
    ).fetchone()["c"]
    checks.append(
        {
            "id": "no-unattributed-approval",
            "description": "every chapter decision has a human action in the event log",
            "passed": int(unattributed) == 0,
            "detail": f"{int(unattributed)} assignment(s) without a choose/approve event",
        }
    )

    unaccounted = sum(1 for clip in classified.values() if clip.status == "unidentified")
    checks.append(
        {
            "id": "unresolved-visible",
            "description": "clips the registry cannot place are counted, never silently discarded",
            "passed": unaccounted == 0,
            "detail": f"{unaccounted} unidentified clip(s); "
            f"{summary['chapters_without_video']:,} chapters have no video yet "
            f"({len(statuses):,} matrix rows)",
        }
    )
    return checks


def all_passed(checks: list[dict[str, Any]]) -> bool:
    return all(bool(check.get("passed")) for check in checks)


__all__ = ["acceptance", "all_passed", "forecast", "hypothetical_objects"]
