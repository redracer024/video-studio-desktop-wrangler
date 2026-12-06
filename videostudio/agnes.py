"""Parsers for Agnes batch exports.

The three export shapes this module understands were taken from real batch folders:

``completed_videos.txt``  repeating blocks of::

    Prompt 12: COVID-08 LOCKDOWN MARRIAGE | full prompt text ...
    Task ID: task_hSPwMoxQra3XjXIBSirGxhldkOVDDyO2
    URL: https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_....mp4

  A bracketed identifier may follow the number (``Prompt 12: [white-knight-b01] ...``)
  or be embedded in the prompt body (``[ID: NK_01]``).

``batch_state.json``      mapping of prompt number to
  ``{"prompt": str, "id": task_id, "status": "completed"|"in_progress"|"failed"|"pending", "url": str}``.
  Entries for prompts that have not started only carry ``prompt``.

``prompts.txt``           the source prompt list. Either one prompt per line, or entries that
  begin with ``[ID: ...]`` markers spanning multiple lines.

All parsing is tolerant: unknown lines are kept out of the way instead of aborting the batch,
and nothing here ever writes to a source folder.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

TASK_ID_RE = re.compile(r"(?<![A-Za-z0-9])task_[A-Za-z0-9]{6,}")
URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
PROMPT_LINE_RE = re.compile(r"^Prompt\s+(\d{1,6})\s*:\s*(.*)$", re.I)
TASK_LINE_RE = re.compile(r"^Task\s*ID\s*:\s*(\S+)", re.I)
URL_LINE_RE = re.compile(r"^URL\s*:\s*(\S+)", re.I)
STATUS_LINE_RE = re.compile(r"^(?:Status|State)\s*:\s*(\S+)", re.I)
BRACKET_ID_INLINE_RE = re.compile(r"\[\s*ID\s*:\s*([^\]]{1,80})\]", re.I)
BRACKET_ID_LEAD_RE = re.compile(r"^\[\s*(?:ID\s*:\s*)?([^\]\[]{1,80})\]\s*(.*)$", re.S)
CODE_RE = re.compile(r"\b([A-Z][A-Z0-9]{0,12})[-_ ]?(\d{2,4})\b")

MEDIA_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
PARTIAL_SUFFIXES = {".part", ".partial", ".crdownload", ".tmp", ".download"}
MANIFEST_NAMES = ("completed_videos.txt", "batch_state.json", "prompts.txt")

_SKIP_DIR_NAMES = {
    "downloadedvideos",
    "downloads",
    "download",
    "videos",
    "video",
    "output",
    "outputs",
    "renders",
    "exports",
    "clips",
    "media",
}


@dataclass
class PromptEntry:
    """One prompt as described by one or more export files in a batch folder."""

    prompt_number: int | None = None
    bracketed_id: str = ""
    task_id: str = ""
    url: str = ""
    prompt_text: str = ""
    title: str = ""
    code: str = ""
    code_family: str = ""
    pattern: str = ""
    guide: str = ""
    chapter: str = ""
    part: str = ""
    status: str = ""
    error: str = ""
    sources: set[str] = field(default_factory=set)

    def merge(self, other: "PromptEntry") -> None:
        """Merge another view of the same prompt into this one.

        Identity fields (task id, url, status) keep the first non-empty value, while the
        prompt body keeps whichever version is fullest so a truncated export never wins.
        """
        for attr in (
            "bracketed_id",
            "task_id",
            "url",
            "status",
            "error",
            "code",
            "code_family",
            "pattern",
            "guide",
            "chapter",
            "part",
        ):
            if not getattr(self, attr) and getattr(other, attr):
                setattr(self, attr, getattr(other, attr))
        if len(other.prompt_text or "") > len(self.prompt_text or ""):
            self.prompt_text = other.prompt_text
            recomputed_title, recomputed_code, recomputed_family = derive_title_and_code(
                self.prompt_text, self.bracketed_id or other.bracketed_id
            )
            if recomputed_title:
                self.title = recomputed_title
            self.code = self.code or recomputed_code
            self.code_family = self.code_family or recomputed_family
        if other.title and len(other.title) > len(self.title or ""):
            self.title = other.title
        self.sources |= other.sources


@dataclass
class BatchManifest:
    path: Path
    entries: list[PromptEntry] = field(default_factory=list)
    manifests: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return display_name(self.path.name)


def display_name(raw: str) -> str:
    """Turn a folder name into something readable.

    Real batch folders are named things like ``"\\n- THE LAST SUPPER\\n- THE MOON LANDING CONSPIRACY"``
    or ``"New Folder 11"``, so collapse whitespace and join lines with a separator.
    """
    parts = [p.strip(" -\t") for p in re.split(r"[\r\n]+", raw) if p.strip(" -\t")]
    if not parts:
        parts = [raw.strip() or "untitled batch"]
    cleaned = " · ".join(parts)
    return re.sub(r"\s{2,}", " ", cleaned)[:200]


def read_text(path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def split_header(text: str) -> tuple[str, str]:
    """Split ``"CODE-01 TITLE | description"`` into header and body."""
    if "|" in text:
        head, body = text.split("|", 1)
        return head.strip(), body.strip()
    return "", text.strip()


STRUCTURED_FIELD_RE = re.compile(r"^(Pattern|Guide|Chapter|Part)\s*(\d{1,3})?\s*[:#]\s*(.+)$", re.I)
#: ``Brutal guide: The Forecast Is Terrible`` — the label carries the guide, the value its title.
GUIDE_LABEL_RE = re.compile(
    r"^(Brutal|Recovery)\b(?:\s+(?:guide|path|thread|lens))?\s*(?:\d{1,3})?\s*[:#]\s*(.+)$", re.I
)
#: ``Brutal guide:`` written without a colon value, or a bare ``Guide: Brutal``.
GUIDE_WORD_RE = re.compile(r"^(Brutal|Recovery)$", re.I)
PART_RE = re.compile(r"^Part\s+(\d{1,3}[A-Za-z]?)\b", re.I)
CHAPTER_NUMBER_RE = re.compile(r"^Chapter\s*(\d+)\s*[:\-–]?\s*(.*)$", re.I)


def parse_prompt_metadata(prompt_text: str) -> dict[str, str]:
    """Extract BodySignal-style structured prompt fields.

    Real prompts look like::

        [boundary-less-one-b01-p01-v03] Pattern: Boundary Less One | Guide: Brutal |
        Chapter 1: The Unfinished-Question Yes (The Receptionist) | Part 1. Labels are ...

    The pattern, guide, chapter and part are production metadata, not prose, so they are
    pulled out for filtering while the complete text is still preserved verbatim.
    """
    found: dict[str, str] = {}
    # Headers use ``|`` in some exports and ``;`` in others (``Handbook: …; Pattern: X; Brutal
    # guide: Y; Chapter 1: Z``). Only segments that open with a field name are accepted, so prose
    # semicolons are harmless.
    for segment in re.split(r"\s*[|;]\s*", prompt_text):
        segment = segment.strip()
        if not segment:
            continue
        segment = BRACKET_ID_INLINE_RE.sub("", segment)
        # Real headers start with the identifier in brackets, e.g. ``[boundary-less-one-b01] Pattern: …``
        segment = re.sub(r"^\[[^\]]{1,90}\]\s*", "", segment).strip()
        guide_match = GUIDE_LABEL_RE.match(segment) or GUIDE_WORD_RE.match(segment)
        if guide_match:
            if "guide" not in found:
                found["guide"] = guide_match.group(1).strip().capitalize()
                if guide_match.lastindex and guide_match.lastindex > 1:
                    found["guide_title"] = re.split(r"(?<=[.!?])\s", guide_match.group(2))[0].strip(" .")[:160]
            continue
        part_match = PART_RE.match(segment)
        if part_match:
            if "part" not in found:
                found["part"] = part_match.group(1)
            continue
        match = STRUCTURED_FIELD_RE.match(segment)
        if not match:
            continue
        key = match.group(1).lower()
        number = match.group(2) or ""
        value = match.group(3).strip().rstrip(".")
        if key == "part":
            number = number or value
            value = re.sub(r"(?i)^part\s*", "", value).strip().rstrip(".")
        if key in ("pattern", "guide", "chapter"):
            # Structured values are names, not prose: stop at the first sentence boundary so a
            # pipe-less segment does not swallow the whole instruction body.
            value = re.split(r"(?<=[.!?])\s|;", value)[0].strip().rstrip(".")
        if key == "chapter" and number:
            value = f"Chapter {number}: {value}"
        if key not in found and value:
            found[key] = value[:160]
        if key == "part" and "part" not in found and number:
            found["part"] = str(number)[:8]
    # Second real convention: no pipes at all, metadata inline in one blob:
    # ``[id] Handbook: BodySignal — The Hypervigilant One; Brutal: The Radar That Reports
    # Everything; Chapter 1: Audit the Room Instead of Attending It. Standalone scene; ...``
    if not found.get("chapter"):
        blob_chapter = re.search(r"(?i)\bchapter\s*(\d{1,3})\s*:\s*([^.;|]+)", prompt_text)
        if blob_chapter:
            found["chapter"] = f"Chapter {blob_chapter.group(1)}: {blob_chapter.group(2).strip()}"
    if not found.get("pattern"):
        blob_pattern = re.search(r"(?i)body\s*signal\s*[—–-]\s*([^;|.]+)", prompt_text)
        if blob_pattern:
            found["pattern"] = re.sub(r"(?i)^the\s+", "", blob_pattern.group(1).strip())
    if not found.get("pattern"):
        labelled = re.search(r"(?i)\bpattern\s*:\s*([^;|.]+)", prompt_text)
        if labelled:
            found["pattern"] = re.sub(r"(?i)^the\s+", "", labelled.group(1).strip().rstrip("."))[:160]
    if not found.get("guide"):
        blob_guide = re.search(
            r"(?i)\b(brutal|recovery)\s*(?:guide|path|thread|lens)?\s*:\s*([^;|.]+)", prompt_text
        )
        if blob_guide:
            found["guide"] = blob_guide.group(1).strip().capitalize()

    chapter = found.get("chapter", "")
    chapter_match = CHAPTER_NUMBER_RE.match(chapter)
    if chapter_match:
        number, rest = chapter_match.group(1), chapter_match.group(2).strip()
        found["chapter"] = f"Ch.{number} {rest}".strip()
        found["chapter_number"] = number
    return found


def apply_metadata(entry: "PromptEntry") -> "PromptEntry":
    """Fill structured fields and derive a readable title for one prompt."""
    if not entry.bracketed_id and entry.prompt_text:
        # Real prompts may open with a bare identifier: ``[boundary-less-one-b01-p01-v03] Pattern: …``
        leading = BRACKET_ID_LEAD_RE.match(entry.prompt_text.strip())
        if leading:
            candidate = leading.group(1).strip()
            candidate = re.sub(r"(?i)^id\s*:\s*", "", candidate)
            if candidate and " " not in candidate:
                entry.bracketed_id = candidate
    meta = parse_prompt_metadata(entry.prompt_text)
    entry.pattern = entry.pattern or meta.get("pattern", "")
    entry.guide = entry.guide or meta.get("guide", "")
    entry.chapter = entry.chapter or meta.get("chapter", "")
    entry.part = entry.part or meta.get("part", "")
    title, code, family = derive_title_and_code(entry.prompt_text, entry.bracketed_id)
    entry.code = entry.code or code
    entry.code_family = entry.code_family or family
    if entry.chapter:
        suffix = f" · Part {entry.part}" if entry.part and re.fullmatch(r"\d{1,3}[A-Za-z]?", entry.part) else ""
        entry.title = (entry.chapter + suffix)[:200]
    elif not entry.title:
        entry.title = title
    return entry


def derive_title_and_code(prompt_text: str, bracketed_id: str = "") -> tuple[str, str, str]:
    """Best-effort short title, prompt code and code family from prompt text.

    ``"COVID-01 SIX FEET ... PART A | Exactly 10 seconds, ..."`` yields
    ``("SIX FEET ... PART A", "COVID-01", "COVID")``.
    """
    header, _body = split_header(prompt_text)
    work = header or prompt_text.strip()
    work = BRACKET_ID_INLINE_RE.sub("", work).strip()
    # A header that is only ``Pattern: …`` / ``Guide: …`` is metadata, not a title.
    if STRUCTURED_FIELD_RE.match(work.strip()):
        work = ""
    code = ""
    family = ""
    match = CODE_RE.search(work)
    if match and match.start() <= 3:
        code = f"{match.group(1)}-{match.group(2)}"
        family = match.group(1)
        work = work[match.end() :].strip(" -:|")
    if not work and bracketed_id:
        work = bracketed_id
    if not work:
        work = prompt_text.strip()
    title = re.sub(r"\s+", " ", work).strip(" -:|")
    if not header and len(title) > 90:
        # No explicit header: use the first sentence as a readable title.
        title = re.split(r"(?<=[.!?])\s", title)[0][:90].strip(" -:|")
    return title[:200], code, family


def parse_completed_videos(text: str) -> tuple[list[PromptEntry], list[str]]:
    """Parse a ``completed_videos.txt`` style export (Prompt / Task ID / URL blocks)."""
    entries: list[PromptEntry] = []
    warnings: list[str] = []
    current: PromptEntry | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if (match := PROMPT_LINE_RE.match(line)):
            if current and (current.prompt_text or current.task_id or current.url):
                entries.append(current)
            body = match.group(2).strip()
            current = PromptEntry(prompt_number=int(match.group(1)), sources={"completed_videos"})
            if body.startswith("["):
                lead = BRACKET_ID_LEAD_RE.match(body)
                if lead:
                    current.bracketed_id = lead.group(1).strip()
                    body = lead.group(2).strip()
            current.prompt_text = body
            continue
        if (match := TASK_LINE_RE.match(line)):
            if current is None:
                current = PromptEntry(sources={"completed_videos"})
            current.task_id = match.group(1).strip()
            current.sources.add("completed_videos")
            continue
        if (match := URL_LINE_RE.match(line)):
            if current is None:
                current = PromptEntry(sources={"completed_videos"})
            current.url = match.group(1).strip()
            current.sources.add("completed_videos")
            continue
        if (match := STATUS_LINE_RE.match(line)):
            if current is not None:
                current.status = match.group(1).strip().lower()
            continue
        warnings.append(f"unparsed line: {line[:120]}")
    if current and (current.prompt_text or current.task_id or current.url):
        entries.append(current)
    for entry in entries:
        apply_metadata(entry)
        if not entry.bracketed_id:
            inline = BRACKET_ID_INLINE_RE.search(entry.prompt_text)
            if inline:
                entry.bracketed_id = inline.group(1).strip()
        if not entry.url:
            found = URL_RE.search(entry.prompt_text)
            if found:
                entry.url = found.group(0)
        if not entry.task_id and entry.url:
            found = TASK_ID_RE.search(entry.url)
            if found:
                entry.task_id = found.group(0)
    return entries, warnings


def parse_batch_state(raw: str | bytes | dict) -> tuple[list[PromptEntry], list[str]]:
    """Parse ``batch_state.json`` (mapping of prompt number -> state)."""
    warnings: list[str] = []
    if isinstance(raw, (str, bytes)):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return [], [f"invalid json: {exc}"]
    else:
        data = raw
    entries: list[PromptEntry] = []
    if isinstance(data, list):
        items: Iterable[tuple[object, object]] = list(enumerate(data, start=1))
    elif isinstance(data, dict):
        wrapped = None
        for key in ("prompts", "state", "items", "videos"):
            if isinstance(data.get(key), (dict, list)):
                wrapped = data[key]
                break
        if wrapped is not None:
            return parse_batch_state(wrapped)
        items = data.items()
    else:
        return [], ["batch_state root is not an object or list"]
    for key, value in items:
        if isinstance(value, str):
            value = {"prompt": value}
        if not isinstance(value, dict):
            warnings.append(f"skipping non-object entry {key!r}")
            continue
        number: int | None = None
        try:
            number = int(str(key).strip())
        except ValueError:
            number = None
        prompt_text = str(value.get("prompt") or value.get("text") or "").strip()
        entry = PromptEntry(
            prompt_number=number,
            task_id=str(value.get("id") or value.get("task_id") or value.get("task") or "").strip(),
            url=str(value.get("url") or value.get("video_url") or "").strip(),
            prompt_text=prompt_text,
            status=str(value.get("status") or "").strip().lower(),
            error=str(value.get("error") or "").strip(),
            sources={"batch_state"},
        )
        apply_metadata(entry)
        if not entry.bracketed_id:
            inline = BRACKET_ID_INLINE_RE.search(prompt_text)
            if inline:
                entry.bracketed_id = inline.group(1).strip()
        if not entry.task_id and entry.url:
            found = TASK_ID_RE.search(entry.url)
            if found:
                entry.task_id = found.group(0)
        entries.append(entry)
    return entries, warnings


def parse_prompts_txt(text: str) -> tuple[list[PromptEntry], list[str]]:
    """Parse ``prompts.txt``.

    Real prompt lists mix two shapes in one file: an initial run of one-prompt-per-line
    entries (``SUPPER-01 MARTYR | ...``), followed by multi-line entries introduced by an
    ``[ID: ...]`` marker. The region before the first marker is therefore read line-by-line,
    and the remainder is read as marker-delimited blocks.
    """
    lines = [line.rstrip() for line in text.splitlines()]
    first_marker = next(
        (i for i, line in enumerate(lines) if BRACKET_ID_INLINE_RE.match(line.strip()) and line.strip()),
        None,
    )

    def finish(buffer: list[str], bracketed: str) -> PromptEntry:
        entry = PromptEntry(
            prompt_number=None,
            bracketed_id=bracketed,
            prompt_text=" ".join(" ".join(buffer).split()),
            sources={"prompts"},
        )
        return apply_metadata(entry)

    entries: list[PromptEntry] = []
    if first_marker is None:
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            entries.append(finish([stripped], ""))
        for index, entry in enumerate(entries, start=1):
            entry.prompt_number = index
        return entries, []

    preamble = [line.strip() for line in lines[:first_marker] if line.strip() and not line.strip().startswith("#")]
    # A marker-based file may still open with one-prompt-per-line entries. Header prose is not a
    # prompt: only lines carrying the prompt shape (a pipe header or a leading code) qualify.
    header_lines = [line for line in preamble if "|" in line or CODE_RE.match(line)]
    for line in header_lines:
        entries.append(finish([line], ""))

    buffer: list[str] = []
    current_bracket = ""
    for line in lines[first_marker:]:
        stripped = line.strip()
        match = BRACKET_ID_INLINE_RE.match(stripped)
        if match:
            if buffer and "".join(buffer).strip():
                entries.append(finish(buffer, current_bracket))
            buffer = [stripped[match.end() :].strip()]
            current_bracket = match.group(1).strip()
        elif stripped:
            buffer.append(stripped)
    if buffer and "".join(buffer).strip():
        entries.append(finish(buffer, current_bracket))

    for index, entry in enumerate(entries, start=1):
        entry.prompt_number = index
    return entries, []


def _same_prompt(a: PromptEntry, b: PromptEntry) -> bool:
    """Cheap guard against pairing two different prompts that share an index."""
    if a.task_id and b.task_id:
        return a.task_id == b.task_id
    if a.code and b.code and normalize_key(a.code) == normalize_key(b.code):
        return True
    key_a = normalize_key(a.prompt_text)[:80]
    key_b = normalize_key(b.prompt_text)[:80]
    if not key_a or not key_b:
        return True
    if key_a.startswith(key_b[:40]) or key_b.startswith(key_a[:40]):
        return True
    return normalize_key(a.title)[:30] == normalize_key(b.title)[:30] and bool(a.title)


def merge_entries(entries: Sequence[PromptEntry]) -> tuple[list[PromptEntry], list[str]]:
    """Merge per-file views into one entry per prompt.

    Precedence follows the PRD: the live queue state (``batch_state.json``) owns
    task id / url / status, while ``prompts.txt`` supplies the fullest prompt text.
    Index-based merging is guarded by :func:`_same_prompt` so two unrelated prompts that
    happen to share a number are never fused into one record.
    """
    warnings: list[str] = []
    ordered = sorted(
        entries,
        key=lambda e: 0 if "prompts" in e.sources else (1 if "batch_state" in e.sources else 2),
    )
    by_number: dict[int, PromptEntry] = {}
    by_task: dict[str, PromptEntry] = {}
    by_code: dict[str, PromptEntry] = {}
    result: list[PromptEntry] = []
    for entry in ordered:
        target: PromptEntry | None = None
        if entry.prompt_number is not None and entry.prompt_number in by_number:
            candidate = by_number[entry.prompt_number]
            if _same_prompt(candidate, entry):
                target = candidate
        if target is None and entry.code:
            candidate = by_code.get(normalize_key(entry.code))
            if candidate is not None and _same_prompt(candidate, entry):
                target = candidate
        if target is None and entry.task_id and entry.task_id in by_task:
            candidate = by_task[entry.task_id]
            # Same task id only proves identity when at least one side has no index of its own.
            if candidate.prompt_number is None or entry.prompt_number is None:
                target = candidate
        if target is None:
            entry.prompt_number = None if entry.prompt_number in by_number else entry.prompt_number
            if entry.prompt_number is None:
                warnings.append(f"prompt number already used by a different prompt; kept unnumbered: {entry.title[:60]}")
        if target is None:
            target = PromptEntry(prompt_number=entry.prompt_number, sources=set(entry.sources))
            for attr in ("bracketed_id", "task_id", "url", "prompt_text", "title", "code", "code_family", "status", "error"):
                setattr(target, attr, getattr(entry, attr))
            result.append(target)
            if target.prompt_number is not None:
                by_number[target.prompt_number] = target
        else:
            target.merge(entry)
            if target.prompt_number is None and entry.prompt_number is not None:
                target.prompt_number = entry.prompt_number
                by_number[entry.prompt_number] = target
        if target.task_id:
            by_task.setdefault(target.task_id, target)
        if target.code:
            by_code.setdefault(normalize_key(target.code), target)
    result.sort(key=lambda e: (e.prompt_number is None, e.prompt_number or 0))
    for entry in result:
        apply_metadata(entry)
    task_owners: dict[str, list[PromptEntry]] = {}
    for entry in result:
        if entry.task_id:
            task_owners.setdefault(entry.task_id, []).append(entry)
    for task_id, owners in task_owners.items():
        if len(owners) > 1:
            numbers = ", ".join(str(o.prompt_number) for o in owners)
            warnings.append(f"duplicate task id {task_id} shared by prompts {numbers}")
    return result, warnings


def manifest_files(directory: Path) -> list[Path]:
    found: list[Path] = []
    try:
        children = sorted(directory.iterdir())
    except OSError:
        return []
    for child in children:
        if not child.is_file():
            continue
        name = child.name.lower()
        if name.startswith("completed_videos") and name.endswith(".txt"):
            found.append(child)
        elif name == "batch_state.json":
            found.append(child)
        elif name == "prompts.txt":
            found.append(child)
        elif name.endswith(".json") and name.startswith("batch_state"):
            found.append(child)
    return found


def is_batch_dir(directory: Path) -> bool:
    return bool(manifest_files(directory))


def parse_batch_directory(directory: Path) -> BatchManifest:
    """Read every recognized export in one batch folder and merge the views."""
    manifest = BatchManifest(path=directory)
    collected: list[PromptEntry] = []
    for path in manifest_files(directory):
        try:
            text = read_text(path)
        except OSError as exc:
            manifest.warnings.append(f"{path.name}: {exc}")
            continue
        name = path.name.lower()
        if name.startswith("completed_videos"):
            entries, warnings = parse_completed_videos(text)
            manifest.manifests.append("completed_videos")
        elif name.startswith("batch_state"):
            entries, warnings = parse_batch_state(text)
            manifest.manifests.append("batch_state")
        elif name == "prompts.txt":
            entries, warnings = parse_prompts_txt(text)
            manifest.manifests.append("prompts")
        else:
            continue
        collected.extend(entries)
        for warning in warnings[:5]:
            manifest.warnings.append(f"{path.name}: {warning}")
    merged, merge_warnings = merge_entries(collected)
    manifest.entries = merged
    manifest.warnings.extend(merge_warnings)
    return manifest


@dataclass(frozen=True)
class MediaHints:
    """Identity hints extracted from a media filename."""

    prompt_number: int | None
    slug_tokens: tuple[str, ...]
    task_ids: tuple[str, ...]
    tag: str


def normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def media_hints(filename: str) -> MediaHints:
    """Extract prompt number, candidate identifiers and downloader tag from a filename."""
    stem = Path(filename).stem
    number: int | None = None
    # ``(?!\d)`` rather than ``\b``: downloader names continue with ``__``, and ``_`` is a
    # word character, so a word boundary never matches between "042" and "__".
    match = re.search(r"prompt[ _-]*(\d{1,4})(?!\d)", stem, re.I)
    if match:
        number = int(match.group(1))
    else:
        match = re.match(r"^(\d{1,4})[ _-]+", stem)
        if match:
            number = int(match.group(1))
    task_ids = tuple(sorted(set(TASK_ID_RE.findall(stem))))
    tag = ""
    tag_match = re.match(r"^([a-z0-9][a-z0-9_-]*?)__", stem, re.I)
    if tag_match:
        tag = tag_match.group(1)
    pieces = [p for p in re.split(r"__| - |\s-\s", stem) if p.strip()]
    slug_tokens = tuple(p.strip() for p in pieces)
    return MediaHints(prompt_number=number, slug_tokens=slug_tokens, task_ids=task_ids, tag=tag)


def collection_for(relative_dir: str | Path) -> str:
    """Pick a human collection name from a media file's folder path."""
    parts = [p for p in Path(relative_dir).parts if p not in (".", "")]
    for part in parts:
        if normalize_key(part) in _SKIP_DIR_NAMES:
            continue
        return display_name(part)
    return ""


def is_media_file(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix in PARTIAL_SUFFIXES:
        return False
    if path.name.startswith("."):
        return False
    return suffix in MEDIA_SUFFIXES


def is_partial(path: Path) -> bool:
    return path.suffix.lower() in PARTIAL_SUFFIXES or any(
        part.lower().endswith(tuple(PARTIAL_SUFFIXES)) for part in (path.name,)
    )
