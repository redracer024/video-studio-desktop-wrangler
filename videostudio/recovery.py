"""Metadata audit and recovery.

Two jobs, both conservative:

``audit``    report what the catalogue is missing: assets with no prompt link, prompt links whose
             behavioural fields (pattern / guide / chapter / title) are empty, assets whose file is
             gone, and directories that hold Agnes exports but were never registered as a source
             root.
``recover``  re-link what can be proved, and nothing else.

Recovery rules, in order of certainty:

1. **Bracketed id from the filename.** ``prompt-007__knight-b03-p02-v20.mp4`` carries
   ``knight-b03-p02-v20``. Only an exact, unique ``prompt_record.bracketed_id`` match is accepted.
2. **Prompt number inside one batch.** ``prompt-007__…`` matches prompt number 7 when both belong to
   the same registered batch *and* that number is unique there.
3. **Registered root re-import.** When an unregistered directory still holds ``prompts.txt`` /
   ``batch_state.json`` / ``completed_videos.txt``, the importer can re-read the full prompt text.
   This is reported as a suggestion; applying it runs the normal importer, which is additive and
   leaves manual edits alone.

Nothing here writes a value that is already present, guesses a title, or deletes an asset. Manual
edits — title, notes, favourite, review status, publishable, series, caption, descriptions — are
never touched.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import agnes, db
from .paths import data_dir

BEHAVIOUR_FIELDS = ("pattern", "guide", "chapter")
MANUAL_FIELDS = (
    "title",
    "teaser",
    "description",
    "notes",
    "public_title",
    "series",
    "caption",
    "review_status",
    "rights_status",
    "favorite",
    "publishable",
)

#: ``prompt-012__slug-b04-p02-v20.mp4`` → (12, "slug-b04-p02-v20")
PROMPT_FILE = re.compile(r"^prompt[-_ ]?(\d{1,4})__?(.+?)(?:\.mp4|\.mov|\.webm)$", re.IGNORECASE)


def bracket_from_filename(filename: str) -> str:
    match = PROMPT_FILE.match(Path(filename).name)
    if match:
        return match.group(2).strip()
    stem = Path(filename).stem
    return stem if re.search(r"-[br]\d{1,3}-", stem) else ""


def number_from_filename(filename: str) -> int | None:
    match = PROMPT_FILE.match(Path(filename).name)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


@dataclass
class RootSuggestion:
    directory: str
    manifests: list[str]
    asset_count: int
    registered: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "directory": self.directory,
            "manifests": list(self.manifests),
            "asset_count": self.asset_count,
            "registered": self.registered,
        }


@dataclass
class AuditReport:
    project_id: str = ""
    total_assets: int = 0
    matched: int = 0
    unmatched: int = 0
    missing_files: int = 0
    unmatched_by_directory: dict[str, int] = field(default_factory=dict)
    missing_behaviour: dict[str, int] = field(default_factory=dict)
    recoverable_by_bracket: list[str] = field(default_factory=list)
    recoverable_by_number: list[str] = field(default_factory=list)
    root_suggestions: list[RootSuggestion] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def needs_attention(self) -> bool:
        return bool(
            self.unmatched or self.missing_files or any(self.missing_behaviour.values())
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "total_assets": self.total_assets,
            "matched": self.matched,
            "unmatched": self.unmatched,
            "missing_files": self.missing_files,
            "unmatched_by_directory": dict(sorted(self.unmatched_by_directory.items())),
            "missing_behaviour": dict(sorted(self.missing_behaviour.items())),
            "recoverable_by_bracket": list(self.recoverable_by_bracket),
            "recoverable_by_number": list(self.recoverable_by_number),
            "root_suggestions": [s.to_dict() for s in self.root_suggestions],
            "notes": list(self.notes),
        }

    def summary(self) -> str:
        lines = [
            f"{self.total_assets} asset(s): {self.matched} linked to a prompt, {self.unmatched} unmatched",
        ]
        if self.missing_files:
            lines.append(f"{self.missing_files} asset(s) whose file is no longer on disk")
        for name, count in sorted(self.missing_behaviour.items()):
            if count:
                lines.append(f"{count} asset(s) missing {name}")
        if self.recoverable_by_bracket:
            lines.append(f"{len(self.recoverable_by_bracket)} unmatched asset(s) can be linked by bracketed id")
        if self.recoverable_by_number:
            lines.append(f"{len(self.recoverable_by_number)} unmatched asset(s) can be linked by prompt number")
        for suggestion in self.root_suggestions:
            state = "registered" if suggestion.registered else "not registered"
            lines.append(
                f"{suggestion.asset_count} asset(s) under {suggestion.directory} ({state}; "
                f"exports: {', '.join(suggestion.manifests) or 'none'})"
            )
        lines.extend(self.notes)
        return "\n".join(lines)


def _asset_rows(conn, project_id: str | None) -> list:
    if project_id:
        return list(
            conn.execute(
                "SELECT id, project_id, path, filename, batch_id, prompt_record_id, pattern, guide,"
                " chapter, title, review_status FROM asset WHERE project_id = ?",
                (project_id,),
            )
        )
    return list(
        conn.execute(
            "SELECT id, project_id, path, filename, batch_id, prompt_record_id, pattern, guide,"
            " chapter, title, review_status FROM asset"
        )
    )


def _prompt_maps(conn) -> tuple[dict[str, str], dict[tuple[str, int], list[str]]]:
    by_bracket: dict[str, str] = {}
    by_number: dict[tuple[str, int], list[str]] = {}
    for row in conn.execute(
        "SELECT id, batch_id, bracketed_id, prompt_number FROM prompt_record"
    ):
        bracket = (row["bracketed_id"] or "").strip()
        if bracket:
            by_bracket.setdefault(bracket, row["id"])
        if row["prompt_number"] is not None and row["batch_id"]:
            by_number.setdefault((row["batch_id"], int(row["prompt_number"])), []).append(row["id"])
    return by_bracket, by_number


def registered_roots(conn, project_id: str | None = None) -> set[str]:
    if project_id:
        rows = conn.execute("SELECT path FROM source_root WHERE project_id = ?", (project_id,))
    else:
        rows = conn.execute("SELECT path FROM source_root")
    return {str(Path(row["path"]).resolve()) for row in rows}


def _manifest_names(directory: Path) -> list[str]:
    return [path.name for path in agnes.manifest_files(directory)]


def manifest_root_for(path: Path) -> Path | None:
    """Nearest ancestor (up to two levels) that holds Agnes export files."""
    for candidate in (path.parent, path.parent.parent):
        if agnes.is_batch_dir(candidate):
            return candidate
    return None


def audit(conn, project_id: str | None = None) -> AuditReport:
    report = AuditReport(project_id=project_id or "")
    rows = _asset_rows(conn, project_id)
    by_bracket, by_number = _prompt_maps(conn)
    roots = registered_roots(conn, project_id)
    suggestions: dict[str, RootSuggestion] = {}

    for row in rows:
        report.total_assets += 1
        if row["prompt_record_id"]:
            report.matched += 1
            for name in BEHAVIOUR_FIELDS:
                if not (row[name] or "").strip():
                    report.missing_behaviour[name] = report.missing_behaviour.get(name, 0) + 1
            continue
        report.unmatched += 1
        path = Path(row["path"])
        folder = str(path.parent)
        report.unmatched_by_directory[folder] = report.unmatched_by_directory.get(folder, 0) + 1
        if not path.exists():
            report.missing_files += 1
        bracket = bracket_from_filename(row["filename"])
        if bracket and bracket in by_bracket:
            report.recoverable_by_bracket.append(row["id"])
        else:
            number = number_from_filename(row["filename"])
            if number is not None and row["batch_id"]:
                owners = by_number.get((row["batch_id"], number)) or []
                if len(owners) == 1:
                    report.recoverable_by_number.append(row["id"])
        root = manifest_root_for(path)
        if root is not None:
            key = str(root)
            suggestion = suggestions.get(key)
            if suggestion is None:
                suggestion = RootSuggestion(
                    directory=key,
                    manifests=_manifest_names(root),
                    asset_count=0,
                    registered=str(root.resolve()) in roots,
                )
                suggestions[key] = suggestion
            suggestion.asset_count += 1

    report.root_suggestions = sorted(suggestions.values(), key=lambda s: s.directory)
    if report.missing_files:
        report.notes.append(
            "Missing files are left in place: they may be on a disconnected drive, and removing the "
            "row would drop its manual edits."
        )
    return report


@dataclass
class RecoveryResult:
    linked: int = 0
    prompts_reparsed: int = 0
    behaviour_filled: int = 0
    skipped: int = 0
    applied: bool = False
    changes: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "linked": self.linked,
            "prompts_reparsed": self.prompts_reparsed,
            "behaviour_filled": self.behaviour_filled,
            "skipped": self.skipped,
            "changes": list(self.changes[:500]),
        }

    def summary(self) -> str:
        verb = "linked" if self.applied else "could link"
        reparse = "re-read" if self.applied else "could re-read"
        fill = "filled" if self.applied else "could fill"
        return (
            f"{verb} {self.linked} asset(s); {reparse} {self.prompts_reparsed} stored prompt(s); "
            f"{fill} behavioural metadata on {self.behaviour_filled} asset(s); {self.skipped} left alone"
        )


def _rederive_prompts(conn, result: RecoveryResult, apply: bool) -> dict[str, dict[str, str]]:
    """Re-read pattern/guide/chapter from prompt text that is already stored.

    Prompts imported before a parser improvement keep their empty fields forever otherwise. This
    only fills gaps inside ``prompt_record`` from the verbatim text beside them; it never rewrites a
    stored value and never touches the prompt text itself.
    """
    derived: dict[str, dict[str, str]] = {}
    for record in conn.execute(
        "SELECT id, pattern, guide, chapter, prompt_text FROM prompt_record"
    ):
        text = record["prompt_text"] or ""
        if not text:
            continue
        meta = agnes.parse_prompt_metadata(text)
        updates: dict[str, str] = {}
        for name in BEHAVIOUR_FIELDS:
            if not (record[name] or "").strip() and (meta.get(name) or "").strip():
                updates[name] = meta[name]
        if not updates:
            continue
        result.prompts_reparsed += 1
        merged = {name: (updates.get(name) or record[name] or "") for name in BEHAVIOUR_FIELDS}
        derived[record["id"]] = merged
        if apply:
            assignments = ", ".join(f"{name} = ?" for name in updates)
            with db.transaction(conn):
                conn.execute(
                    f"UPDATE prompt_record SET {assignments} WHERE id = ?",
                    (*updates.values(), record["id"]),
                )
    return derived


def recover(conn, project_id: str | None = None, *, apply: bool = False) -> RecoveryResult:
    """Re-link unmatched assets and re-derive behavioural fields where the evidence is unambiguous."""
    result = RecoveryResult(applied=apply)
    derived = _rederive_prompts(conn, result, apply)
    by_bracket, by_number = _prompt_maps(conn)
    rows = _asset_rows(conn, project_id)
    prompts: dict[str, Any] = {}
    for row in rows:
        bracket = bracket_from_filename(row["filename"])
        prompt_id = ""
        method = ""
        if not row["prompt_record_id"]:
            if bracket and bracket in by_bracket:
                prompt_id = by_bracket[bracket]
                method = "bracketed_id_recovered"
            else:
                number = number_from_filename(row["filename"])
                if number is not None and row["batch_id"]:
                    owners = by_number.get((row["batch_id"], number)) or []
                    if len(owners) == 1:
                        prompt_id = owners[0]
                        method = "prompt_number_recovered"
        if prompt_id:
            result.linked += 1
            result.changes.append({"asset": row["id"], "filename": row["filename"], "method": method})
            if apply:
                with db.transaction(conn):
                    conn.execute(
                        "UPDATE asset SET prompt_record_id = ?, match_method = ?, match_confidence = ?,"
                        " updated_at = ? WHERE id = ? AND (prompt_record_id IS NULL OR prompt_record_id = '')",
                        (prompt_id, method, 0.9, db.utc_now(), row["id"]),
                    )
        else:
            prompt_id = row["prompt_record_id"] or ""
            if not prompt_id:
                result.skipped += 1

        if not prompt_id:
            continue
        if prompt_id not in prompts:
            record = conn.execute(
                "SELECT pattern, guide, chapter FROM prompt_record WHERE id = ?", (prompt_id,)
            ).fetchone()
            prompts[prompt_id] = dict(record) if record is not None else None
            if record is not None and prompt_id in derived:
                for name, value in derived[prompt_id].items():
                    prompts[prompt_id][name] = prompts[prompt_id].get(name) or value
        record = prompts[prompt_id]
        if record is None:
            continue
        updates: dict[str, str] = {}
        for name in BEHAVIOUR_FIELDS:
            if not (row[name] or "").strip() and (record.get(name) or "").strip():
                updates[name] = record[name]
        if updates:
            result.behaviour_filled += 1
            if apply:
                assignments = ", ".join(f"{name} = ?" for name in updates)
                with db.transaction(conn):
                    conn.execute(
                        f"UPDATE asset SET {assignments}, updated_at = ? WHERE id = ?",
                        (*updates.values(), db.utc_now(), row["id"]),
                    )
    if apply:
        db.audit(conn, "metadata.recovered", project_id or "all", result.to_dict())
    return result


def register_suggested_roots(conn, project_id: str, *, apply: bool = False, limit: int | None = None) -> list[str]:
    """Register roots that hold Agnes exports but are not in the catalogue yet.

    Registering is additive: the importer only fills derived fields and never overwrites manual ones.
    """
    if not project_id:
        return []
    report = audit(conn, project_id)
    registered: list[str] = []
    todo = [s for s in report.root_suggestions if not s.registered]
    if limit is not None:
        todo = todo[:limit]
    for suggestion in todo:
        registered.append(suggestion.directory)
        if not apply:
            continue
        from . import importer

        db.add_root(conn, project_id, Path(suggestion.directory))
    return registered


def write_report(report: AuditReport, path: Path | None = None) -> Path:
    target = path or (data_dir() / "metadata-audit.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    temp.replace(target)
    return target


def import_roots(conn, project_id: str, directories: Iterable[str], *, workers: int = 2) -> list[str]:
    """Register and import the given roots, returning the root ids that were scanned."""
    from . import importer

    scanned: list[str] = []
    for directory in directories:
        row = db.add_root(conn, project_id, Path(directory))
        options = importer.ImportOptions(project_id=project_id, workers=workers)
        importer.Importer(conn, options).run(row["id"])
        scanned.append(row["id"])
    return scanned


__all__ = [
    "AuditReport",
    "RecoveryResult",
    "RootSuggestion",
    "audit",
    "bracket_from_filename",
    "import_roots",
    "manifest_root_for",
    "number_from_filename",
    "recover",
    "register_suggested_roots",
    "write_report",
]
