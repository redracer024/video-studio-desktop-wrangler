"""Reusable brand outro library.

A project can keep any number of outro videos. Each entry is a *reference* to a user file plus
the editorial around it: a variant label (``cinematic``, ``minimalist``, ``sarcastic``, ``short``),
free tags, a favourite flag and the cut that joins it to the last source clip.

Nothing here copies, moves, transcodes or deletes source media. Removing an entry only forgets
the reference, and every query is scoped to one project so selections never leak between
projects. The comparison helpers build deliberately *short* plans (the tail of the last clip,
the cut and a slice of the outro) so trying five combinations does not render five full videos.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import db, edl, media, transitions

OUTRO_EXTENSIONS = (".mp4", ".mov", ".webm", ".m4v")
#: Platform keys are stable; the labels are what the UI shows.
PLATFORMS: tuple[tuple[str, str], ...] = (
    ("youtube", "YouTube"),
    ("tiktok", "TikTok"),
    ("reels", "Instagram Reels"),
    ("shorts", "YouTube Shorts"),
    ("facebook", "Facebook"),
    ("generic", "Any platform"),
)
VARIANT_SUGGESTIONS = ("cinematic", "minimalist", "sarcastic", "short")
#: A comparison preview keeps the last few seconds of the clip and at most this much outro.
COMPARISON_LEAD_S = 2.5
COMPARISON_OUTRO_S = 4.0


# ---------------------------------------------------------------------- platform labels
def platform_label(key: str) -> str:
    for slug, label in PLATFORMS:
        if slug == (key or "").strip().lower():
            return label
    return key or "Any platform"


def platform_key(label_or_key: str) -> str:
    cleaned = (label_or_key or "").strip().lower()
    for slug, label in PLATFORMS:
        if cleaned in {slug, label.lower()}:
            return slug
    return cleaned or "generic"


def aspect_label(width: int | None, height: int | None) -> str:
    """Human aspect label for a probed outro, e.g. ``9:16 (1080×1920)``."""
    if not width or not height:
        return ""
    from math import gcd

    divisor = gcd(int(width), int(height)) or 1
    ratio = f"{int(width) // divisor}:{int(height) // divisor}"
    # 1920×1080 reduces to 16:9; 1080×1920 to 9:16. Very odd sizes stay as the raw ratio.
    if int(width) * int(height) and abs(width / height - 16 / 9) < 0.01:
        ratio = "16:9"
    elif abs(width / height - 9 / 16) < 0.01:
        ratio = "9:16"
    elif abs(width / height - 1.0) < 0.01:
        ratio = "1:1"
    elif abs(width / height - 4 / 5) < 0.01:
        ratio = "4:5"
    return f"{ratio} ({int(width)}×{int(height)})"


# ---------------------------------------------------------------------- import / probe
@dataclass
class ImportResult:
    imported: list[Any]
    errors: list[tuple[str, str]]

    @property
    def ok(self) -> bool:
        return not self.errors


def is_supported(path: Path | str) -> bool:
    return Path(path).suffix.lower() in OUTRO_EXTENSIONS


def probe_outro(path: Path | str) -> media.MediaInfo:
    """Probe one candidate file, refusing a missing, unsupported or unreadable file."""
    target = Path(path).expanduser()
    if not target.is_file():
        raise ValueError(f"outro file is missing: {target.name}")
    if not is_supported(target):
        allowed = ", ".join(ext.upper().lstrip(".") for ext in OUTRO_EXTENSIONS)
        raise ValueError(f"{target.name} is not a supported video ({allowed})")
    info = media.probe(target)
    if not info.duration_s or info.duration_s <= 0:
        raise ValueError(f"{target.name} has no readable duration")
    return info


def import_outros(
    conn,
    project_id: str,
    paths: Iterable[Path | str],
    *,
    variant: str = "",
    tags: str = "",
    transition: str = "none",
    transition_duration_s: float = 0.0,
    transition_direction: str = "",
) -> ImportResult:
    """Reference one or many outro files in this project's library.

    A re-import of the same file refreshes duration/size instead of failing on the unique path.
    """
    imported: list[Any] = []
    errors: list[tuple[str, str]] = []
    for raw in paths:
        target = Path(raw).expanduser()
        try:
            info = probe_outro(target)
            row = db.add_outro_clip(
                conn,
                project_id,
                target.stem,
                target,
                duration_s=float(info.duration_s or 0.0),
                width=info.width,
                height=info.height,
                aspect=aspect_label(info.width, info.height),
                variant=variant,
                tags=tags,
                source_size_bytes=info.size_bytes or target.stat().st_size,
                transition=transition,
                transition_duration_s=transition_duration_s,
                transition_direction=transition_direction,
            )
        except Exception as exc:  # noqa: BLE001 - one bad file must not abort a multi-import
            errors.append((target.name, str(exc)))
            continue
        imported.append(row)
    return ImportResult(imported=imported, errors=errors)


def thumbnail(conn, row, *, width: int = 320) -> Path | None:
    """Extract (and cache) a poster frame for one library entry. Best effort."""
    path = Path(str(row["path"]))
    if not path.is_file():
        return None
    from .paths import cache_dir

    target_dir = cache_dir() / "outro-thumbnails"
    target = target_dir / f"{row['id']}-{width}.jpg"
    if target.is_file() and target.stat().st_size > 0:
        return target
    try:
        at = min(max(0.2, float(row["duration_s"] or 0.0) / 4), 2.0)
        return media.thumbnail(path, target, at_s=at, width=width)
    except Exception:  # noqa: BLE001 - a missing thumbnail never blocks the library
        return None


# ---------------------------------------------------------------------- defaults
def default_outro(conn, project_id: str, platform: str):
    outro_id = db.get_outro_default(conn, project_id, platform_key(platform))
    return db.get_outro_clip(conn, outro_id) if outro_id else None


def remember_default(conn, project_id: str, platform: str, outro_id: str) -> None:
    db.set_outro_default(conn, project_id, platform_key(platform), outro_id or "")


# ---------------------------------------------------------------------- plan application
def no_outro(plan: edl.EditPlan) -> edl.EditPlan:
    """The explicit No Outro option: no path, no appended segment, no cut."""
    plan.outro.mode = "none"
    plan.outro.path = ""
    plan.outro.library_id = ""
    plan.outro.trim_s = 0.0
    plan.outro.transition = "none"
    plan.outro.transition_duration_s = 0.0
    plan.outro.transition_direction = ""
    return plan


def apply_clip(
    plan: edl.EditPlan,
    row,
    *,
    transition: str | None = None,
    transition_duration_s: float | None = None,
    transition_direction: str | None = None,
    mode: str = "append",
) -> edl.EditPlan:
    """Use one library entry as this assembly's ending, keeping clips untouched."""
    plan.outro.library_id = str(row["id"])
    plan.outro.path = str(row["path"])
    plan.outro.mode = mode if mode in edl.OUTRO_MODES else "append"
    plan.outro.duration_s = float(row["duration_s"] or 4.0)
    # A library pick always plays the whole file, even after a trimmed comparison preview.
    plan.outro.trim_s = 0.0
    key = str(transition if transition is not None else row["transition"] or "none")
    entry = transitions.get(key)
    plan.outro.transition = entry.key
    plan.outro.transition_direction = (
        str(transition_direction)
        if transition_direction is not None
        else str(row["transition_direction"] or "")
    )
    if entry.directional and plan.outro.transition_direction not in entry.directions:
        plan.outro.transition_direction = entry.default_direction
    if not entry.directional:
        plan.outro.transition_direction = ""
    if entry.engine == "cut":
        plan.outro.transition_duration_s = 0.0
    else:
        plan.outro.transition_duration_s = float(
            transition_duration_s
            if transition_duration_s is not None
            else (row["transition_duration_s"] or 0.6)
        )
    return plan


def apply_shape(
    plan: edl.EditPlan,
    *,
    path: str,
    transition: str = "none",
    transition_duration_s: float = 0.0,
    transition_direction: str = "",
) -> edl.EditPlan:
    """Apply a path + cut directly (used by A/B comparison winners and presets)."""
    entry = transitions.get(transition or "none")
    plan.outro.path = path
    plan.outro.library_id = ""
    plan.outro.trim_s = 0.0
    plan.outro.mode = "append"
    if path:
        measured = edl.outro_media_seconds(path)
        if measured > 0:
            plan.outro.duration_s = measured
    plan.outro.transition = entry.key
    plan.outro.transition_direction = (
        transition_direction if transition_direction in entry.directions else entry.default_direction
    )
    if entry.engine == "cut":
        plan.outro.transition_duration_s = 0.0
        plan.outro.transition_direction = ""
    else:
        plan.outro.transition_duration_s = float(transition_duration_s or 0.6)
    return plan


def batch_apply(
    conn,
    project_id: str,
    plan_ids: Sequence[str],
    rows: Sequence[Any],
    *,
    transition: str = "none",
    transition_duration_s: float = 0.0,
    transition_direction: str = "",
    rotate: bool = False,
    shuffle: bool = False,
) -> int:
    """Apply one ending to several saved assemblies.

    With ``rotate`` the chosen outros cycle through ``plan_ids`` in the order they were given;
    order is deterministic unless ``shuffle`` is explicitly requested. Existing plans keep their
    clips and settings; only the outro block is rewritten.
    """
    if not project_id or not plan_ids:
        return 0
    choices = list(rows) or [None]
    if shuffle and rotate:
        import random  # noqa: PLC0415 - only for the explicit shuffle path

        choices = list(choices)
        random.shuffle(choices)
    changed = 0
    for index, plan_id in enumerate(plan_ids):
        plan = edl.load_plan(conn, plan_id)
        if plan is None:
            continue
        choice = choices[index % len(choices)] if rotate else choices[0]
        if choice is None:
            no_outro(plan)
        else:
            apply_clip(
                plan,
                choice,
                transition=transition,
                transition_duration_s=transition_duration_s,
                transition_direction=transition_direction,
            )
        edl.save_plan(conn, project_id, plan, plan_id)
        changed += 1
    return changed


# ---------------------------------------------------------------------- A/B comparison
@dataclass(frozen=True)
class Combination:
    """One end-of-video preview: a library entry plus the cut into it."""

    label: str
    outro_id: str
    path: str
    transition: str = "none"
    transition_duration_s: float = 0.0
    transition_direction: str = ""

    @property
    def filename_stem(self) -> str:
        clean = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in self.label)
        return clean.strip("-")[:48] or "combo"


def combinations(
    rows: Sequence[Any],
    transition_keys: Sequence[str] = ("none",),
    *,
    duration_s: float = 0.6,
) -> list[Combination]:
    """Cartesian product of chosen outros and cuts, in the order the user picked them."""
    keys = [transitions.get(key).key for key in (transition_keys or ("none",))]
    out: list[Combination] = []
    for row in rows:
        name = str(row["name"])
        variant = str(row["variant"] or "")
        for key in keys:
            entry = transitions.get(key)
            direction = entry.default_direction if entry.directional else ""
            label = name + (f" · {variant}" if variant else "")
            label += f" · {entry.label}"
            out.append(
                Combination(
                    label=label,
                    outro_id=str(row["id"]),
                    path=str(row["path"]),
                    transition=entry.key,
                    transition_duration_s=0.0 if entry.engine == "cut" else float(duration_s),
                    transition_direction=direction,
                )
            )
    return out


def comparison_plan(
    source: edl.EditPlan,
    combo: Combination,
    *,
    lead_s: float = COMPARISON_LEAD_S,
    outro_s: float = COMPARISON_OUTRO_S,
) -> edl.EditPlan:
    """A short plan that renders only the cut: tail of the clip → transition → outro.

    The source plan's clips are never modified. The returned plan is a throwaway recipe that is
    safe to render into a preview file.
    """
    if not source.segments:
        raise ValueError("add at least one clip before comparing endings")
    last = source.segments[-1]
    duration = last.duration()
    lead = max(0.4, min(float(lead_s), max(0.4, duration)))
    start = max(0.0, duration - lead)
    short = edl.Segment(
        asset_id=last.asset_id,
        path=last.path,
        in_s=float(last.in_s) + start,
        out_s=float(last.in_s) + duration,
        transition=last.transition,
        transition_direction=last.transition_direction,
        transition_duration_s=last.transition_duration_s,
        gain_db=last.gain_db,
        label=last.label,
    )
    outro = replace(source.outro)
    outro.path = combo.path
    outro.library_id = combo.outro_id
    outro.mode = "append"
    entry = transitions.get(combo.transition)
    outro.transition = entry.key
    outro.transition_direction = ""
    if entry.directional:
        outro.transition_direction = (
            combo.transition_direction
            if combo.transition_direction in entry.directions
            else entry.default_direction
        )
    outro.transition_duration_s = (
        0.0 if entry.engine == "cut" else float(combo.transition_duration_s or 0.6)
    )
    if outro_s > 0:
        # Only the head of the outro is needed to judge the join; trim the rest away.
        measured = edl.outro_media_seconds(outro.path)
        outro.trim_s = min(float(outro_s), measured or float(outro_s))
        outro.duration_s = outro.trim_s
    else:
        outro.trim_s = 0.0
        outro.duration_s = 0.0
    return edl.EditPlan(
        name=f"A/B {combo.label}",
        segments=[short],
        outro=outro,
        logo=replace(source.logo),
        preset=source.preset,
        fit=source.fit,
        fps=source.fps,
        normalize_audio=True,
        target_lufs=source.target_lufs,
        platform=source.platform,
    )


def comparison_filename(combo: Combination, index: int) -> str:
    return f"{index:02d}-{combo.filename_stem}.mp4"


# ---------------------------------------------------------------------- display helpers
def describe(row) -> str:
    bits = [f"{float(row['duration_s'] or 0):.2f}s"]
    if row["aspect"]:
        bits.append(str(row["aspect"]))
    if row["variant"]:
        bits.append(str(row["variant"]))
    return " · ".join(bits)


def tags_of(row) -> list[str]:
    return [tag.strip() for tag in str(row["tags"] or "").split(",") if tag.strip()]


def set_tags(conn, outro_id: str, tags: Iterable[str]):
    cleaned = ", ".join(dict.fromkeys(tag.strip().lower() for tag in tags if tag.strip()))
    return db.update_outro_clip(conn, outro_id, tags=cleaned)


def missing_files(conn, project_id: str) -> list[Any]:
    """Entries whose underlying file has gone away, so the UI can warn instead of failing late."""
    rows = db.list_outro_clips(conn, project_id)
    return [row for row in rows if not Path(str(row["path"])).is_file()]


# ---------------------------------------------------------------------- discovery
def search_roots(conn, project_id: str, extra_dirs: Iterable[Path | str] = ()) -> list[Path]:
    """Folders that may hold outro videos: the studio's own outro folders plus every folder a
    registered outro or preset already points at. Nothing outside these is scanned."""
    from .paths import config_dir, data_dir

    candidates: list[Path] = [
        data_dir() / "outros",
        data_dir() / "outro",
        config_dir() / "outros",
    ]
    for raw in extra_dirs:
        candidates.append(Path(raw).expanduser())
    try:
        for row in db.list_outro_presets(conn):
            path = Path(str(row["outro_path"] or ""))
            if str(row["outro_path"] or ""):
                candidates.append(path.parent)
    except Exception:  # noqa: BLE001 - no presets table on very old catalogues
        pass
    if project_id:
        try:
            for row in db.list_outro_clips(conn, project_id):
                candidates.append(Path(str(row["path"])).parent)
        except Exception:  # noqa: BLE001
            pass
        try:
            for plan_row in edl.list_plans(conn, project_id):
                plan = edl.load_plan(conn, plan_row["id"])
                if plan is not None and plan.outro.path:
                    candidates.append(Path(plan.outro.path).parent)
        except Exception:  # noqa: BLE001 - discovery must never block the library
            pass
    seen: list[Path] = []
    for path in candidates:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            resolved = path
        if resolved not in seen:
            seen.append(resolved)
    return seen


def discover_outros(
    conn,
    project_id: str,
    *,
    extra_dirs: Iterable[Path | str] = (),
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Every outro this project can use, whether or not it is registered yet.

    The union is: library rows (including ones whose file has gone missing), other named
    endings/presets, endings referenced by saved assemblies, and supported video files found in
    the outro folders. Files are only *listed*; nothing is copied, moved, probed or imported here.
    A non-library entry carries ``source`` so the UI can say so before the user picks it.
    """
    entries: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def add(entry: dict[str, Any]) -> None:
        path = str(entry.get("path") or "")
        key = str(Path(path).expanduser()) if path else ""
        if not key or key in seen_paths:
            return
        seen_paths.add(key)
        entry["path"] = path
        entry["name"] = entry.get("name") or Path(path).stem
        entry["exists"] = bool(path) and Path(path).is_file()
        entries.append(entry)

    if project_id:
        try:
            rows = db.list_outro_clips(conn, project_id)
        except Exception:  # noqa: BLE001
            rows = []
        for row in rows:
            add({
                "library_id": str(row["id"]),
                "name": str(row["name"]),
                "path": str(row["path"]),
                "source": "library",
                "variant": str(row["variant"] or ""),
                "tags": str(row["tags"] or ""),
                "favorite": bool(row["favorite"]),
                "duration_s": float(row["duration_s"] or 0.0),
                "width": row["width"],
                "height": row["height"],
                "aspect": str(row["aspect"] or ""),
                "registered": True,
            })
    try:
        presets = db.list_outro_presets(conn)
    except Exception:  # noqa: BLE001
        presets = []
    for row in presets:
        path = str(row["outro_path"] or "")
        if not path or not is_supported(path):
            continue
        add({
            "library_id": "",
            "name": str(row["name"]),
            "path": path,
            "source": "preset",
            "variant": "",
            "tags": "",
            "favorite": False,
            "duration_s": float(row["outro_duration_s"] or 0.0),
            "width": None,
            "height": None,
            "aspect": "",
            "registered": False,
        })
    if project_id:
        try:
            for plan_row in edl.list_plans(conn, project_id):
                plan = edl.load_plan(conn, plan_row["id"])
                if plan is None or not plan.outro.path or not is_supported(plan.outro.path):
                    continue
                add({
                    "library_id": str(plan.outro.library_id or ""),
                    "name": f"{Path(plan.outro.path).stem} ({plan_row['name']})",
                    "path": plan.outro.path,
                    "source": "assembly",
                    "variant": "",
                    "tags": "",
                    "favorite": False,
                    "duration_s": float(plan.outro.duration_s or 0.0),
                    "width": None,
                    "height": None,
                    "aspect": "",
                    "registered": bool(plan.outro.library_id),
                })
        except Exception:  # noqa: BLE001
            pass
    for directory in search_roots(conn, project_id, extra_dirs):
        if not directory.is_dir():
            continue
        try:
            files = sorted(
                (child for child in directory.iterdir() if child.is_file() and is_supported(child)),
                key=lambda item: item.name.lower(),
            )
        except OSError:
            continue
        for file in files:
            add({
                "library_id": "",
                "name": file.stem,
                "path": str(file),
                "source": "discovered",
                "variant": "",
                "tags": "",
                "favorite": False,
                "duration_s": 0.0,
                "width": None,
                "height": None,
                "aspect": "",
                "registered": False,
            })
        if len(entries) >= limit:
            break
    entries.sort(key=lambda entry: (entry.get("source") != "library", str(entry.get("name") or "").lower()))
    return entries[:limit]


SOURCE_LABELS = {
    "library": "library",
    "preset": "named ending (not in library)",
    "assembly": "used by a saved assembly",
    "discovered": "found on disk (not registered)",
}
