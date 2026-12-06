"""Reusable metadata mapping rules: filename patterns → asset metadata.

Each project stores its active ``filename_pattern`` as a project setting
(``metadata.filename_pattern``); creators register patterns under a name and projects
pick one. Two patterns ship built in:

- ``handbook`` — the BodySignal convention: ``NN-Pattern-Name--[BRUTAL|RECOVERY]-[Guide]``
  (also tolerates single dashes), e.g. ``04-Fear-Setting--BRUTAL-Guide-2`` or
  ``04 Fear Setting BRUTAL Guide 2``.
- ``generic`` — title from the stem, cleaned of separators; everything else untouched.

Rules never overwrite metadata a user already set: they fill only blank fields.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Callable

from . import db as _db


@dataclass(frozen=True)
class MappingRule:
    name: str
    label: str
    describe: str
    apply: Callable[[str], dict[str, str]]


def _clean_title(stem: str) -> str:
    text = re.sub(r"[_\-]+", " ", stem).strip()
    text = re.sub(r"\s+", " ", text)
    return text


def _apply_generic(filename: str) -> dict[str, str]:
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return {"title": _clean_title(stem)}


_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}


def _apply_handbook(filename: str) -> dict[str, str]:
    """Parse the BodySignal handbook filename convention into pattern/guide/chapter/kind."""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    text = stem.replace("--", " ").replace("__", " ")
    text = re.sub(r"[_\-]+", " ", text).strip()
    tokens = re.sub(r"\s+", " ", text).split(" ")
    out: dict[str, str] = {"title": _clean_title(stem)}
    if not tokens:
        return out
    idx = 0
    # Leading chapter number: "04 ..." or "Chapter 4 ...".
    if tokens and tokens[0].isdigit():
        out["chapter"] = tokens[0].lstrip("0") or "0"
        idx = 1
    elif len(tokens) >= 2 and tokens[0].lower() in ("chapter", "ch") and tokens[1].isdigit():
        out["chapter"] = tokens[1].lstrip("0") or "0"
        idx = 2
    rest = tokens[idx:]
    upper = [t.upper() for t in rest]
    kind = ""
    kind_at = -1
    for i, tok in enumerate(upper):
        if tok in ("BRUTAL", "RECOVERY"):
            kind, kind_at = tok, i
            break
    pattern_tokens = rest[:kind_at] if kind_at >= 0 else rest
    # Trailing "Guide N" belongs to the guide, not the pattern.
    guide = ""
    tail = list(pattern_tokens)
    if len(tail) >= 2 and tail[-2].lower() in ("guide", "gd"):
        guide = f"{tail[-2]} {tail[-1]}"
        tail = tail[:-2]
    elif tail and tail[-1].lower() in ("guide", "gd"):
        guide = tail[-1]
        tail = tail[:-1]
    elif kind_at >= 0 and kind_at + 1 < len(rest):
        after = rest[kind_at + 1:]
        if after and after[0].lower() in ("guide", "gd"):
            guide = " ".join(after[:2]) if len(after) >= 2 else after[0]
    pattern = " ".join(tail).strip()
    if pattern:
        out["pattern"] = pattern
    if guide:
        out["guide"] = guide
    if kind:
        out["kind"] = "BRUTAL" if kind == "BRUTAL" else "RECOVERY"
    return out


BUILTIN_RULES: dict[str, MappingRule] = {
    "handbook": MappingRule(
        name="handbook",
        label="Handbook filenames",
        describe="NN-Pattern--BRUTAL/RECOVERY-Guide-N (BodySignal convention)",
        apply=_apply_handbook,
    ),
    "generic": MappingRule(
        name="generic",
        label="Generic titles",
        describe="Title from filename; nothing else inferred",
        apply=_apply_generic,
    ),
}


def available_rules() -> list[MappingRule]:
    return list(BUILTIN_RULES.values())


def rule_for_project(conn: sqlite3.Connection, project_id: str) -> MappingRule:
    name = _db.get_project_setting(conn, project_id, "metadata.filename_pattern", "")
    if not name:
        template = conn.execute(
            "SELECT template FROM project WHERE id = ?", (project_id,)
        ).fetchone()
        template_name = str(template["template"]) if template and template["template"] else ""
        from . import projects as _projects

        info = _projects.TEMPLATES.get(template_name, {})
        name = str(info.get("metadata_rules", {}).get("filename_pattern", "generic"))
    return BUILTIN_RULES.get(name, BUILTIN_RULES["generic"])


def set_rule_for_project(conn: sqlite3.Connection, project_id: str, rule_name: str) -> None:
    if rule_name not in BUILTIN_RULES:
        raise ValueError(f"unknown mapping rule {rule_name!r}")
    _db.set_project_setting(conn, project_id, "metadata.filename_pattern", rule_name)


def apply_filename(
    conn: sqlite3.Connection,
    project_id: str,
    filename: str,
    *,
    fill_only_blank: bool = True,
    current: dict[str, str] | None = None,
) -> dict[str, str]:
    """Map a filename to metadata using the project's rule.

    Returns the effective metadata: ``current`` with blank fields filled from the rule,
    never overwriting a field that already has a value.
    """
    parsed = rule_for_project(conn, project_id).apply(filename)
    if not fill_only_blank or not current:
        return parsed
    merged = dict(current)
    for key, value in parsed.items():
        if value and not str(merged.get(key, "")).strip():
            merged[key] = value
    return merged
