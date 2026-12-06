"""Canonical identity resolution against the website's manuscript registry.

The website's handbooks (``content-import/pattern-handbooks``) are the authority for what a
pattern, handbook and chapter *are*. The studio's catalogue predates that authority: it holds
folder abbreviations (``mar``, ``perf``…), display names (``The Persimmon``-style capitalisation)
and, for 365 early clips, no classification columns at all.

This module never guesses. It does four things:

``registry``    read the manuscripts (or a JSON snapshot of them) into a deterministic model.
``resolve``     map one clip's evidence — stored columns, then filename — to a canonical pattern
                and guide, and say precisely why it could or could not.
``propose``     offer *candidate* aliases for codes the registry does not know, with the evidence
                and the alternatives. Proposals are inert: only a human-confirmed alias resolves.
``report``      summarise every unresolved identity so the gaps are visible, not silently dropped.

Chapter numbers are never shifted. When the catalogue says chapter 7 and the manuscript stops at
6, that is reported as ``unknown-chapter``; deciding whether the studio's numbering is off is an
editorial call, not a normalisation rule.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import db, r2
from .paths import data_dir

#: Studio handbook id -> the website's ``contentType``.
CONTENT_TYPES = {"brutal": "brutal-guide", "recovery": "recovery-guide"}
HANDBOOKS = tuple(CONTENT_TYPES)

REGISTRY_KEY = "identity.registry"
ALIASES_KEY = "identity.aliases"

#: Buckets for the classification views. A clip is in exactly one.
BUCKET_LABELS = {
    "resolved": "Confidently resolved",
    "review": "Potential match — needs review",
    "unknown": "No identity",
}


def normalise_pattern(value: object) -> str:
    """The website's own normalisation: lower-case, spaces to hyphens, one leading article off."""
    text = re.sub(r"\s+", "-", str(value or "").strip().lower())
    if text.startswith("the-"):
        text = text[4:]
    return text


def content_type(handbook: str) -> str:
    return CONTENT_TYPES.get(str(handbook or "").strip().lower(), "")


def handbook_from_content_type(value: object) -> str:
    cleaned = str(value or "").strip().lower()
    for handbook, name in CONTENT_TYPES.items():
        if cleaned == name:
            return handbook
    return ""


# ---------------------------------------------------------------------- registry model
@dataclass(frozen=True)
class HandbookRef:
    guide_id: str
    slug: str
    content_type: str
    pattern_ids: tuple[str, ...]
    chapters: tuple[int, ...]
    title: str = ""
    version: int = 1
    content_status: str = ""
    #: Chapter number -> the manuscript's own heading (``The Preemptive Strike``). Kept so a
    #: reviewer can compare the catalogue's chapter number against the real source text.
    chapter_titles: Mapping[int, str] = field(default_factory=dict)
    #: ``##`` headings that are not numbered chapters (an epilogue, a preface).
    extra_headings: tuple[str, ...] = ()

    @property
    def handbook(self) -> str:
        return handbook_from_content_type(self.content_type)

    @property
    def patterns(self) -> tuple[str, ...]:
        return tuple(normalise_pattern(name) for name in self.pattern_ids if name.strip())

    @property
    def headings(self) -> tuple[dict[str, Any], ...]:
        """Every manuscript heading in document order, numbered or not."""
        items = [
            {"chapter": number, "title": self.chapter_titles.get(number, "")}
            for number in self.chapters
        ]
        items.extend({"chapter": None, "title": text} for text in self.extra_headings)
        return tuple(items)

    def chapter_title(self, chapter: int) -> str:
        return str(self.chapter_titles.get(int(chapter), ""))

    def to_dict(self) -> dict[str, Any]:
        return {
            "guide_id": self.guide_id,
            "slug": self.slug,
            "content_type": self.content_type,
            "pattern_ids": list(self.pattern_ids),
            "chapters": list(self.chapters),
            "title": self.title,
            "version": self.version,
            "content_status": self.content_status,
            "chapter_titles": {str(number): title for number, title in self.chapter_titles.items()},
            "extra_headings": list(self.extra_headings),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "HandbookRef":
        titles = payload.get("chapter_titles") or {}
        return cls(
            guide_id=str(payload.get("guide_id") or ""),
            slug=str(payload.get("slug") or ""),
            content_type=str(payload.get("content_type") or ""),
            pattern_ids=tuple(str(p) for p in payload.get("pattern_ids") or ()),
            chapters=tuple(int(c) for c in payload.get("chapters") or ()),
            title=str(payload.get("title") or ""),
            version=int(payload.get("version") or 1),
            content_status=str(payload.get("content_status") or ""),
            chapter_titles={int(number): str(text) for number, text in dict(titles).items()},
            extra_headings=tuple(str(text) for text in payload.get("extra_headings") or ()),
        )


@dataclass
class Registry:
    """Every handbook the website publishes, plus the editions it superseded."""

    handbooks: tuple[HandbookRef, ...] = ()
    source: str = ""
    loaded_at: str = ""
    #: guide id -> editions that were folded away (lower ``version``), kept for the report.
    superseded: tuple[HandbookRef, ...] = ()

    # -- construction
    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Registry":
        return cls(
            handbooks=tuple(HandbookRef.from_dict(item) for item in payload.get("handbooks") or ()),
            source=str(payload.get("source") or ""),
            loaded_at=str(payload.get("loaded_at") or ""),
            superseded=tuple(HandbookRef.from_dict(item) for item in payload.get("superseded") or ()),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "loaded_at": self.loaded_at,
            "handbooks": [ref.to_dict() for ref in self.handbooks],
            "superseded": [ref.to_dict() for ref in self.superseded],
        }

    # -- queries
    @property
    def patterns(self) -> dict[str, tuple[HandbookRef, ...]]:
        found: dict[str, list[HandbookRef]] = {}
        for ref in self.handbooks:
            for name in ref.patterns:
                bucket = found.setdefault(name, [])
                if ref not in bucket:
                    bucket.append(ref)
        return {name: tuple(refs) for name, refs in found.items()}

    def has_pattern(self, pattern_id: str) -> bool:
        return normalise_pattern(pattern_id) in self.patterns

    def candidates(self, pattern_id: str, handbook: str) -> tuple[HandbookRef, ...]:
        wanted = content_type(handbook)
        name = normalise_pattern(pattern_id)
        return tuple(
            ref for ref in self.handbooks if ref.content_type == wanted and name in ref.patterns
        )

    def resolve_guide(self, pattern_id: str, handbook: str) -> tuple[HandbookRef | None, str]:
        """One guide per (pattern, handbook), or a reason it cannot be decided.

        The registry may hold several editions that share a guide id (the martyr brutal guide has
        v1 and v2). :func:`load_registry` folds those to the highest version, so a remaining
        multiple means genuinely different handbooks claiming the same pattern — ambiguous, and
        never silently picked.
        """
        matches = self.candidates(pattern_id, handbook)
        if len(matches) == 1:
            return matches[0], ""
        if not matches:
            return None, "no-handbook"
        return None, f"{len(matches)} handbooks claim {normalise_pattern(pattern_id)} as a {handbook} guide"

    def chapters(self, pattern_id: str, handbook: str) -> tuple[int, ...]:
        ref, _reason = self.resolve_guide(pattern_id, handbook)
        if ref is None:
            matches = self.candidates(pattern_id, handbook)
            return tuple(sorted({chapter for item in matches for chapter in item.chapters}))
        return ref.chapters

    def patterns_for(self, code: str) -> tuple[str, ...]:
        """Canonical pattern ids that start with (or are prefixed by) a raw code."""
        wanted = normalise_pattern(code)
        if not wanted:
            return ()
        hits = []
        for name in self.patterns:
            if name.startswith(wanted) or wanted.startswith(name):
                hits.append(name)
        return tuple(sorted(hits))


_FRONTMATTER_LINE = re.compile(r"^([A-Za-z][A-Za-z0-9]*):\s*(.*)$")
_CHAPTER_HEADING = re.compile(r"^##\s*chapter\s+(\d+)\b(.*)$", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^##\s+(.+?)\s*$")
#: The website appends an editorial marker such as ``[epistemic:satirical-interpretation]``
#: to the heading; it is metadata, not part of the chapter title.
_HEADING_MARKER = re.compile(r"\s*\[[^\]]*\]\s*$")
_HEADING_SEPARATOR = re.compile(r"^\s*[:\-–—.]\s*")


def _heading_title(remainder: str) -> str:
    text = _HEADING_SEPARATOR.sub("", remainder or "").strip()
    return _HEADING_MARKER.sub("", text).strip()


def _frontmatter(text: str) -> dict[str, str]:
    end = text.find("\n---", 3)
    head = text[:end] if end != -1 else text[:4000]
    out: dict[str, str] = {}
    for line in head.split("\n"):
        match = _FRONTMATTER_LINE.match(line)
        if match and match.group(1):
            out[match.group(1)] = (match.group(2) or "").strip()
    return out


def parse_manuscript(text: str, slug: str) -> HandbookRef | None:
    head = _frontmatter(text)
    guide_id = head.get("id", "")
    ctype = head.get("contentType", "")
    if not guide_id or handbook_from_content_type(ctype) == "":
        return None
    titles: dict[int, str] = {}
    extra: list[str] = []
    for line in text.split("\n"):
        chapter = _CHAPTER_HEADING.match(line)
        if chapter:
            titles[int(chapter.group(1))] = _heading_title(chapter.group(2))
            continue
        heading = _ANY_HEADING.match(line)
        if heading:
            title = _heading_title(heading.group(1))
            if title:
                extra.append(title)
    try:
        version = int(head.get("version") or 1)
    except ValueError:
        version = 1
    return HandbookRef(
        guide_id=guide_id,
        slug=slug,
        content_type=ctype,
        pattern_ids=tuple(
            value.strip() for value in head.get("patternIds", "").split(",") if value.strip()
        ),
        chapters=tuple(sorted(titles)),
        title=head.get("title", ""),
        version=version,
        content_status=head.get("contentStatus", ""),
        chapter_titles=titles,
        extra_headings=tuple(extra),
    )


def load_registry(source: Path | str) -> Registry:
    """Read a handbook directory (the website's manuscripts) or a JSON snapshot.

    A directory read honours ``editorial-status.json``: the file the editorial ledger names for a
    guide id is the served edition, whatever its version number or filename order. A snapshot
    exported by the website's own registry is preferred, because it also carries the edition
    declaration (``handbookEditions.ts``), which a directory read cannot see.
    """
    path = Path(source).expanduser()
    if path.is_dir():
        refs: list[HandbookRef] = []
        for manuscript in sorted(path.glob("*.md")):
            ref = parse_manuscript(manuscript.read_text(encoding="utf-8"), manuscript.stem)
            if ref is not None:
                refs.append(ref)
        return _fold_editions(refs, source=str(path), ledger=_editorial_ledger(path))
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("a registry snapshot must be a JSON object")
    registry = Registry.from_dict(payload)
    registry.source = registry.source or str(path)
    return registry


def _editorial_ledger(directory: Path) -> dict[str, str]:
    ledger_path = directory / "editorial-status.json"
    if not ledger_path.exists():
        return {}
    try:
        payload = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    entries = payload.get("entries") if isinstance(payload, dict) else None
    ledger: dict[str, str] = {}
    for entry in entries or ():
        if isinstance(entry, dict) and entry.get("guideId"):
            ledger[str(entry["guideId"])] = str(entry.get("sourceFile") or "")
    return ledger


def _fold_editions(
    refs: Iterable[HandbookRef], *, source: str, ledger: Mapping[str, str] | None = None
) -> Registry:
    """One entry per guide id: the editorial ledger's source wins, then the highest version."""
    ledger = ledger or {}
    by_id: dict[str, list[HandbookRef]] = {}
    for ref in refs:
        by_id.setdefault(ref.guide_id, []).append(ref)
    current: list[HandbookRef] = []
    superseded: list[HandbookRef] = []
    for guide_id, editions in by_id.items():
        wanted = ledger.get(guide_id, "")
        chosen = next(
            (ref for ref in editions if wanted and f"{ref.slug}.md" == wanted), None
        )
        if chosen is None:
            chosen = sorted(editions, key=lambda ref: (ref.version, ref.slug))[-1]
        current.append(chosen)
        superseded.extend(ref for ref in editions if ref is not chosen)
    return Registry(
        handbooks=tuple(sorted(current, key=lambda ref: (ref.content_type, ref.guide_id))),
        source=source,
        loaded_at=db.utc_now(),
        superseded=tuple(sorted(superseded, key=lambda ref: (ref.guide_id, ref.version))),
    )


# ---------------------------------------------------------------------- stored registry
def stored_registry(conn) -> Registry | None:
    row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (REGISTRY_KEY,)).fetchone()
    if not row or not row["value"]:
        return None
    try:
        payload = json.loads(row["value"])
    except json.JSONDecodeError:
        return None
    return Registry.from_dict(payload) if isinstance(payload, dict) else None


def store_registry(conn, registry: Registry) -> None:
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO app_setting (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (REGISTRY_KEY, json.dumps(registry.to_dict(), ensure_ascii=False)),
        )
        db.audit(
            conn,
            "identity.registry",
            registry.source,
            {"handbooks": len(registry.handbooks), "superseded": len(registry.superseded)},
        )


# ---------------------------------------------------------------------- verified aliases
@dataclass
class Proposal:
    code: str
    candidates: tuple[str, ...]
    evidence: str
    confidence: float
    status: str  # "candidate" | "ambiguous" | "unresolved"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "candidates": list(self.candidates),
            "evidence": self.evidence,
            "confidence": self.confidence,
            "status": self.status,
        }


def aliases(conn) -> dict[str, dict[str, Any]]:
    row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (ALIASES_KEY,)).fetchone()
    if not row or not row["value"]:
        return {}
    try:
        payload = json.loads(row["value"])
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def confirmed_alias(conn, code: str) -> str:
    entry = aliases(conn).get(normalise_pattern(code))
    return str((entry or {}).get("pattern_id") or "")


def propose(registry: Registry, code: str) -> Proposal:
    """Candidate canonical patterns for a raw code, with the reason for each guess.

    A prefix relationship is weak evidence, so a unique candidate is still only a *proposal*
    (confidence 0.5) until a human confirms it. Two or more candidates make it ambiguous.
    """
    cleaned = normalise_pattern(code)
    candidates = registry.patterns_for(cleaned)
    if not candidates:
        return Proposal(cleaned, (), "no canonical pattern starts with this code", 0.0, "unresolved")
    if len(candidates) > 1:
        return Proposal(
            cleaned,
            candidates,
            f"{len(candidates)} canonical patterns begin with this code: {', '.join(candidates)}",
            0.0,
            "ambiguous",
        )
    return Proposal(
        cleaned,
        candidates,
        f"the only canonical pattern beginning with '{cleaned}' is '{candidates[0]}'",
        0.5,
        "candidate",
    )


def confirm_alias(conn, registry: Registry, code: str, pattern_id: str, evidence: str) -> dict[str, Any]:
    """Record a human-verified alias. Refuses unknown patterns and evidence-free guesses."""
    cleaned = normalise_pattern(code)
    canonical = normalise_pattern(pattern_id)
    if not cleaned:
        raise ValueError("an alias needs a non-empty code")
    if not evidence or not evidence.strip():
        raise ValueError("an alias needs evidence (where the mapping was confirmed)")
    if not registry.has_pattern(canonical):
        raise ValueError(f"the registry has no pattern {canonical!r}")
    stored = aliases(conn)
    entry = {
        "pattern_id": canonical,
        "evidence": evidence.strip(),
        "confirmed_at": db.utc_now(),
    }
    stored[cleaned] = entry
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO app_setting (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (ALIASES_KEY, json.dumps(stored, ensure_ascii=False, sort_keys=True)),
        )
        db.audit(conn, "identity.alias", cleaned, entry)
    return entry


def revoke_alias(conn, code: str) -> bool:
    stored = aliases(conn)
    cleaned = normalise_pattern(code)
    if cleaned not in stored:
        return False
    stored.pop(cleaned)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO app_setting (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (ALIASES_KEY, json.dumps(stored, ensure_ascii=False, sort_keys=True)),
        )
        db.audit(conn, "identity.alias.revoked", cleaned)
    return True


# ---------------------------------------------------------------------- one clip
@dataclass
class ClipIdentity:
    asset_id: str = ""
    filename: str = ""
    path: str = ""
    raw_pattern: str = ""
    handbook: str = ""
    chapter: int | None = None
    version: int | None = None
    pattern_id: str = ""
    guide_id: str = ""
    status: str = "unidentified"
    method: str = ""
    confidence: float = 0.0
    reason: str = ""
    bucket: str = "unknown"
    manuscript_chapters: tuple[int, ...] = ()
    proposals: list[Proposal] = field(default_factory=list)
    #: The human decision this clip's classification came from, if any (never an approval).
    decision: dict[str, Any] | None = None
    decided_action: str = ""

    @property
    def resolved(self) -> bool:
        return self.status == "resolved"

    @property
    def status_label(self) -> str:
        return {
            "resolved": "Resolved",
            "unknown-pattern": "Unknown pattern",
            "unknown-chapter": "Chapter not in the manuscript",
            "unknown-handbook": "No brutal/recovery code in the filename",
            "ambiguous-handbook": "Several handbooks claim this pattern",
            "unidentified": "Cannot be placed",
            "unrelated": "Not handbook footage",
            "deferred": "Unresolved — deferred by a reviewer",
            "suggestion-rejected": "Suggestion rejected — still unresolved",
        }.get(self.status, self.status)

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "filename": self.filename,
            "path": self.path,
            "raw_pattern": self.raw_pattern,
            "handbook": self.handbook,
            "chapter": self.chapter,
            "version": self.version,
            "pattern_id": self.pattern_id,
            "guide_id": self.guide_id,
            "status": self.status,
            "method": self.method,
            "confidence": self.confidence,
            "reason": self.reason,
            "bucket": self.bucket,
            "manuscript_chapters": list(self.manuscript_chapters),
            "proposals": [item.to_dict() for item in self.proposals],
            "decision": self.decision,
            "decided_action": self.decided_action,
        }


def classify_clip(row: Mapping[str, Any], registry: Registry, alias_map: Mapping[str, Any] | None = None) -> ClipIdentity:
    """Resolve one catalogue row. Stored classification wins over the filename; both are kept."""
    alias_map = alias_map or {}
    def field(name: str) -> str:
        try:
            return str(row[name] or "")
        except (KeyError, IndexError, TypeError):
            return ""

    filename = str(field("filename") or Path(field("path")).name)
    ref = r2.parse_handbook_filename(filename)
    # ``parse_handbook_filename`` only accepts the b/r handbook codes. Some early clips use
    # ``bsNN``/``rsNN``; read the pattern and chapter from them without inventing a handbook.
    loose = None if ref is not None else _loose_identity(filename)
    stored_pattern = field("pattern").strip()
    stored_handbook = _handbook(field("guide"))
    stored_chapter = _chapter(field("chapter"))

    raw_pattern = stored_pattern or (ref.pattern_slug if ref else (loose[0] if loose else ""))
    handbook = stored_handbook or (ref.handbook if ref else "")
    chapter = stored_chapter if stored_chapter is not None else (
        ref.chapter if ref else (loose[2] if loose else None)
    )
    version = ref.version if ref else (loose[3] if loose else None)

    identity = ClipIdentity(
        asset_id=field("id"),
        filename=filename,
        path=field("path"),
        raw_pattern=raw_pattern,
        handbook=handbook,
        chapter=chapter,
        version=version,
    )

    if not raw_pattern:
        identity.status = "unidentified"
        identity.reason = "no classification metadata and no pattern in the filename"
        return identity
    if chapter is None:
        identity.status = "unidentified"
        identity.reason = "the chapter number could not be determined"
        return identity

    code = normalise_pattern(raw_pattern)
    resolved_by = ""
    if code in registry.patterns:
        identity.pattern_id, resolved_by, identity.confidence = code, "canonical", 1.0
    else:
        alias = str((alias_map.get(code) or {}).get("pattern_id") or "")
        if alias and registry.has_pattern(alias):
            identity.pattern_id, resolved_by, identity.confidence = normalise_pattern(alias), "alias", 1.0
        else:
            proposal = propose(registry, code)
            identity.proposals = [proposal]
            identity.status = "unknown-pattern"
            identity.reason = (
                f"'{raw_pattern}' is not a canonical pattern id. {proposal.evidence}. "
                "Confirm an alias before this clip can be assigned or imported."
            )
            identity.bucket = "review" if proposal.status == "candidate" else "unknown"
            return identity

    if not handbook:
        identity.status = "unknown-handbook"
        identity.reason = (
            "the pattern resolves, but the filename's handbook code is neither 'b' (brutal) nor "
            "'r' (recovery), so this clip cannot be placed in a handbook without a human decision."
        )
        identity.bucket = "review"
        return identity

    ref_guide, reason = registry.resolve_guide(identity.pattern_id, handbook)
    if ref_guide is None:
        identity.status = "ambiguous-handbook" if reason else "unidentified"
        identity.reason = reason or "no handbook for this pattern"
        identity.bucket = "review"
        return identity
    identity.guide_id = ref_guide.guide_id
    identity.manuscript_chapters = ref_guide.chapters
    if chapter not in ref_guide.chapters:
        identity.status = "unknown-chapter"
        identity.reason = (
            f"{ref_guide.guide_id} has chapters {_ranges(ref_guide.chapters)}; "
            f"the catalogue says chapter {chapter}. Chapter numbers are never shifted automatically."
        )
        identity.bucket = "review"
        return identity

    stored_complete = bool(stored_pattern and stored_handbook and stored_chapter is not None)
    if resolved_by == "alias":
        identity.method = "alias"
    elif stored_complete:
        identity.method = "stored+filename" if ref is not None else "stored"
    elif ref is not None:
        identity.method = "filename"
    else:
        identity.method = "stored"
    identity.status = "resolved"
    identity.confidence = 1.0 if identity.method != "filename" else 0.8
    identity.reason = (
        "stored classification" if identity.method.startswith("stored")
        else "alias confirmed against the registry" if identity.method == "alias"
        else "pattern, handbook and chapter read from the filename; confirm by watching it"
    )
    identity.bucket = "resolved"
    return identity


#: ``hypervigilant-one-bs01-v02.mp4`` → ("hypervigilant-one", "bs", 1, 2)
_LOOSE_CLIP = re.compile(r"-(?P<code>[a-z]{1,3})(?P<chapter>\d{1,3})(?:-v(?P<version>\d+))?$", re.IGNORECASE)


def _loose_identity(filename: str) -> tuple[str, str, int, int | None] | None:
    """Pattern / chapter from a filename whose handbook code the strict parser rejects."""
    stem = Path(filename).stem
    stem = stem.split("__")[-1]
    match = _LOOSE_CLIP.search(stem)
    if not match:
        return None
    pattern = stem[: match.start()].strip("-_ ")
    if not pattern:
        return None
    version = int(match.group("version")) if match.group("version") else None
    return pattern, match.group("code").lower(), int(match.group("chapter")), version


def _handbook(value: str) -> str:
    cleaned = (value or "").strip().lower()
    if "brut" in cleaned or "satir" in cleaned:
        return "brutal"
    if "recov" in cleaned:
        return "recovery"
    return ""


def _chapter(value: str) -> int | None:
    match = re.search(r"\bch(?:apter)?\.?\s*(\d{1,3})\b", value or "", re.IGNORECASE)
    match = match or re.search(r"(\d{1,3})", value or "")
    try:
        number = int(match.group(1)) if match else None
    except ValueError:
        return None
    return number if number and number >= 1 else None


def _ranges(chapters: Iterable[int]) -> str:
    ordered = sorted(chapters)
    if not ordered:
        return "none"
    return ", ".join(str(value) for value in ordered) if len(ordered) <= 12 else f"{ordered[0]}–{ordered[-1]}"


# ---------------------------------------------------------------------- human decisions
#: The only conclusions a person may record. None of them approves a chapter, selects a
#: candidate, or marks playback verified: those stay separate actions on the Coverage page.
DECISION_ACTIONS = ("confirm", "select", "reject", "leave", "unrelated")
DECISION_SUBJECTS = ("asset", "code")

DECISION_LABELS = {
    "confirm": "Confirmed the suggested identity",
    "select": "Chose a different canonical identity",
    "reject": "Rejected the suggestion",
    "leave": "Left unresolved for now",
    "unrelated": "Marked as not handbook footage",
}


def _project_exists(conn, project_id: str) -> None:
    row = conn.execute("SELECT 1 FROM project WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise ValueError("unknown project")


def record_decision(
    conn,
    project_id: str,
    *,
    subject_kind: str,
    subject_id: str,
    action: str,
    pattern_id: str = "",
    handbook: str = "",
    chapter: int | None = None,
    evidence: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Append one human identity decision. History is never rewritten or deleted.

    ``subject_kind`` is ``asset`` (one clip, by asset id) or ``code`` (every clip whose filename
    carries a raw pattern code, e.g. ``mar``). The newest decision for a subject governs; older
    rows stay for audit. A decision cannot approve a chapter — that is a separate table.
    """
    _project_exists(conn, project_id)
    kind = str(subject_kind or "").strip().lower()
    if kind not in DECISION_SUBJECTS:
        raise ValueError("subject_kind must be 'asset' or 'code'")
    subject = str(subject_id or "").strip()
    if not subject:
        raise ValueError("a decision needs a subject")
    choice = str(action or "").strip().lower()
    if choice not in DECISION_ACTIONS:
        raise ValueError(f"unknown decision action {action!r}")
    hb = str(handbook or "").strip().lower()
    if hb and hb not in HANDBOOKS:
        raise ValueError("handbook must be 'brutal' or 'recovery'")
    pattern = normalise_pattern(pattern_id) if str(pattern_id or "").strip() else ""
    number = int(chapter) if chapter not in (None, "") else None
    if number is not None and number < 1:
        raise ValueError("chapter must be a positive number")
    if choice == "unrelated" and (pattern or hb or number is not None):
        raise ValueError("an unrelated decision cannot also claim a pattern, handbook or chapter")
    if choice in ("confirm", "select") and not (pattern or hb or number is not None):
        raise ValueError("a confirmed identity needs a pattern, handbook or chapter")
    if choice in ("reject", "leave") and (pattern or hb or number is not None):
        raise ValueError(f"{choice!r} records no target identity; use 'select' to choose one")
    row = {
        "id": db.new_id(),
        "project_id": project_id,
        "subject_kind": kind,
        "subject_id": subject if kind == "asset" else normalise_pattern(subject),
        "action": choice,
        "pattern_id": pattern,
        "handbook": hb,
        "chapter": number,
        "evidence": str(evidence or "").strip(),
        "note": str(note or "").strip(),
        "created_at": db.utc_now(),
    }
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO identity_decision (id, project_id, subject_kind, subject_id, action,"
            " pattern_id, handbook, chapter, evidence, note, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"], project_id, kind, row["subject_id"], choice, pattern, hb,
                number, row["evidence"], row["note"], row["created_at"],
            ),
        )
        db.audit(
            conn,
            "identity.decision",
            f"{kind}:{row['subject_id']}",
            {key: row[key] for key in ("action", "pattern_id", "handbook", "chapter", "note")},
        )
    return row


def decisions(conn, project_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    """The governing decision per subject: newest row wins, older rows remain in the table."""
    rows = conn.execute(
        "SELECT * FROM identity_decision WHERE project_id = ? ORDER BY created_at, rowid",
        (project_id,),
    ).fetchall()
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        out[(str(row["subject_kind"]), str(row["subject_id"]))] = dict(row)
    return out


def decision_history(
    conn, project_id: str, *, subject_kind: str = "", subject_id: str = "", limit: int = 200
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM identity_decision WHERE project_id = ?"
    params: list[Any] = [project_id]
    if subject_kind:
        sql += " AND subject_kind = ?"
        params.append(subject_kind)
    if subject_id:
        sql += " AND subject_id = ?"
        params.append(subject_id)
    sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
    params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def clip_decision(
    deciding: Mapping[tuple[str, str], dict[str, Any]], clip: ClipIdentity, *, raw_pattern: str = ""
) -> dict[str, Any] | None:
    """A clip's own decision wins; else the decision recorded for its raw pattern code."""
    own = deciding.get(("asset", clip.asset_id)) if clip.asset_id else None
    if own:
        return {**own, "inherited": False}
    code = normalise_pattern(raw_pattern or clip.raw_pattern)
    shared = deciding.get(("code", code)) if code else None
    return {**shared, "inherited": True} if shared else None


def apply_decision(
    clip: ClipIdentity, registry: Registry, decision: Mapping[str, Any] | None
) -> ClipIdentity:
    """Re-classify one clip through a recorded decision, without approving anything.

    ``confirm``/``select`` merge the decided target with whatever evidence the filename already
    carried, so a reviewer may fix only the pattern first and the handbook later. The result is
    still just a candidate for a chapter: resolution is not selection and never approval.
    """
    if not decision:
        return clip
    action = str(decision.get("action") or "")
    out = replace(clip, decision=dict(decision), decided_action=action)
    out.bucket = "review"
    note = str(decision.get("note") or "").strip()
    evidence = str(decision.get("evidence") or "").strip()
    suffix = f" Note: {note}" if note else ""
    if action == "unrelated":
        out.status = "unrelated"
        out.bucket = "unrelated"
        out.proposals = []
        out.reason = (
            "Marked in identity review as not handbook footage. It cannot be assigned to a "
            f"chapter or exported.{suffix}"
        )
        return out
    if action == "reject":
        out.status = "suggestion-rejected"
        out.reason = (
            "A reviewer rejected the suggested identity, so this clip stays unresolved."
            f"{suffix}"
        )
        return out
    if action == "leave":
        out.status = "deferred"
        out.reason = f"Left unresolved for now by a reviewer.{suffix}"
        return out

    pattern = str(decision.get("pattern_id") or "") or clip.pattern_id
    if pattern and not registry.has_pattern(pattern):
        pattern = ""
    handbook = str(decision.get("handbook") or "") or clip.handbook
    chapter = decision.get("chapter")
    chapter = int(chapter) if chapter not in (None, "") else clip.chapter
    if not pattern:
        out.status = "unknown-pattern"
        out.reason = (
            "No canonical pattern has been chosen for this clip yet, so it remains unresolved."
            f"{suffix}"
        )
        return out
    out.pattern_id = pattern
    if not handbook:
        out.status = "unknown-handbook"
        out.reason = (
            "The pattern is confirmed, but the handbook (brutal or recovery) has not been chosen. "
            f"Pick one before this clip can enter the chapter matrix.{suffix}"
        )
        return out
    guide, why = registry.resolve_guide(pattern, handbook)
    if guide is None:
        out.status = "ambiguous-handbook"
        out.reason = why or "no handbook for this pattern"
        return out
    out.guide_id = guide.guide_id
    out.manuscript_chapters = guide.chapters
    if chapter is None:
        out.status = "unidentified"
        out.reason = f"The chapter number could not be determined.{suffix}"
        return out
    out.chapter = chapter
    if chapter not in guide.chapters:
        out.status = "unknown-chapter"
        out.reason = (
            f"{guide.title or guide.guide_id} has chapters {_ranges(guide.chapters)}; "
            f"the decision says chapter {chapter}. Chapter numbers are never shifted automatically."
        )
        return out
    out.status = "resolved"
    out.method = "human-identity"
    out.confidence = 1.0
    out.bucket = "resolved"
    out.proposals = []
    heading = guide.chapter_title(chapter)
    out.reason = (
        f"Identity confirmed by a person: {pattern} · {handbook} · chapter {chapter}"
        + (f" — {heading}" if heading else "")
        + ". Selecting and approving the chapter video are still separate steps."
        + (f" Evidence: {evidence}" if evidence else "")
        + suffix
    )
    return out


def asset_overrides(conn, project_id: str) -> dict[str, dict[str, Any]]:
    """Confirmed identities by asset id, for the chapter matrix.

    Only a decision carrying pattern, handbook *and* chapter can place a clip in a chapter. An
    ``unrelated`` decision is returned as a tombstone so the matrix never offers that clip.
    """
    out: dict[str, dict[str, Any]] = {}
    for (_kind, asset_id), row in decisions(conn, project_id).items():
        if _kind != "asset":
            continue
        action = str(row.get("action") or "")
        if action == "unrelated":
            out[asset_id] = {"status": "unrelated", "decision_id": row.get("id")}
            continue
        if action not in ("confirm", "select"):
            continue
        pattern = str(row.get("pattern_id") or "")
        handbook = str(row.get("handbook") or "")
        chapter = row.get("chapter")
        if pattern and handbook and chapter not in (None, ""):
            out[asset_id] = {
                "status": "identity",
                "pattern": pattern,
                "handbook": handbook,
                "chapter": int(chapter),
                "decision_id": row.get("id"),
            }
    return out


# ---------------------------------------------------------------------- whole catalogue
def classify_clips(
    conn,
    project_id: str,
    registry: Registry | None = None,
    *,
    deciding: Mapping[tuple[str, str], dict[str, Any]] | None = None,
    alias_override: Mapping[str, Any] | None = None,
) -> list[ClipIdentity]:
    """Every clip in the project, resolved or not. Nothing is dropped.

    Recorded human decisions are applied on top of the evidence. Passing an empty ``deciding``
    map *and* ``alias_override={}`` gives the pre-decision baseline, which is what the report
    uses to show progress (confirmed aliases are decisions too).
    """
    registry = registry or stored_registry(conn)
    if registry is None:
        registry = Registry()
    alias_map = aliases(conn) if alias_override is None else alias_override
    deciding = decisions(conn, project_id) if deciding is None else deciding
    rows = conn.execute(
        "SELECT id, path, filename, pattern, guide, chapter FROM asset WHERE project_id = ?"
        " ORDER BY filename COLLATE NOCASE",
        (project_id,),
    ).fetchall()
    out: list[ClipIdentity] = []
    for row in rows:
        clip = classify_clip(row, registry, alias_map)
        out.append(apply_decision(clip, registry, clip_decision(deciding, clip)))
    return out


def classification_summary(conn, project_id: str, registry: Registry | None = None) -> dict[str, Any]:
    statuses = classify_clips(conn, project_id, registry)
    buckets = {name: 0 for name in BUCKET_LABELS}
    counts: dict[str, int] = {}
    for clip in statuses:
        buckets[clip.bucket] = buckets.get(clip.bucket, 0) + 1
        counts[clip.status] = counts.get(clip.status, 0) + 1
    return {
        "registry": bool((registry or stored_registry(conn))),
        "clips": len(statuses),
        "buckets": buckets,
        "statuses": dict(sorted(counts.items())),
    }


def review_report(
    conn,
    project_id: str,
    registry: Registry | None = None,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """The review report: every unresolved identity, grouped, with evidence and confidence."""
    registry = registry or stored_registry(conn) or Registry()
    alias_map = aliases(conn)
    statuses = classify_clips(conn, project_id, registry)

    unknown_patterns: dict[str, dict[str, Any]] = {}
    unknown_chapters: dict[tuple[str, str, int], dict[str, Any]] = {}
    unknown_handbooks: dict[str, dict[str, Any]] = {}
    ambiguous: list[dict[str, Any]] = []
    unidentified: list[dict[str, Any]] = []

    for clip in statuses:
        if clip.status == "unknown-pattern":
            proposal = clip.proposals[0]
            entry = unknown_patterns.setdefault(
                proposal.code,
                {
                    "original_identity": clip.raw_pattern,
                    "code": proposal.code,
                    "clips": 0,
                    "folders": set(),
                    "sample_filenames": [],
                    "proposed": [],
                },
            )
            entry["clips"] += 1
            entry["folders"].add(str(Path(clip.path).parent.name))
            if len(entry["sample_filenames"]) < 5:
                entry["sample_filenames"].append(clip.filename)
            if not entry["proposed"]:
                for candidate in proposal.candidates:
                    brutal, _ = registry.resolve_guide(candidate, "brutal")
                    recovery, _ = registry.resolve_guide(candidate, "recovery")
                    entry["proposed"].append(
                        {
                            "pattern_id": candidate,
                            "guides": [ref.guide_id for ref in (brutal, recovery) if ref is not None],
                            "chapters": {
                                "brutal": list(registry.chapters(candidate, "brutal")),
                                "recovery": list(registry.chapters(candidate, "recovery")),
                            },
                        }
                    )
                entry["status"] = proposal.status
                entry["confidence"] = proposal.confidence
                entry["evidence"] = proposal.evidence
        elif clip.status == "unknown-chapter":
            key = (clip.guide_id, clip.handbook, int(clip.chapter or 0))
            entry = unknown_chapters.setdefault(
                key,
                {
                    "original_identity": f"{clip.raw_pattern} / {clip.handbook} / chapter {clip.chapter}",
                    "guide_id": clip.guide_id,
                    "pattern_id": clip.pattern_id,
                    "handbook": clip.handbook,
                    "chapter": clip.chapter,
                    "manuscript_chapters": list(clip.manuscript_chapters),
                    "clips": 0,
                    "sample_filenames": [],
                    # No canonical identity can be proposed: either the chapter exists and the
                    # catalogue number is wrong, or it does not exist yet. A person decides.
                    "proposed": None,
                    "confidence": 0.0,
                    "status": "no-proposal",
                    "evidence": clip.reason,
                },
            )
            entry["clips"] += 1
            if len(entry["sample_filenames"]) < 5:
                entry["sample_filenames"].append(clip.filename)
        elif clip.status == "unknown-handbook":
            entry = unknown_handbooks.setdefault(
                clip.pattern_id,
                {
                    "original_identity": f"{clip.raw_pattern} / {clip.chapter} (no handbook code)",
                    "pattern_id": clip.pattern_id,
                    "clips": 0,
                    "chapters": [],
                    "sample_filenames": [],
                    # The pattern is known; the handbook cannot be read from the filename.
                    "proposed": {"handbooks": ["brutal", "recovery"]},
                    "confidence": 0.0,
                    "status": "ambiguous",
                    "evidence": clip.reason,
                },
            )
            entry["clips"] += 1
            entry["chapters"].append(clip.chapter)
            if len(entry["sample_filenames"]) < 5:
                entry["sample_filenames"].append(clip.filename)
        elif clip.status == "ambiguous-handbook":
            ambiguous.append(
                {
                    "filename": clip.filename,
                    "original_identity": f"{clip.raw_pattern} / {clip.handbook} / {clip.chapter}",
                    "pattern_id": clip.pattern_id,
                    "handbook": clip.handbook,
                    "proposed": None,
                    "confidence": 0.0,
                    "evidence": clip.reason,
                    "status": "ambiguous",
                }
            )
        elif clip.status == "unidentified":
            unidentified.append(
                {
                    "filename": clip.filename,
                    "original_identity": clip.raw_pattern or clip.filename,
                    "raw_pattern": clip.raw_pattern,
                    "proposed": None,
                    "confidence": 0.0,
                    "evidence": clip.reason,
                    "status": "unresolved",
                }
            )

    for entry in unknown_patterns.values():
        entry["folders"] = sorted(entry["folders"])
    chapters = [
        dict(entry, key=f"{entry['guide_id']}#{entry['chapter']}")
        for entry in sorted(unknown_chapters.values(), key=lambda item: (item["guide_id"], item["chapter"]))
    ]
    patterns = sorted(unknown_patterns.values(), key=lambda item: (-item["clips"], item["code"]))
    handbooks = sorted(unknown_handbooks.values(), key=lambda item: (-item["clips"], item["pattern_id"]))
    deferred = [
        {
            "filename": clip.filename,
            "original_identity": clip.raw_pattern or clip.filename,
            "action": clip.decided_action,
            "status": clip.status,
            "reason": clip.reason,
        }
        for clip in statuses
        if clip.status in ("deferred", "suggestion-rejected")
    ]
    unrelated = [
        {
            "filename": clip.filename,
            "original_identity": clip.raw_pattern or clip.filename,
            "action": clip.decided_action,
            "reason": clip.reason,
        }
        for clip in statuses
        if clip.status == "unrelated"
    ]
    # The same classification without any recorded decisions: progress is a measurement, not a
    # claim. This never mutates anything.
    baseline = classify_clips(conn, project_id, registry, deciding={}, alias_override={})
    baseline_unresolved = sum(1 for clip in baseline if clip.status != "resolved")
    decided = [clip for clip in statuses if clip.decision]
    return {
        "generated_at": generated_at or db.utc_now(),
        "project_id": project_id,
        "registry": {
            "source": registry.source,
            "loaded_at": registry.loaded_at,
            "handbooks": len(registry.handbooks),
            "patterns": len(registry.patterns),
            "superseded_editions": len(registry.superseded),
        },
        "aliases": alias_map,
        "totals": {
            "clips": len(statuses),
            "resolved": sum(1 for clip in statuses if clip.status == "resolved"),
            "unknown_pattern_clips": sum(entry["clips"] for entry in patterns),
            "unknown_pattern_identities": len(patterns),
            "unknown_chapter_clips": sum(entry["clips"] for entry in chapters),
            "unknown_chapter_identities": len(chapters),
            "unknown_handbook_clips": sum(entry["clips"] for entry in handbooks),
            "unknown_handbook_identities": len(handbooks),
            "ambiguous_handbooks": len(ambiguous),
            "unidentified": len(unidentified),
            "decided_clips": len(decided),
            "deferred_clips": len(deferred),
            "unrelated_clips": len(unrelated),
            "unresolved_clips": len(statuses) - sum(1 for clip in statuses if clip.status == "resolved"),
        },
        # Before any human decision: what the evidence alone could place.
        "baseline": {
            "resolved": sum(1 for clip in baseline if clip.status == "resolved"),
            "unresolved": baseline_unresolved,
            "unknown_pattern_identities": len(
                {clip.proposals[0].code for clip in baseline if clip.status == "unknown-pattern" and clip.proposals}
            ),
            "unknown_chapter_identities": len(
                {(clip.guide_id, clip.handbook, clip.chapter) for clip in baseline if clip.status == "unknown-chapter"}
            ),
            "unknown_handbook_identities": len(
                {clip.pattern_id for clip in baseline if clip.status == "unknown-handbook"}
            ),
        },
        "unknown_patterns": patterns,
        "unknown_chapters": chapters,
        "unknown_handbooks": handbooks,
        "ambiguous_handbooks": ambiguous,
        "unidentified": unidentified,
        "deferred": deferred,
        "unrelated": unrelated,
        "decisions": decision_history(conn, project_id, limit=500),
        "notes": [
            "Proposals are inert until a person records a decision (Coverage → Identity review, "
            "or `videostudio identity decide`). ``videostudio identity confirm`` records a "
            "verified code alias, which is the same conclusion for a whole filename code.",
            "No chapter number is shifted by this report. A disagreement with the manuscript is "
            "listed, not resolved. Where the evidence cannot name a cause it is marked "
            "needs-manual-review in the review workspace.",
            "A decision resolves an identity; it never selects a candidate, marks playback "
            "verified, approves a chapter, or publishes anything.",
            "Existing manual approvals are untouched: this report only reads the catalogue.",
        ],
    }


# ---------------------------------------------------------------------- review workspace
def guide_ref(registry: Registry, guide_id: str) -> HandbookRef | None:
    """The served edition for a guide id (never a superseded one unless it is all there is)."""
    for ref in (*registry.handbooks, *registry.superseded):
        if ref.guide_id == guide_id:
            return ref
    return None


def pattern_catalogue(registry: Registry) -> list[dict[str, Any]]:
    """Every canonical pattern with its handbooks, chapters and real chapter headings.

    This is the option list a reviewer chooses from; it comes only from the website registry,
    never from a guess about the catalogue.
    """
    out: list[dict[str, Any]] = []
    for name in sorted(registry.patterns):
        guides: dict[str, dict[str, Any]] = {}
        for handbook in HANDBOOKS:
            ref, _reason = registry.resolve_guide(name, handbook)
            if ref is None:
                continue
            guides[handbook] = {
                "guide_id": ref.guide_id,
                "title": ref.title,
                "slug": ref.slug,
                "content_status": ref.content_status,
                "chapters": [
                    {"chapter": number, "title": ref.chapter_title(number)}
                    for number in ref.chapters
                ],
                "extra_headings": list(ref.extra_headings),
            }
        if guides:
            out.append({"pattern_id": name, "guides": guides})
    return out


def _option(
    registry: Registry,
    pattern: str,
    handbook: str,
    chapter: int | None = None,
    *,
    confidence: float = 0.0,
    note: str = "",
) -> dict[str, Any]:
    ref, _reason = registry.resolve_guide(pattern, handbook)
    return {
        "pattern_id": pattern,
        "handbook": handbook,
        "chapter": int(chapter) if chapter is not None else None,
        "guide_id": ref.guide_id if ref else "",
        "guide_title": ref.title if ref else "",
        "chapter_title": ref.chapter_title(int(chapter)) if ref and chapter is not None else "",
        "confidence": confidence,
        "note": note,
    }


def _manuscript(ref: HandbookRef | None) -> dict[str, Any] | None:
    if ref is None:
        return None
    return {
        "guide_id": ref.guide_id,
        "slug": ref.slug,
        "title": ref.title,
        "version": ref.version,
        "content_status": ref.content_status,
        "chapters": [
            {"chapter": number, "title": ref.chapter_title(number)} for number in ref.chapters
        ],
        "extra_headings": list(ref.extra_headings),
    }


def _chapter_evidence(ref: HandbookRef | None, chapter: int | None) -> list[str]:
    """What the manuscripts actually say about a disputed chapter number."""
    if ref is None:
        return ["No manuscript could be found for this guide id; compare it by hand."]
    lines = [
        f"Only known edition: {ref.title or ref.guide_id} ({ref.slug}.md, version {ref.version}) "
        f"has chapter{'s' if len(ref.chapters) != 1 else ''} {_ranges(ref.chapters)}.",
    ]
    if chapter is not None and chapter not in ref.chapters:
        lines.append(
            f"The catalogue says chapter {chapter}; the manuscript has no such numbered chapter. "
            "No shifting is applied here."
        )
    if ref.extra_headings:
        lines.append(
            "Non-chapter material in this manuscript: " + "; ".join(ref.extra_headings) + "."
        )
    lines.append(
        "Possible causes are an obsolete edition, a different numbering convention, "
        "non-chapter material, or an incorrect filename — the evidence above cannot choose. "
        "Needs manual review."
    )
    return lines


def _review_clip(conn, project_id: str, clip: ClipIdentity) -> dict[str, Any]:
    from . import locations

    origin = clip.path
    playback = locations.playback_path(conn, clip.asset_id, origin) if clip.asset_id else ""
    key = ""
    if clip.asset_id:
        row = conn.execute("SELECT r2_key FROM asset WHERE id = ?", (clip.asset_id,)).fetchone()
        key = str(row["r2_key"] or "") if row else ""
    return {
        "asset_id": clip.asset_id,
        "filename": clip.filename,
        "path": origin,
        "playback_path": playback,
        "r2_key": key,
        "present": bool(playback),
        "raw_pattern": clip.raw_pattern,
        "pattern_id": clip.pattern_id,
        "handbook": clip.handbook,
        "chapter": clip.chapter,
        "status": clip.status,
        "status_label": clip.status_label,
        "reason": clip.reason,
        "decided_action": clip.decided_action,
        "availability": (
            locations.missing_note(conn, project_id, clip.asset_id, origin) if clip.asset_id else ""
        ),
    }


def review_items(
    conn, project_id: str, registry: Registry | None = None
) -> list[dict[str, Any]]:
    """One reviewable group per unresolved identity, with its evidence and safe options.

    Kinds are ``pattern`` (one raw filename code), ``chapter`` (one guide × chapter that the
    manuscript lacks), ``handbook`` (a pattern whose filename carries neither ``b`` nor ``r``)
    and ``clip`` (anything else that cannot be placed). Every group is read-only until the
    caller records a decision; recording one never selects or approves a chapter.
    """
    registry = registry or stored_registry(conn) or Registry()
    deciding = decisions(conn, project_id)
    statuses = classify_clips(conn, project_id, registry, deciding=deciding)
    groups: dict[str, list[ClipIdentity]] = {}
    for clip in statuses:
        if clip.status == "resolved" or clip.status == "unrelated":
            continue
        if clip.status == "unknown-pattern":
            code = clip.proposals[0].code if clip.proposals else normalise_pattern(clip.raw_pattern)
            key = f"pattern:{code}"
        elif clip.status == "unknown-chapter":
            key = f"chapter:{clip.guide_id}#{clip.chapter}"
        elif clip.status == "unknown-handbook":
            key = f"handbook:{clip.pattern_id}"
        else:
            key = f"clip:{clip.asset_id or clip.filename}"
        groups.setdefault(key, []).append(clip)

    items: list[dict[str, Any]] = []
    for key, clips in groups.items():
        first = clips[0]
        kind = key.split(":", 1)[0]
        ref: HandbookRef | None = None
        suggestions: list[dict[str, Any]] = []
        options: list[dict[str, Any]] = []
        evidence: list[str] = []
        needs_manual = False
        if kind == "pattern":
            proposal = first.proposals[0] if first.proposals else Proposal(key.split(":", 1)[1], (), "", 0.0, "unresolved")
            code = proposal.code
            title = f"Pattern code '{code}'"
            for candidate in proposal.candidates:
                for handbook in HANDBOOKS:
                    candidate_ref, _why = registry.resolve_guide(candidate, handbook)
                    if candidate_ref is None:
                        continue
                    suggestions.append(
                        _option(
                            registry, candidate, handbook,
                            confidence=proposal.confidence,
                            note=f"chapters {_ranges(candidate_ref.chapters)}",
                        )
                    )
            evidence = [proposal.evidence]
            if not proposal.candidates:
                evidence.append(
                    "No canonical pattern begins with this code. Choose the intended pattern from "
                    "the manuscript registry; the mapping is recorded as a confirmed alias."
                )
            evidence.append(
                "Confirming a code maps every clip that carries it; it does not place any clip "
                "in a chapter."
            )
            subject_kind, subject_id = "code", code
            original = f"pattern {code} · handbook {first.handbook or '?'} · chapter {first.chapter or '?'}"
            status = proposal.status
        elif kind == "chapter":
            ref = guide_ref(registry, first.guide_id)
            title = f"Chapter {first.chapter} is not in {first.guide_id}"
            if ref is not None:
                options = [
                    _option(registry, first.pattern_id, first.handbook, number)
                    for number in ref.chapters
                ]
            evidence = _chapter_evidence(ref, first.chapter)
            needs_manual = True
            subject_kind, subject_id = "asset", first.asset_id
            original = f"{first.raw_pattern} / {first.handbook} / chapter {first.chapter}"
            status = "needs-manual-review"
        elif kind == "handbook":
            title = f"{first.pattern_id}: no brutal/recovery code in the filename"
            for handbook in HANDBOOKS:
                candidate_ref, _why = registry.resolve_guide(first.pattern_id, handbook)
                if candidate_ref is None:
                    continue
                for number in candidate_ref.chapters:
                    options.append(_option(registry, first.pattern_id, handbook, number))
                evidence.append(
                    f"{handbook}: {candidate_ref.title or candidate_ref.guide_id} has chapters "
                    f"{_ranges(candidate_ref.chapters)}."
                )
            codes = sorted({str(clip.raw_pattern) for clip in clips})
            evidence.insert(
                0,
                f"The filename code(s) {', '.join(codes)} are neither 'b' (brutal) nor 'r' "
                "(recovery), so the handbook is not stated. Both handbooks are known for this "
                "pattern; nothing here proves which one the clip belongs to.",
            )
            subject_kind, subject_id = "asset", first.asset_id
            original = f"{first.raw_pattern} / no handbook code / chapter {first.chapter}"
            status = first.status
        else:
            title = f"Unplaced clip: {first.filename}"
            if first.pattern_id:
                for handbook in HANDBOOKS:
                    candidate_ref, _why = registry.resolve_guide(first.pattern_id, handbook)
                    if candidate_ref is None:
                        continue
                    for number in candidate_ref.chapters:
                        options.append(_option(registry, first.pattern_id, handbook, number))
            evidence = [first.reason]
            needs_manual = True
            subject_kind, subject_id = "asset", first.asset_id
            original = first.raw_pattern or first.filename
            status = first.status

        if kind == "chapter":
            for clip in clips:
                clip_ref = guide_ref(registry, clip.guide_id)
                if clip_ref is not None and clip_ref.chapter_titles:
                    ref = clip_ref
                    break
        decision = deciding.get((subject_kind, subject_id))
        items.append(
            {
                "key": key,
                "kind": kind,
                "title": title,
                "subtitle": f"{len(clips)} clip{'s' if len(clips) != 1 else ''} · {original}",
                "subject_kind": subject_kind,
                "subject_id": subject_id,
                "original": original,
                "parsed": {
                    "pattern": first.raw_pattern,
                    "pattern_id": first.pattern_id,
                    "handbook": first.handbook,
                    "chapter": first.chapter,
                },
                "status": status,
                "status_label": first.status_label,
                "reason": first.reason,
                "evidence": evidence,
                "needs_manual_review": needs_manual,
                "manuscript": _manuscript(ref),
                "suggestions": suggestions,
                "options": options,
                "decision": decision,
                "clips": [_review_clip(conn, project_id, clip) for clip in clips],
                "clips_count": len(clips),
            }
        )
    items.sort(key=lambda item: (item["kind"], -item["clips_count"], item["title"]))
    return items


def review_summary(conn, project_id: str, registry: Registry | None = None) -> dict[str, Any]:
    """Counts for the Coverage header: honest before/after numbers, nothing invented."""
    registry = registry or stored_registry(conn) or Registry()
    deciding = decisions(conn, project_id)
    statuses = classify_clips(conn, project_id, registry, deciding={}, alias_override={})
    current = classify_clips(conn, project_id, registry, deciding=deciding)
    before = sum(1 for clip in statuses if clip.status != "resolved")
    after = sum(1 for clip in current if clip.status not in ("resolved", "unrelated"))
    return {
        "clips": len(current),
        "resolved": sum(1 for clip in current if clip.status == "resolved"),
        "unresolved_before": before,
        "unresolved_after": after,
        "unrelated": sum(1 for clip in current if clip.status == "unrelated"),
        "deferred": sum(1 for clip in current if clip.status in ("deferred", "suggestion-rejected")),
        "decided": sum(1 for clip in current if clip.decision),
        "groups": len(review_items(conn, project_id, registry)),
        "decisions_recorded": len(
            conn.execute(
                "SELECT 1 FROM identity_decision WHERE project_id = ?", (project_id,)
            ).fetchall()
        ),
    }


def write_report(report: Mapping[str, Any], path: Path | None = None) -> Path:
    target = path or (data_dir() / "identity-review.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)
    return target


def render_summary(report: Mapping[str, Any]) -> str:
    totals = report["totals"]
    lines = [
        f"registry {report['registry']['handbooks']} handbooks / {report['registry']['patterns']} patterns "
        f"(source: {report['registry']['source'] or 'none'})",
        f"{totals['clips']} clips: {totals['resolved']} resolved, "
        f"{totals['unknown_pattern_clips']} in {totals['unknown_pattern_identities']} unknown-pattern identities, "
        f"{totals['unknown_chapter_clips']} in {totals['unknown_chapter_identities']} unknown-chapter identities, "
        f"{totals['unknown_handbook_clips']} with no handbook code, "
        f"{totals['unidentified']} unidentified",
    ]
    for entry in report["unknown_patterns"]:
        proposed = ", ".join(item["pattern_id"] for item in entry["proposed"]) or "nothing"
        lines.append(
            f"  {entry['code']:<16} {entry['clips']:>3} clips → {proposed} [{entry['status']}]"
        )
    for entry in report["unknown_chapters"]:
        lines.append(
            f"  {entry['guide_id']}#{entry['chapter']} is not a manuscript chapter "
            f"({_ranges(entry['manuscript_chapters'])})"
        )
    for entry in report["unknown_handbooks"]:
        lines.append(
            f"  {entry['pattern_id']}: {entry['clips']} clips have no brutal/recovery code "
            f"(chapters {_ranges(entry['chapters'])})"
        )
    return "\n".join(lines)


__all__ = [
    "ALIASES_KEY",
    "BUCKET_LABELS",
    "CONTENT_TYPES",
    "ClipIdentity",
    "HandbookRef",
    "Proposal",
    "REGISTRY_KEY",
    "Registry",
    "aliases",
    "classification_summary",
    "classify_clip",
    "classify_clips",
    "confirm_alias",
    "confirmed_alias",
    "DECISION_ACTIONS",
    "DECISION_LABELS",
    "apply_decision",
    "asset_overrides",
    "decision_history",
    "decisions",
    "guide_ref",
    "pattern_catalogue",
    "record_decision",
    "review_items",
    "review_summary",
    "load_registry",
    "normalise_pattern",
    "parse_manuscript",
    "propose",
    "render_summary",
    "resolve_guide",
    "review_report",
    "revoke_alias",
    "store_registry",
    "stored_registry",
    "write_report",
]
