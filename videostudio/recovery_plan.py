"""A plan for temporarily unavailable media — not a repair, and never a deletion.

Two classes, because they need different actions:

``A``  the row's SHA-256 is already present on disk. Once the folder that holds that copy is
       imported again, the importer will see the same content and keep the existing row's
       decisions. No download, no relink by filename.
``B``  no local copy is known. These are *not* lost-video claims; the folder may simply not have
       been provided yet. The plan records where to look and what would prove a match.

A remote object is never assumed to match because its name or size looks right. When
authenticated R2 access exists, the plan's comparison (key, size, stored metadata, and a content
hash of the object) decides; until then every B record stays ``unverified``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import db, inventory, r2
from .paths import data_dir


@dataclass
class CopyGroup:
    sha256: str
    surviving_copy: str
    rows: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "class": "A",
            "sha256": self.sha256,
            "surviving_copy": self.surviving_copy,
            "rows": list(self.rows),
            "action": "import the folder that holds the surviving copy; the importer matches by "
            "content hash and keeps this row's identity as it is",
            "verification": [
                "the re-imported file's SHA-256 equals the value above",
                "the existing row is reused (no duplicate is created)",
            ],
        }


@dataclass
class DiscoveryRecord:
    asset_id: str
    filename: str
    path: str
    folder: str
    size_bytes: int
    sha256: str
    pattern_slug: str
    handbook: str
    chapter: int | None
    expected_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "class": "B",
            "asset_id": self.asset_id,
            "filename": self.filename,
            "path": self.path,
            "folder": self.folder,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "identity": {
                "pattern_slug": self.pattern_slug,
                "handbook": self.handbook,
                "chapter": self.chapter,
            },
            "expected_object_key": self.expected_key,
            "status": "unverified",
            "search_hints": [self.filename, self.folder, self.sha256[:12]],
        }


@dataclass
class RecoveryPlan:
    project_id: str = ""
    generated_at: str = ""
    copies: list[CopyGroup] = field(default_factory=list)
    discovery: list[DiscoveryRecord] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def rows_with_copy(self) -> int:
        return sum(len(group.rows) for group in self.copies)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "generated_at": self.generated_at,
            "summary": {
                "rows_missing": self.rows_with_copy + len(self.discovery),
                "class_a_rows": self.rows_with_copy,
                "class_a_content_groups": len(self.copies),
                "class_b_rows": len(self.discovery),
                "class_b_unique_content": len({item.sha256 for item in self.discovery}),
            },
            "class_a_verified_copies": [group.to_dict() for group in self.copies],
            "class_b_discovery": [item.to_dict() for item in self.discovery],
            "remote_comparison": {
                "state": "not run",
                "requires": "authenticated R2 credentials (Settings → Cloudflare R2)",
                "method": [
                    "list the bucket under the configured prefix; compare object keys to "
                    "expected_object_key",
                    "compare size_bytes before anything else; a size mismatch is a rejection, "
                    "not a candidate",
                    "read the object's metadata and, for a candidate, stream it once to compute "
                    "SHA-256; only a hash match may relink a row",
                    "record the result on the row; never overwrite a local file or an approval",
                ],
            },
            "notes": list(self.notes),
        }

    def summary(self) -> str:
        return (
            f"{self.rows_with_copy:,} rows recoverable from {len(self.copies):,} verified copies; "
            f"{len(self.discovery):,} rows with no located copy "
            f"({len({item.sha256 for item in self.discovery}):,} distinct contents)"
        )


def build(conn, project_id: str) -> RecoveryPlan:
    """Classify every missing row. Read-only: the catalogue, the files and R2 are untouched."""
    plan = RecoveryPlan(project_id=project_id, generated_at=db.utc_now())
    rows = inventory.missing_rows(conn, project_id)
    groups: dict[str, CopyGroup] = {}
    for row in rows:
        copy = str(row.get("surviving_copy") or "")
        if copy:
            group = groups.setdefault(copy, CopyGroup(sha256=str(row["sha256"]), surviving_copy=copy))
            group.rows.append(
                {
                    "asset_id": row["asset_id"],
                    "filename": row["filename"],
                    "path": row["path"],
                    "size_bytes": row["size_bytes"],
                }
            )
            continue
        expected = ""
        ref = r2.parse_handbook_filename(str(row["filename"]))
        if ref is not None:
            expected = r2.canonical_key(ref)
        plan.discovery.append(
            DiscoveryRecord(
                asset_id=str(row["asset_id"]),
                filename=str(row["filename"]),
                path=str(row["path"]),
                folder=str(Path(str(row["path"])).parent),
                size_bytes=int(row["size_bytes"] or 0),
                sha256=str(row["sha256"]),
                pattern_slug=str(row["pattern_slug"] or ""),
                handbook=str(row["handbook"] or ""),
                chapter=row["chapter"],
                expected_key=expected,
            )
        )
    plan.copies = sorted(groups.values(), key=lambda group: group.surviving_copy)
    plan.notes = [
        "Missing media is expected while the collection is still being assembled. No row is "
        "deleted, rewritten or replaced by this plan.",
        "Class A rows are recoverable by re-importing the folder that holds the surviving copy; "
        "the importer recognises the content hash and preserves the row's assignments.",
        "Class B rows stay unverified until a file or object's SHA-256 matches. A filename or "
        "size match alone is not accepted.",
    ]
    return plan


def write_report(plan: RecoveryPlan, path: Path | None = None) -> Path:
    target = path or (data_dir() / "recovery-plan.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(plan.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)
    return target


__all__ = ["CopyGroup", "DiscoveryRecord", "RecoveryPlan", "build", "write_report"]
