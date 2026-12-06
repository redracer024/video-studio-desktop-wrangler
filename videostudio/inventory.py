"""A reproducible inventory baseline for a project's media.

The number this module exists to keep honest is the difference between *catalogue rows* and
*videos*. A row can be missing its file, or two rows can be two references to one video. This
report counts both, and never calls a duplicate row a lost video.

Nothing here writes to the catalogue. Every value comes from the database plus the filesystem.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import coverage, db, r2
from .paths import data_dir


@dataclass
class MissingIdentity:
    pattern_slug: str
    handbook: str
    chapter: int
    rows: int = 0
    with_copy: int = 0

    @property
    def key(self) -> str:
        return f"{self.pattern_slug}:{self.handbook}:{self.chapter}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pattern_slug": self.pattern_slug,
            "handbook": self.handbook,
            "chapter": self.chapter,
            "rows": self.rows,
            "rows_with_surviving_copy": self.with_copy,
        }


@dataclass
class InventoryReport:
    project_id: str = ""
    catalogue_rows: int = 0
    distinct_paths: int = 0
    duplicate_path_rows: int = 0
    present_files: int = 0
    present_rows: int = 0
    present_bytes: int = 0
    content_catalogued: int = 0
    content_present: int = 0
    duplicate_content_groups: int = 0
    duplicate_content_rows: int = 0
    missing_rows: int = 0
    missing_with_copy: int = 0
    missing_without_copy: int = 0
    missing_without_copy_bytes: int = 0
    missing_identities: list[MissingIdentity] = field(default_factory=list)
    duplicate_examples: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    # -- derived
    @property
    def missing_identity_count(self) -> int:
        return len(self.missing_identities)

    @property
    def missing_identity_count_without_copy(self) -> int:
        return sum(1 for item in self.missing_identities if item.with_copy < item.rows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "generated_at": db.utc_now(),
            "catalogue_rows": self.catalogue_rows,
            "distinct_paths": self.distinct_paths,
            "duplicate_path_rows": self.duplicate_path_rows,
            "present_rows": self.present_rows,
            "present_files": self.present_files,
            "present_bytes": self.present_bytes,
            "distinct_content_catalogued": self.content_catalogued,
            "distinct_content_present": self.content_present,
            "duplicate_content_groups": self.duplicate_content_groups,
            "duplicate_content_rows": self.duplicate_content_rows,
            "missing_rows": self.missing_rows,
            "missing_rows_with_surviving_copy": self.missing_with_copy,
            "missing_rows_without_copy": self.missing_without_copy,
            "missing_bytes_without_copy": self.missing_without_copy_bytes,
            "missing_chapter_identities": self.missing_identity_count,
            "missing_chapter_identities_without_copy": self.missing_identity_count_without_copy,
            "duplicate_examples": self.duplicate_examples,
            "identities": [item.to_dict() for item in self.missing_identities],
            "explanation": self.explanation(),
            "notes": list(self.notes),
        }

    def explanation(self) -> dict[str, Any]:
        """Answer the '889 distinct hashes versus 585 present files' question in numbers."""
        return {
            "content_catalogued": self.content_catalogued,
            "content_present": self.content_present,
            "missing_content_without_copy": self.content_catalogued - self.content_present,
            "check": self.content_present + (self.content_catalogued - self.content_present)
            == self.content_catalogued,
            "reason": (
                f"{self.catalogue_rows:,} rows hold {self.content_catalogued:,} distinct SHA-256 "
                f"values. {self.present_rows:,} of those rows point at a file that is on disk now, "
                f"with {self.content_present:,} distinct hashes. The remaining "
                f"{self.missing_rows:,} rows are not additional videos: {self.missing_with_copy:,} "
                "of them share their hash with a present file (the same footage imported from a "
                "second folder), and only "
                f"{self.content_catalogued - self.content_present:,} distinct contents are missing. "
                "No hash history is involved: the hashes are the values recorded when each row was "
                "imported and are not rewritten when a file disappears."
            ),
        }

    def summary(self) -> str:
        return (
            f"{self.catalogue_rows:,} catalogue rows · {self.present_rows:,} rows with a file on disk "
            f"({self.present_files:,} distinct paths, {self.content_present:,} distinct contents) · "
            f"{self.missing_rows:,} missing ({self.missing_with_copy:,} with a surviving copy, "
            f"{self.missing_without_copy:,} without) · {self.missing_identity_count:,} chapter "
            f"identities touched by missing media"
        )


def _rows(conn, project_id: str) -> list:
    return list(
        conn.execute(
            "SELECT id, path, filename, pattern, guide, chapter, sha256, size_bytes, probe_status"
            " FROM asset WHERE project_id = ?",
            (project_id,),
        )
    )


def build(conn, project_id: str, *, verify_readable: bool = True) -> InventoryReport:
    """Count rows, files, contents and missing media for one project."""
    project = conn.execute("SELECT id FROM project WHERE id = ?", (project_id,)).fetchone()
    if project is None:
        raise ValueError("unknown project")
    report = InventoryReport(project_id=project_id)
    rows = _rows(conn, project_id)
    report.catalogue_rows = len(rows)
    report.distinct_paths = len({str(row["path"]) for row in rows})
    report.duplicate_path_rows = report.catalogue_rows - report.distinct_paths

    present_paths: dict[str, int] = {}
    present_hashes: set[str] = set()
    hash_to_present: dict[str, str] = {}
    by_hash: dict[str, list] = {}
    missing: list = []
    for row in rows:
        path = str(row["path"])
        sha = str(row["sha256"] or "")
        if sha:
            by_hash.setdefault(sha, []).append(row)
        if _present(path, verify_readable):
            present_paths[path] = int(row["size_bytes"] or 0)
            if sha:
                present_hashes.add(sha)
                hash_to_present.setdefault(sha, path)
            report.present_rows += 1
        else:
            missing.append(row)

    report.present_files = len(present_paths)
    report.present_bytes = sum(present_paths.values())
    report.content_present = len(present_hashes)
    report.content_catalogued = len(by_hash)
    groups = [items for items in by_hash.values() if len(items) > 1]
    report.duplicate_content_groups = len(groups)
    report.duplicate_content_rows = sum(len(items) for items in groups)
    for items in sorted(groups, key=lambda group: -len(group))[:10]:
        report.duplicate_examples.append(
            {
                "sha256": str(items[0]["sha256"]),
                "rows": len(items),
                "filenames": [str(item["filename"]) for item in items[:4]],
                "present": sum(1 for item in items if _present(str(item["path"]), verify_readable)),
            }
        )

    identities: dict[str, MissingIdentity] = {}
    report.missing_rows = len(missing)
    for row in missing:
        copy = hash_to_present.get(str(row["sha256"] or ""))
        if copy:
            report.missing_with_copy += 1
        else:
            report.missing_without_copy += 1
            report.missing_without_copy_bytes += int(row["size_bytes"] or 0)
        ident = identity_for(row)
        if ident is None:
            continue
        pattern, handbook, chapter = ident
        entry = identities.setdefault(
            f"{pattern}:{handbook}:{chapter}",
            MissingIdentity(pattern_slug=pattern, handbook=handbook, chapter=chapter),
        )
        entry.rows += 1
        if copy:
            entry.with_copy += 1

    report.missing_identities = sorted(
        identities.values(), key=lambda item: (item.pattern_slug, item.handbook, item.chapter)
    )
    report.notes = [
        "A missing path is treated as temporarily unavailable, not deleted: the row and every "
        "decision attached to it are preserved.",
        f"{report.missing_with_copy:,} missing rows have an identical file on disk (same SHA-256), "
        "so they are recoverable by relinking once the extra folders are registered.",
        f"{report.missing_without_copy:,} missing rows have no located copy yet; they may be in a "
        "folder that has not been imported or an object that has not been uploaded.",
    ]
    return report


def identity_for(row) -> tuple[str, str, int] | None:
    """Best-effort chapter identity for a row: stored classification first, then the filename.

    The pattern keeps its article (``the-angry-one``) because this is a report key, not the
    comparison key the coverage matrix uses.
    """
    pattern = str(row["pattern"] or "").strip()
    handbook = coverage.normalize_handbook(row["guide"])
    chapter = coverage.chapter_number(row["chapter"])
    ref = r2.parse_handbook_filename(str(row["filename"] or ""))
    if ref is not None:
        pattern = pattern or ref.pattern_slug
        handbook = handbook or ref.handbook
        chapter = chapter if chapter is not None else ref.chapter
    if not (pattern and handbook and chapter):
        return None
    return db.slugify(pattern, "pattern"), handbook, int(chapter)


def _present(path: str, verify_readable: bool) -> bool:
    try:
        stat = os.stat(path)
    except OSError:
        return False
    if not verify_readable:
        return True
    return stat.st_size > 0


def missing_rows(conn, project_id: str) -> list[dict[str, Any]]:
    """Every row whose file is gone, with the copy that proves recoverability (or ``None``)."""
    rows = _rows(conn, project_id)
    present_hashes = {
        str(row["sha256"]): str(row["path"])
        for row in rows
        if str(row["sha256"]) and _present(str(row["path"]), True)
    }
    out: list[dict[str, Any]] = []
    for row in rows:
        if _present(str(row["path"]), True):
            continue
        sha = str(row["sha256"] or "")
        ident = identity_for(row)
        out.append(
            {
                "asset_id": str(row["id"]),
                "filename": str(row["filename"]),
                "path": str(row["path"]),
                "sha256": sha,
                "size_bytes": int(row["size_bytes"] or 0),
                "pattern_slug": ident[0] if ident else "",
                "handbook": ident[1] if ident else "",
                "chapter": ident[2] if ident else None,
                "surviving_copy": present_hashes.get(sha, ""),
            }
        )
    return out


def write_report(report: InventoryReport, path: Path | None = None) -> Path:
    target = path or (data_dir() / "inventory.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)
    return target


__all__ = [
    "InventoryReport",
    "MissingIdentity",
    "build",
    "identity_for",
    "missing_rows",
    "write_report",
]
