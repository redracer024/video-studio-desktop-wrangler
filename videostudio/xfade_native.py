"""Discover which ``xfade`` transitions the installed FFmpeg actually supports.

The library must never advertise an effect the local build cannot render, and it must not
hide one it can. Both directions are solved the same way: ask FFmpeg. ``ffmpeg -h filter=xfade``
prints the ``transition`` option together with every accepted name and its integer id, so the
list is parsed from the real build instead of a hard-coded table.

Discovery is cached on disk keyed by a fingerprint of the build, so opening the browser does
not spawn a process every time, yet upgrading FFmpeg invalidates the cache automatically.

A curated table supplies human-readable labels, categories and descriptions for the effects
that ship today; anything newer falls back to a generated label under "Other native", so a
future FFmpeg upgrade widens the library instead of being ignored.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .paths import cache_dir, toolchain

# ------------------------------------------------------------------------------------- categories
#: Stable ids used by the catalogue, in browsing order.
CATEGORIES: tuple[tuple[str, str], ...] = (
    ("fades", "Fades & dissolves"),
    ("wipes", "Wipes & reveals"),
    ("slides", "Slides & pushes"),
    ("zoom", "Zooms & scales"),
    ("directional", "Directional"),
    ("shape", "Shape & geometry"),
    ("cinematic", "Cinematic"),
    ("digital", "Digital & glitch"),
    ("three_d", "3D & perspective"),
    ("comedy", "Comedy & specialty"),
    ("other", "Other native"),
)

CATEGORY_LABELS: dict[str, str] = dict(CATEGORIES)

#: name -> (label, category, description)
_KNOWN: dict[str, tuple[str, str, str]] = {
    # fades and dissolves
    "fade": ("Cross-fade", "fades", "Dissolve one clip into the next."),
    "dissolve": ("Dissolve", "fades", "Grainy film dissolve."),
    "fadeblack": ("Fade through black", "fades", "Dip through black, the classic scene break."),
    "fadewhite": ("Fade through white", "fades", "Flash through white between scenes."),
    "fadegrays": ("Desaturate", "fades", "Drains colour through the cut."),
    "fadefast": ("Fast fade", "fades", "A fade that completes almost immediately."),
    "fadeslow": ("Slow fade", "fades", "A long fade that lingers on both clips."),
    "distance": ("Distance dissolve", "fades", "Distance-field dissolve."),
    # wipes and reveals
    "wipeleft": ("Wipe left", "wipes", "A hard edge travels left across the frame."),
    "wiperight": ("Wipe right", "wipes", "A hard edge travels right across the frame."),
    "wipeup": ("Wipe up", "wipes", "A hard edge travels upward."),
    "wipedown": ("Wipe down", "wipes", "A hard edge travels downward."),
    "wipetl": ("Wipe from top-left", "wipes", "A hard edge sweeps in from the top-left corner."),
    "wipetr": ("Wipe from top-right", "wipes", "A hard edge sweeps in from the top-right corner."),
    "wipebl": ("Wipe from bottom-left", "wipes", "A hard edge sweeps in from the bottom-left corner."),
    "wipebr": ("Wipe from bottom-right", "wipes", "A hard edge sweeps in from the bottom-right corner."),
    "coverleft": ("Push left", "wipes", "The incoming clip pushes over the outgoing one."),
    "coverright": ("Push right", "wipes", "The incoming clip pushes in from the right."),
    "coverup": ("Push up", "wipes", "The incoming clip pushes in from below."),
    "coverdown": ("Push down", "wipes", "The incoming clip pushes in from above."),
    "revealleft": ("Reveal left", "wipes", "The outgoing clip uncovers the incoming one."),
    "revealright": ("Reveal right", "wipes", "The outgoing clip uncovers to the right."),
    "revealup": ("Reveal up", "wipes", "The outgoing clip uncovers upward."),
    "revealdown": ("Reveal down", "wipes", "The outgoing clip uncovers downward."),
    "smoothleft": ("Smooth slide left", "wipes", "A soft-edged slide to the left."),
    "smoothright": ("Smooth slide right", "wipes", "A soft-edged slide to the right."),
    "smoothup": ("Smooth slide up", "wipes", "A soft-edged slide upward."),
    "smoothdown": ("Smooth slide down", "wipes", "A soft-edged slide downward."),
    # slides and pushes
    "slideleft": ("Slide left", "slides", "The outgoing clip slides away to the left."),
    "slideright": ("Slide right", "slides", "The outgoing clip slides away to the right."),
    "slideup": ("Slide up", "slides", "The outgoing clip slides away upward."),
    "slidedown": ("Slide down", "slides", "The outgoing clip slides away downward."),
    "squeezeh": ("Squeeze horizontally", "slides", "The frame is squeezed shut and reopened."),
    "squeezev": ("Squeeze vertically", "slides", "The frame is squeezed shut vertically."),
    # zooms and scales
    "zoomin": ("Zoom in", "zoom", "The outgoing frame zooms away into the next."),
    # directional
    "diagtl": ("Diagonal from top-left", "directional", "A diagonal edge sweeps from the top-left."),
    "diagtr": ("Diagonal from top-right", "directional", "A diagonal edge sweeps from the top-right."),
    "diagbl": ("Diagonal from bottom-left", "directional", "A diagonal edge sweeps from the bottom-left."),
    "diagbr": ("Diagonal from bottom-right", "directional", "A diagonal edge sweeps from the bottom-right."),
    # shape and geometry
    "circlecrop": ("Circle crop", "shape", "Circular crop swap."),
    "circleopen": ("Circle reveal", "shape", "A circle opens onto the next clip."),
    "circleclose": ("Circle close", "shape", "The clip collapses into a circle."),
    "rectcrop": ("Rectangle reveal", "shape", "A growing rectangle reveals the next clip."),
    "radial": ("Radial sweep", "shape", "A rotational sweep around the centre."),
    "vertopen": ("Vertical open", "shape", "Two halves part vertically onto the next clip."),
    "vertclose": ("Vertical close", "shape", "The frame closes vertically into the cut."),
    "horzopen": ("Horizontal open", "shape", "Two halves part horizontally onto the next clip."),
    "horzclose": ("Horizontal close", "shape", "The frame closes horizontally into the cut."),
    # cinematic
    "hblur": ("Directional blur", "cinematic", "FFmpeg's built-in horizontal blur blend."),
    "hlwind": ("Streak left", "cinematic", "A wind-streak smear travelling left."),
    "hrwind": ("Streak right", "cinematic", "A wind-streak smear travelling right."),
    "vuwind": ("Streak up", "cinematic", "A wind-streak smear travelling upward."),
    "vdwind": ("Streak down", "cinematic", "A wind-streak smear travelling downward."),
    # digital
    "pixelize": ("Pixel dissolve", "digital", "Blocks break the frame apart."),
    "hlslice": ("Slice left", "digital", "Interlaced slices rotate through."),
    "hrslice": ("Slice right", "digital", "Interlaced slices rotate the other way."),
    "vuslice": ("Slice up", "digital", "Interlaced slices travel upward."),
    "vdslice": ("Slice down", "digital", "Interlaced slices travel downward."),
}

_OPTION_RE = re.compile(r"^\s+([A-Za-z_][\w]*)\s+(-?\d+)\s+\S+\s*(.*)$")
_FILTER_RE = re.compile(r"^Filter\s+xfade\b", re.IGNORECASE)


@dataclass(frozen=True)
class NativeTransition:
    """One transition name accepted by this FFmpeg build."""

    name: str
    value: int
    help: str = ""
    label: str = ""
    category: str = "other"
    description: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "help": self.help,
            "label": self.label,
            "category": self.category,
            "description": self.description,
        }


def humanize(name: str) -> str:
    """Readable fallback label for a transition name we have no curated entry for."""
    parts = re.findall(r"[A-Z]?[a-z]+|\d+|^[a-z]+", name)
    text = " ".join(part for part in parts if part) or name
    return text[:1].upper() + text[1:]


def _describe(name: str) -> tuple[str, str, str]:
    known = _KNOWN.get(name)
    if known is not None:
        return known
    return (humanize(name), "other", f"FFmpeg xfade '{name}'.")


def parse_help(text: str) -> list[NativeTransition]:
    """Extract the transition list from ``ffmpeg -h filter=xfade`` output.

    The ``transition`` option is followed by one line per accepted name. Parsing stops as soon
    as a differently typed option (``duration``, ``offset``, ``expr``) starts, so unrelated
    options never leak into the library. ``custom`` (-1) is an expression-based escape hatch
    rather than a ready-made effect and is skipped.
    """
    found: list[NativeTransition] = []
    seen_option = False
    for line in text.splitlines():
        if re.match(r"^\s*transition\s+<int>", line):
            seen_option = True
            continue
        if re.match(r"^\s*(duration|offset|expr)\s+<", line):
            if seen_option:
                break
            continue
        if not seen_option:
            continue
        match = _OPTION_RE.match(line)
        if not match:
            if line.strip() and not line.startswith(" " * 9):
                break
            continue
        name, value, help_text = match.group(1), int(match.group(2)), match.group(3).strip()
        if value < 0:
            continue
        label, category, description = _describe(name)
        found.append(
            NativeTransition(
                name=name,
                value=value,
                help=help_text,
                label=label,
                category=category,
                description=description,
            )
        )
    return found


def build_fingerprint(tools=None) -> str:
    """Short hash identifying this FFmpeg build, used to key the cache."""
    tools = tools or toolchain()
    binary = getattr(tools, "ffmpeg", "ffmpeg")
    try:
        result = subprocess.run(
            [binary, "-version"], capture_output=True, text=True, timeout=60, check=False
        )
        banner = (result.stdout or "").strip().splitlines()
        ident = banner[0] if banner else ""
    except (OSError, subprocess.SubprocessError):
        ident = ""
    if not ident:
        return ""
    return hashlib.sha256(ident.encode("utf-8", "replace")).hexdigest()[:16]


def cache_path() -> Path:
    return cache_dir() / "native-transitions.json"


def clear_cache() -> None:
    cache_path().unlink(missing_ok=True)


def _read_cache(fingerprint: str) -> list[NativeTransition] | None:
    if not fingerprint:
        return None
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("fingerprint") != fingerprint:
        return None
    rows = data.get("transitions")
    if not isinstance(rows, list):
        return None
    out: list[NativeTransition] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            continue
        out.append(
            NativeTransition(
                name=str(row["name"]),
                value=int(row.get("value", 0) or 0),
                help=str(row.get("help", "")),
                label=str(row.get("label", "")),
                category=str(row.get("category", "other")),
                description=str(row.get("description", "")),
            )
        )
    return out or None


def _write_cache(fingerprint: str, rows: list[NativeTransition]) -> None:
    if not fingerprint or not rows:
        return
    target = cache_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fingerprint": fingerprint,
            "transitions": [row.as_dict() for row in rows],
        }
        temp = target.with_name(target.name + ".part")
        temp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        temp.replace(target)
    except OSError:
        pass  # a cache is an optimisation; discovery still works without it


def discover(tools=None, *, refresh: bool = False) -> list[NativeTransition]:
    """Every xfade transition this FFmpeg build accepts (empty when FFmpeg is missing)."""
    tools = tools or toolchain()
    if not getattr(tools, "available", False):
        return []
    fingerprint = build_fingerprint(tools)
    if not refresh:
        cached = _read_cache(fingerprint)
        if cached is not None:
            return cached
    binary = getattr(tools, "ffmpeg", "ffmpeg")
    try:
        result = subprocess.run(
            [binary, "-hide_banner", "-h", "filter=xfade"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    rows = parse_help((result.stdout or "") + (result.stderr or ""))
    _write_cache(fingerprint, rows)
    return rows


def names(tools=None) -> set[str]:
    return {row.name for row in discover(tools)}


def supports(name: str, tools=None) -> bool:
    """True only when the installed FFmpeg can render ``name`` right now."""
    if not name:
        return False
    return name in names(tools)


def summary(tools=None) -> dict[str, Any]:
    """Small report used by settings/about UI and the sample gallery."""
    tools = tools or toolchain()
    rows = discover(tools)
    by_category: dict[str, int] = {}
    for row in rows:
        by_category[row.category] = by_category.get(row.category, 0) + 1
    return {
        "available": bool(getattr(tools, "available", False)),
        "ffmpeg": getattr(tools, "ffmpeg", ""),
        "fingerprint": build_fingerprint(tools),
        "count": len(rows),
        "by_category": by_category,
    }


__all__ = [
    "CATEGORIES",
    "CATEGORY_LABELS",
    "NativeTransition",
    "build_fingerprint",
    "cache_path",
    "clear_cache",
    "discover",
    "humanize",
    "names",
    "parse_help",
    "summary",
    "supports",
]
