"""A reusable transition library built on FFmpeg filter graphs.

Every transition the editor offers is described by exactly one :class:`Transition` record and one
filter-graph builder. The same builder is used everywhere, so what the browser previews is what the
timeline renders:

``Renderer.build``   the real timeline render (``render.py``),
``render_preview``   the animated preview in the transition browser,
``render_sample``    the visual-review clips written by the test suite / ``--samples`` CLI.

Two engines exist:

``xfade``    FFmpeg's native ``xfade``/``acrossfade`` pair. Cheap, exact and smooth, used for every
             standard wipe/slide/dissolve.
``compose``  a hand-built graph for effects ``xfade`` cannot express (motion blur, RGB split,
             glitch, spin, projected 3D cards). The window is assembled from the outgoing tail and
             the incoming head, so durations stay exact.

Overlap accounting is identical for both engines: a transition of length *d* consumes *d* seconds of
the outgoing clip and *d* seconds of the incoming clip, so the timeline shortens by exactly *d*.

Nothing here writes to source media or needs a GPU: every effect is a CPU filter that ships with a
normal FFmpeg build (``xfade``, ``blend``, ``perspective``, ``rotate``, ``zoompan``, ``rgbashift``,
``gblur``, ``eq``).
"""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import xfade_native as _native
from .paths import config_dir, toolchain

# ---------------------------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------------------------

# Browsing order matters: the browser lists categories in this order.
CATEGORIES: dict[str, str] = dict(_native.CATEGORIES)

DIRECTIONS: tuple[str, ...] = ("left", "right", "up", "down")
MIN_DURATION = 0.15
MAX_DURATION = 3.0


@dataclass(frozen=True)
class Transition:
    """One entry in the library.

    ``xfade`` maps a direction (or ``""`` for non-directional) to an FFmpeg ``xfade`` transition
    name. ``compose`` entries leave it empty and are built by :func:`_compose`.
    """

    key: str
    label: str
    category: str
    engine: str = "xfade"
    description: str = ""
    xfade: dict[str, str] = field(default_factory=dict)
    directions: tuple[str, ...] = ()
    default_direction: str = "left"
    default_duration: float = 0.5
    keywords: str = ""

    @property
    def directional(self) -> bool:
        return bool(self.directions)

    @property
    def available(self) -> bool:
        """True when the installed FFmpeg can actually render this effect.

        ``compose`` effects are built from filters this build already needs elsewhere, so they
        are available whenever FFmpeg is; native entries are checked against the real
        ``xfade`` option list so an unsupported name is never offered as working.
        """
        if self.engine == "cut":
            return True
        if self.engine != "xfade":
            return True
        return all(name in native_names() for name in self.xfade.values())

    @property
    def parameters(self) -> tuple[str, ...]:
        """Controls that actually change this effect."""
        if self.engine == "cut":
            return ()
        params = ["duration"]
        if self.directional:
            params.append("direction")
        return tuple(params)

    @property
    def unavailable_reason(self) -> str:
        if self.available:
            return ""
        missing = sorted(name for name in self.xfade.values() if name not in native_names())
        return f"this FFmpeg build has no xfade '{', '.join(missing)}'"

    def xfade_name(self, direction: str = "") -> str:
        if not self.xfade:
            return ""
        if direction and direction in self.xfade:
            return self.xfade[direction]
        return self.xfade.get("") or next(iter(self.xfade.values()))

    def direction_for(self, direction: str = "") -> str:
        if not self.directional:
            return ""
        return direction if direction in self.directions else self.default_direction

    def duration_bounds(self) -> tuple[float, float]:
        return MIN_DURATION, MAX_DURATION


def _family(
    key: str,
    label: str,
    category: str,
    names: dict[str, str],
    description: str,
    *,
    duration: float = 0.6,
    keywords: str = "",
) -> Transition:
    return Transition(
        key=key,
        label=label,
        category=category,
        description=description,
        xfade=dict(names),
        directions=tuple(names),
        default_direction=next(iter(names)),
        default_duration=duration,
        keywords=keywords,
    )


def _single(
    key: str,
    label: str,
    category: str,
    name: str,
    description: str,
    *,
    duration: float = 0.5,
    keywords: str = "",
) -> Transition:
    return Transition(
        key=key,
        label=label,
        category=category,
        description=description,
        xfade={"": name},
        default_duration=duration,
        keywords=keywords,
    )


def _compose(
    key: str,
    label: str,
    category: str,
    description: str,
    *,
    directions: tuple[str, ...] = (),
    duration: float = 0.5,
    keywords: str = "",
) -> Transition:
    return Transition(
        key=key,
        label=label,
        category=category,
        engine="compose",
        description=description,
        directions=directions,
        default_direction=directions[0] if directions else "left",
        default_duration=duration,
        keywords=keywords,
    )


_CURATED: tuple[Transition, ...] = (
    Transition(
        key="none",
        label="Cut (hard)",
        category="fades",
        engine="cut",
        description="No overlap: the next clip starts on a new frame.",
    ),
    _single("fade", "Cross-fade", "fades", "fade", "Dissolve one clip into the next.", duration=0.5, keywords="dissolve blend"),
    _single("fade_black", "Fade through black", "fades", "fadeblack", "Dip through black, the classic scene break.", duration=0.7),
    _single("fade_white", "Fade through white", "fades", "fadewhite", "Flash through white between scenes.", duration=0.7),
    _single("dissolve", "Dissolve", "fades", "dissolve", "Grainy film dissolve."),
    _family("wipe", "Wipe", "wipes", {"left": "wipeleft", "right": "wiperight", "up": "wipeup", "down": "wipedown"}, "A hard edge travels across the frame."),
    _family("slide", "Slide", "slides", {"left": "slideleft", "right": "slideright", "up": "slideup", "down": "slidedown"}, "The outgoing clip slides away, the incoming clip follows."),
    _family("push", "Push", "slides", {"left": "coverleft", "right": "coverright", "up": "coverup", "down": "coverdown"}, "The incoming clip pushes over the outgoing one."),
    _family("reveal", "Reveal", "wipes", {"left": "revealleft", "right": "revealright", "up": "revealup", "down": "revealdown"}, "The outgoing clip uncovers the incoming one."),
    _single("circle_open", "Circle reveal", "shape", "circleopen", "A circle opens onto the next clip."),
    _single("circle_close", "Circle close", "shape", "circleclose", "The clip collapses into a circle."),
    _single("circle_crop", "Circle crop", "shape", "circlecrop", "Circular crop swap."),
    _single("rect_crop", "Rectangle reveal", "shape", "rectcrop", "A growing rectangle reveals the next clip."),
    _single("pixelize", "Pixel dissolve", "digital", "pixelize", "Blocks break the frame apart."),
    _single("radial", "Radial sweep", "shape", "radial", "A rotational sweep around the centre.", duration=0.7),
    _family("smooth", "Smooth slide", "wipes", {"left": "smoothleft", "right": "smoothright", "up": "smoothup", "down": "smoothdown"}, "A soft-edged slide."),
    _single("zoom_in", "Zoom", "zoom", "zoomin", "The outgoing frame zooms away.", duration=0.6),
    _single("blur_h", "Directional blur (native)", "cinematic", "hblur", "FFmpeg's built-in horizontal blur blend.", duration=0.6),
    _single("fade_gray", "Desaturate", "fades", "fadegrays", "Drains colour through the cut.", duration=0.7),
    _single("distance", "Distance", "fades", "distance", "Distance-field dissolve.", duration=0.6),
    _single("squeeze", "Squeeze", "slides", "squeezeh", "Horizontal squeeze.", duration=0.6),
    _family("diagonal", "Diagonal wipe", "directional", {"left": "diagtl", "right": "diagtr", "up": "diagbl", "down": "diagbr"}, "A diagonal edge sweeps the frame."),
    _single("slice", "Slice", "digital", "hlslice", "Interlaced slices rotate through.", duration=0.6),
    # ------------------------------------------------------------------ motion
    _compose("whip", "Whip pan", "cinematic", "Fast pan with a motion-blur ramp: two clips, one camera whip.", directions=DIRECTIONS, duration=0.35, keywords="swish blur speed"),
    _compose("blur_dissolve", "Blur dissolve", "fades", "Both clips soften, then resolve into the new shot.", duration=0.6, keywords="defocus"),
    _compose("zoom_burst", "Zoom burst", "zoom", "The outgoing shot punches in as the new one settles from a wider frame.", duration=0.45),
    _compose("spin", "Spin", "cinematic", "A short rotational whip between shots.", duration=0.45),
    _compose("shake", "Shake", "cinematic", "A handheld jolt on both shots at the cut.", duration=0.3),
    _compose("flash", "Flash", "cinematic", "A white flash hides the cut.", duration=0.35, keywords="strobe cut"),
    _compose("light_wash", "Light wash", "cinematic", "A warm light sweep washes over the cut.", duration=0.5),
    # ------------------------------------------------------------------ stylised
    _compose("rgb_split", "RGB split", "digital", "Chromatic separation snaps the frame apart.", duration=0.4, keywords="chromatic aberration glitch"),
    _compose("glitch", "Glitch", "digital", "Sliced displacement and an invert strobe.", duration=0.45, keywords="datamosh error vhs"),
    _compose("strobe", "Strobe cuts", "digital", "Rapid alternating frames between the two clips.", duration=0.4, keywords="flicker"),
    _compose("vhs", "VHS tape", "digital", "Colour-ghosted tape cut with grain and a tracking wobble.", duration=0.5, keywords="retro analog noise scanline"),
    _compose("kaleido", "Kaleidoscope", "shape", "The next shot arrives mirrored into four tiles through a growing iris.", duration=0.6, keywords="mirror symmetry trippy"),
    # ------------------------------------------------------------------ 3D / depth
    _compose("card_flip", "Card flip", "three_d", "A true perspective flip of the outgoing card onto the incoming one.", directions=DIRECTIONS, duration=0.7, keywords="3d rotate turn"),
    _compose("page_flip", "Page flip", "three_d", "A skewed page turn: one corner leads the fold.", directions=DIRECTIONS, duration=0.8, keywords="3d book paper"),
    _compose("cube_turn", "Cube turn", "three_d", "A cube face turns away, a shaded side passes, the next face arrives.", directions=("left", "right"), duration=0.75, keywords="3d cube rotate carousel"),
    _compose("door_open", "3D doors", "three_d", "Two doors swing open onto the next shot.", duration=0.8, keywords="3d swing"),
    _compose("depth_zoom", "Depth zoom", "three_d", "The camera pushes through the frame into the next shot.", duration=0.7, keywords="3d dolly push"),
    # ------------------------------------------------------------------ comedy / specialty
    _compose("record_scratch", "Record scratch", "comedy", "The shot freezes, drains of colour and hisses, then the next clip lands.", duration=0.6, keywords="freeze funny stop sitcom"),
    _compose("smash_cut", "Smash cut", "comedy", "An abrupt switch with a one-frame white punch.", duration=0.35, keywords="abrupt hard interruption sudden"),
    _compose("blackout", "Sudden blackout", "comedy", "The picture dies to black, then the next scene arrives.", duration=0.55, keywords="dark cut punchline"),
    _compose("signal_loss", "Fake signal loss", "comedy", "Static and colour tearing swallow the outgoing shot before the next one tunes in.", duration=0.6, keywords="tv static lost feed interference"),
    _compose("awkward_pause", "Awkward pause", "comedy", "The frame freezes and creeps forward before the next clip interrupts.", duration=0.9, keywords="hold cringe freeze beat"),
    _compose("reaction_zoom", "Reaction zoom", "comedy", "A dramatic push-in on the outgoing shot before the cut.", duration=0.45, keywords="dramatic punch in comedy"),
    _compose("paper_reveal", "Paper reveal", "comedy", "A skewed sheet sweeps the frame onto the next shot.", duration=0.6, keywords="curtain paper wipe desk"),
    # ------------------------------------------------------------------ extra cinematic / digital
    _compose("film_burn", "Film burn", "cinematic", "A warm burn creeps up the frame as the cut happens.", duration=0.7, keywords="analog heat orange projector"),
    _compose("light_leak", "Light leak", "cinematic", "A warm light leak sweeps across the cut.", duration=0.6, keywords="flare warm analog"),
    _compose("scanline", "Scanlines", "digital", "Moving scanlines roll through the cut.", duration=0.6, keywords="crt monitor retro lines"),
    _compose("static_tv", "Static burst", "digital", "A burst of analogue noise masks the change.", duration=0.5, keywords="noise snow interference"),
)


#: Native names discovered on this machine. ``None`` means "not looked up yet": discovery
#: spawns FFmpeg, so it happens on first use rather than at import time.
_NATIVE_NAMES: set[str] | None = None


def native_names(*, refresh: bool = False) -> set[str]:
    """The ``xfade`` names this FFmpeg build accepts (cached for the process)."""
    global _NATIVE_NAMES
    if _NATIVE_NAMES is None or refresh:
        _NATIVE_NAMES = _native.names()
    return _NATIVE_NAMES


def native_summary() -> dict[str, object]:
    """Counts and build details for the settings/about view and the sample gallery."""
    return _native.summary()


def _humanize(name: str) -> str:
    return _native.humanize(name)


def _catalogue() -> dict[str, Transition]:
    """Curated effects plus every native transition this build actually supports.

    Curated keys win so saved plans keep their names; anything the local FFmpeg offers that
    the curation does not cover is added under its own name, so a newer FFmpeg widens the
    library instead of being silently ignored.
    """
    entries: dict[str, Transition] = {t.key: t for t in _CURATED}
    covered = {name for t in entries.values() for name in t.xfade.values()}
    for name in sorted(_known_native_names()):
        if name in covered:
            continue
        label, category, description = _native_label(name)
        entries[name] = Transition(
            key=name,
            label=label,
            category=category,
            description=description,
            xfade={"": name},
            default_duration=0.6,
            keywords=name,
        )
    return entries


def _known_native_names() -> list[str]:
    """Native names available now, or the full documented set while FFmpeg is unavailable.

    Falling back to the documented set keeps the catalogue and saved plans intact on a machine
    without FFmpeg; those entries report themselves unavailable through ``available``.
    """
    found = native_names()
    if found:
        return list(found)
    return list(_native._KNOWN)


def _native_label(name: str) -> tuple[str, str, str]:
    return _native._describe(name)


TRANSITIONS: dict[str, Transition] = _catalogue()

#: Legacy keys written by earlier builds (``xf_wipebl``), resolved to today's names.
_LEGACY_PREFIX = "xf_"


def __getattr__(name: str):
    """Expose ``XFADE_NAMES`` as a live view of what this FFmpeg build supports.

    Older builds of this module shipped a hard-coded tuple under that name. Keeping the name
    alive (but computed) means callers cannot accidentally treat a stale list as the truth.
    """
    if name == "XFADE_NAMES":
        return tuple(sorted(native_names()))
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def resolve(key: str) -> str:
    """Map a key from any build generation onto today's key."""
    key = key or ""
    if key in TRANSITIONS:
        return key
    if key.startswith(_LEGACY_PREFIX) and key[len(_LEGACY_PREFIX):] in TRANSITIONS:
        return key[len(_LEGACY_PREFIX):]
    return key


def get(key: str) -> Transition:
    """Look a transition up, falling back to a hard cut for unknown/legacy values."""
    return TRANSITIONS.get(resolve(key), TRANSITIONS["none"])


def exists(key: str) -> bool:
    return resolve(key) in TRANSITIONS


def items(category: str | None = None, *, include_unavailable: bool = False) -> list[Transition]:
    """The library, minus anything this FFmpeg cannot render.

    ``include_unavailable`` exists for diagnostics and the sample gallery's coverage report;
    the browser never offers an unsupported effect as if it worked.
    """
    entries = [
        t
        for t in TRANSITIONS.values()
        if (category is None or t.category == category)
        and (include_unavailable or t.available)
    ]
    order = list(CATEGORIES)
    return sorted(
        entries,
        key=lambda t: (order.index(t.category) if t.category in order else len(order), t.label.lower()),
    )


def categories() -> list[tuple[str, str]]:
    """Categories that currently contain at least one usable effect."""
    present = {t.category for t in items()}
    return [(key, label) for key, label in CATEGORIES.items() if key in present]


def search(text: str, category: str | None = None) -> list[Transition]:
    needle = (text or "").strip().lower()
    entries = items(category)
    if not needle:
        return entries
    tokens = [token for token in needle.replace("_", " ").split() if token]

    def matches(entry: Transition) -> bool:
        haystack = " ".join(
            (entry.label, entry.key, entry.description, entry.keywords, *entry.xfade.values())
        ).lower()
        return all(token in haystack for token in tokens)

    return [entry for entry in entries if matches(entry)]


def label_for(key: str, direction: str = "") -> str:
    entry = get(key)
    resolved = entry.direction_for(direction)
    return f"{entry.label} ({resolved})" if resolved else entry.label


def short_label(key: str, direction: str = "") -> str:
    entry = get(key)
    if entry.engine == "cut":
        return "cut"
    resolved = entry.direction_for(direction)
    return f"{entry.label} {resolved}" if resolved else entry.label


# ---------------------------------------------------------------------------------------------
# Duration maths
# ---------------------------------------------------------------------------------------------


def clamp_duration(key: str, duration: float, a_duration: float, b_duration: float) -> float:
    """Longest safe overlap: never more than half of either adjacent clip."""
    entry = get(key)
    if entry.engine == "cut":
        return 0.0
    limit = min(max(0.0, a_duration), max(0.0, b_duration)) / 2.0
    wanted = max(0.0, float(duration if duration is not None else entry.default_duration))
    return round(min(wanted, limit), 3)


@dataclass(frozen=True)
class Boundary:
    """A configured transition between two clips."""

    key: str = "none"
    duration: float = 0.5
    direction: str = ""

    @property
    def entry(self) -> Transition:
        return get(self.key)

    @property
    def is_cut(self) -> bool:
        return self.entry.engine == "cut" or self.duration <= 0.01

    def label(self) -> str:
        return label_for(self.key, self.direction)


def boundary_for(key: str, duration: float, direction: str = "") -> Boundary:
    entry = get(key)
    if entry.engine == "cut":
        return Boundary("none", 0.0, "")
    return Boundary(entry.key, max(0.0, float(duration)), entry.direction_for(direction))


# ---------------------------------------------------------------------------------------------
# Filter graph construction
# ---------------------------------------------------------------------------------------------


@dataclass
class _Graph:
    width: int
    height: int
    fps: int
    duration: float
    direction: str = "left"
    tag: str = "t"
    lines: list[str] = field(default_factory=list)
    _count: int = 0

    def label(self, prefix: str = "") -> str:
        self._count += 1
        return f"{prefix or self.tag}{self._count}"

    def add(self, line: str) -> None:
        self.lines.append(line)

    @property
    def d(self) -> float:
        return max(0.05, self.duration)

    def solid(self, colour: str, duration: float | None = None, prefix: str = "sl") -> str:
        out = self.label(prefix)
        length = self.d if duration is None else max(0.03, duration)
        self.add(
            f"color=c={colour}:s={self.width}x{self.height}:r={self.fps}:d={length:.3f},"
            f"format=yuv420p[{out}]"
        )
        return out

    def black(self, duration: float | None = None, prefix: str = "blk") -> str:
        return self.solid("black", duration, prefix)

    def white(self, duration: float | None = None, prefix: str = "wht") -> str:
        return self.solid("white", duration, prefix)


def new_graph(
    width: int,
    height: int,
    fps: int,
    duration: float = 0.0,
    direction: str = "left",
    *,
    tag: str = "t",
    lines: list[str] | None = None,
) -> _Graph:
    """Create a filter-graph builder, optionally appending to an existing list of lines."""
    graph = _Graph(width, height, fps, duration, direction, tag=tag)
    if lines is not None:
        graph.lines = lines
    return graph


def _progress(graph: _Graph) -> str:
    """Lower-case ``t``: what crop/rotate/eq expressions expect."""
    return f"(t/{graph.d:.3f})"


def _clock(graph: _Graph) -> str:
    """Upper-case ``T``: what blend expressions expect."""
    return f"(T/{graph.d:.3f})"


def _smoothstep(expression: str) -> str:
    return f"({expression})*({expression})*(3-2*({expression}))"


def _quad_horizontal(amount: str, width: int, height: int) -> str:
    return (
        f"x0='{width}/2-{width}/2*({amount})':x1='{width}/2+{width}/2*({amount})':y0=0:y1=0:"
        f"x2='{width}/2-{width}/2*({amount})':y2={height}:x3='{width}/2+{width}/2*({amount})':y3={height}"
    )


def _quad_vertical(amount: str, width: int, height: int) -> str:
    return (
        f"x0=0:x1={width}:y0='{height}/2-{height}/2*({amount})':y1='{height}/2-{height}/2*({amount})':"
        f"x2=0:x3={width}:y2='{height}/2+{height}/2*({amount})':y3='{height}/2+{height}/2*({amount})'"
    )


def _add_blend(graph: _Graph, a: str, b: str, expression: str, out: str) -> str:
    """Blend two streams with a per-frame expression (``A`` out, ``B`` in, ``T`` seconds).

    Both inputs are converted to ``gbrp`` first: blend expressions address pixels by plane
    coordinate, and subsampled chroma would shift the mask edges.
    """
    first, second = graph.label("ba"), graph.label("bb")
    graph.add(f"[{a}]format=gbrp[{first}]")
    graph.add(f"[{b}]format=gbrp[{second}]")
    graph.add(f"[{first}][{second}]blend=all_expr='{expression}'[{out}]")
    return out


def _add_cross(graph: _Graph, a: str, b: str, weight: str, out: str) -> str:
    return _add_blend(graph, a, b, f"A*(1-({weight}))+B*({weight})", out)


def _mask_band(graph: _Graph, label: str, low: str, high: str, duration: float | None = None) -> str:
    """Keep only the columns between ``low`` and ``high`` (expressions may use ``T``)."""
    black = graph.black(duration=duration, prefix="mb")
    return _add_blend(graph, label, black, f"A*between(X,{low},{high})", graph.label("mk"))


def _mask_cross(graph: _Graph, label: str, top: str, bottom: str, duration: float | None = None) -> str:
    black = graph.black(duration=duration, prefix="mc")
    return _add_blend(graph, label, black, f"A*between(Y,{top},{bottom})", graph.label("mk"))


def _push_stage(graph: _Graph, a: str, b: str) -> str:
    """Assemble both clips side by side and crop a moving window across them."""
    w, h, d = graph.width, graph.height, graph.d
    direction = graph.direction
    if direction in ("left", "right"):
        a_x = 0 if direction == "left" else w
        b_x = w if direction == "left" else 0
        window = f"{w}*(t/{d:.3f})" if direction == "left" else f"{w}*(1-t/{d:.3f})"
        padded = graph.label("pd")
        graph.add(f"[{a}]pad={2 * w}:{h}:{a_x}:0:color=black[{padded}]")
        joined = graph.label("jn")
        graph.add(f"[{padded}][{b}]overlay={b_x}:0:shortest=1[{joined}]")
        cropped = graph.label("cr")
        graph.add(f"[{joined}]crop={w}:{h}:x='{window}':y=0[{cropped}]")
        return cropped
    a_y = 0 if direction == "down" else h
    b_y = h if direction == "down" else 0
    window = f"{h}*(1-t/{d:.3f})" if direction == "down" else f"{h}*(t/{d:.3f})"
    padded = graph.label("pd")
    graph.add(f"[{a}]pad={w}:{2 * h}:0:{a_y}:color=black[{padded}]")
    joined = graph.label("jn")
    graph.add(f"[{padded}][{b}]overlay=0:{b_y}:shortest=1[{joined}]")
    cropped = graph.label("cr")
    graph.add(f"[{joined}]crop={w}:{h}:x=0:y='{window}'[{cropped}]")
    return cropped


def _zoom(graph: _Graph, label: str, start: float, end: float) -> str:
    w, h = graph.width, graph.height
    frames = max(2, int(round(graph.d * graph.fps)))
    out = graph.label("zp")
    graph.add(
        f"[{label}]zoompan=z='{start:.3f}+({end - start:.3f})*(on/{frames})':"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={graph.fps}[{out}]"
    )
    return out


def _rotate(graph: _Graph, label: str, degrees: float) -> str:
    w, h = graph.width, graph.height
    # Cover the corners: a WxH frame rotated by θ needs this much extra frame.
    angle = math.radians(abs(degrees))
    cover = max(
        (w * math.cos(angle) + h * math.sin(angle)) / w,
        (w * math.sin(angle) + h * math.cos(angle)) / h,
    )
    out = graph.label("rt")
    graph.add(
        f"[{label}]scale={int(w * cover) + 2}:{int(h * cover) + 2},setsar=1,"
        f"rotate=a='{math.radians(degrees):.4f}*sin(PI*t/{graph.d:.3f})':fillcolor=black,"
        f"crop={w}:{h}[{out}]"
    )
    return out


def _card_half(
    graph: _Graph,
    source: str,
    *,
    start: float,
    length: float,
    growing: bool,
    page: bool,
    tag: str,
    floor: float = 0.0,
) -> str:
    """One half of a projected card turn, masked to the visible card.

    ``floor`` keeps a growing card from collapsing to a hairline: the next face keeps a thin
    leading edge, so a cube side gives way to the shot behind it instead of a black frame.
    """
    w, h = graph.width, graph.height
    frames = max(1, int(round(max(0.03, length) * graph.fps)))
    trimmed = graph.label(f"{tag}h")
    graph.add(
        f"[{source}]trim=start={start:.3f}:end={start + length:.3f},"
        f"setpts=PTS-STARTPTS[{trimmed}]"
    )

    def clamp(expression: str) -> str:
        return f"max({floor:.3f}\\,{expression})" if floor else expression

    # perspective evaluates per frame against ``on``; eq and blend expressions use time instead.
    shape = clamp(f"abs(sin(on/{frames}*PI/2))" if growing else f"abs(cos(on/{frames}*PI/2))")
    timed = clamp(
        f"abs(sin(t/{max(0.03, length):.3f}*PI/2))"
        if growing
        else f"abs(cos(t/{max(0.03, length):.3f}*PI/2))"
    )
    clocked = clamp(
        f"abs(sin(T/{max(0.03, length):.3f}*PI/2))"
        if growing
        else f"abs(cos(T/{max(0.03, length):.3f}*PI/2))"
    )
    quad = (
        _quad_horizontal(shape, w, h)
        if graph.direction in ("left", "right")
        else _quad_vertical(shape, w, h)
    )
    projected = graph.label(f"{tag}p")
    graph.add(
        f"[{trimmed}]scale={w}:{h},setsar=1,fps={graph.fps},format=gbrp,"
        f"perspective=sense=destination:eval=frame:interpolation=cubic:{quad}[{projected}]"
    )
    shade = graph.label(f"{tag}s")
    sign = "1" if growing else "-1"
    graph.add(
        f"[{projected}]eq=brightness='0.34*{sign}*(1-({timed}))':eval=frame[{shade}]"
    )
    skew = f"{w}*0.16*(1-({clocked}))" if page else "0"
    if graph.direction in ("left", "right"):
        base = f"{w}"
        offset = f"({skew})*(2*Y/{h}-1)"
        low = f"({base}/2-{base}/2*({clocked})+{offset})"
        high = f"({base}/2+{base}/2*({clocked})+{offset})"
        return _mask_band(graph, shade, low, high, duration=length)
    base = f"{h}"
    offset = f"({skew})*(2*X/{w}-1)"
    low = f"({base}/2-{base}/2*({clocked})+{offset})"
    high = f"({base}/2+{base}/2*({clocked})+{offset})"
    return _mask_cross(graph, shade, low, high, duration=length)


def _side_panel(graph: _Graph, length: float, colour: str = "0x3a3d52") -> str:
    """A dark cube side that widens from nothing to full frame."""
    w, h = graph.width, graph.height
    frames = max(1, int(round(max(0.03, length) * graph.fps)))
    panel = graph.solid(colour, duration=length, prefix="pn")
    span = max(0.03, length)
    low = f"({w}/2-{w}/2*(T/{span:.3f}))"
    high = f"({w}/2+{w}/2*(T/{span:.3f}))"
    masked = _mask_band(graph, panel, low, high, duration=length)
    lit = graph.label("pnl")
    graph.add(
        f"[{masked}]eq=brightness='0.22*(1-(t/{span:.3f}))':eval=frame,"
        f"drawbox=x=0:y=0:w=iw:h=2:color=0x7a7f9c@0.9:t=fill[{lit}]"
    )
    return lit


def _compose(key: str, graph: _Graph, a: str, b: str) -> str:
    """Build the transition window between two equal-length normalised clips."""
    w, h, d, fps = graph.width, graph.height, graph.d, graph.fps
    p = _progress(graph)
    clock = _clock(graph)
    smooth = _smoothstep(clock)
    out = graph.label("out")

    if key == "whip":
        joined = _push_stage(graph, a, b)
        sharp, blurred = graph.label("sh"), graph.label("bl")
        sigma = max(6.0, min(w, h) / 26.0)
        ramp = f"0.85*sin(PI*T/{d:.3f})"
        graph.add(f"[{joined}]split[{sharp}][{blurred}]")
        graph.add(f"[{blurred}]gblur=sigma={sigma:.1f}:steps=2[{blurred}b]")
        _add_cross(graph, sharp, f"{blurred}b", ramp, out)
        return out

    if key == "blur_dissolve":
        sigma = max(8.0, min(w, h) / 22.0)
        a_blur, b_blur = graph.label("ab"), graph.label("bb")
        graph.add(f"[{a}]gblur=sigma={sigma:.1f}:steps=2[{a_blur}]")
        graph.add(f"[{b}]gblur=sigma={sigma:.1f}:steps=2[{b_blur}]")
        _add_cross(graph, a_blur, b_blur, smooth, out)
        return out

    if key == "zoom_burst":
        za = _zoom(graph, a, 1.0, 1.45)
        zb = _zoom(graph, b, 1.6, 1.0)
        weight = _smoothstep(f"min(1,max(0,({clock}-0.1)/0.8))")
        _add_cross(graph, za, zb, weight, out)
        return out

    if key == "depth_zoom":
        za = _zoom(graph, a, 1.0, 2.0)
        zb = _zoom(graph, b, 2.2, 1.0)
        _add_cross(graph, za, zb, smooth, out)
        return out

    if key == "spin":
        ra, rb = _rotate(graph, a, 22.0), _rotate(graph, b, -22.0)
        _add_cross(graph, ra, rb, smooth, out)
        return out

    if key == "shake":
        ja, jb = graph.label("ja"), graph.label("jb")
        for label, source, seed_x, seed_y in ((ja, a, 1, 2), (jb, b, 3, 4)):
            graph.add(
                f"[{source}]scale={int(w * 1.08)}:{int(h * 1.08)},setsar=1,"
                f"crop={w}:{h}:x='{int(w * 0.04)}+random({seed_x})*{max(2, int(w * 0.03))}':"
                f"y='{int(h * 0.04)}+random({seed_y})*{max(2, int(h * 0.03))}'[{label}]"
            )
        _add_cross(graph, ja, jb, f"min(1,max(0,{clock}*3))", out)
        return out

    if key == "flash":
        crossed = graph.label("cx")
        _add_cross(graph, a, b, f"min(1,max(0,({clock}-0.15)/0.7))", crossed)
        white = graph.white()
        _add_blend(
            graph, crossed, white,
            f"A+(255-A)*0.9*pow(sin(PI*T/{d:.3f})\\,3)", out,
        )
        return out

    if key == "light_wash":
        crossed = graph.label("cx")
        _add_cross(graph, a, b, smooth, crossed)
        wash = graph.solid("0xffd9a0", prefix="wa")
        _add_blend(graph, crossed, wash, f"A+(B-A)*0.55*sin(PI*T/{d:.3f})", out)
        return out

    if key == "rgb_split":
        crossed = graph.label("cx")
        _add_cross(graph, a, b, smooth, crossed)
        shift = max(4, int(w * 0.035))
        plain, shifted = graph.label("rs"), graph.label("rg")
        graph.add(f"[{crossed}]split[{plain}][{shifted}]")
        graph.add(f"[{shifted}]rgbashift=rh={shift}:bh=-{shift}[{shifted}b]")
        ramp = f"0.9*sin(PI*T/{d:.3f})"
        _add_cross(graph, plain, f"{shifted}b", ramp, out)
        return out

    if key == "glitch":
        crossed = graph.label("cx")
        _add_cross(graph, a, b, f"min(1,max(0,({clock}-0.25)/0.5))", crossed)
        band_h = max(2, h // 5)
        current = crossed
        for offset, seed in ((0, 1), (band_h * 3, 5)):
            base, sliced = graph.label("gb"), graph.label("gs")
            graph.add(f"[{current}]split[{base}][{sliced}]")
            graph.add(f"[{sliced}]crop={w}:{band_h}:0:{offset}[{sliced}b]")
            shifted = graph.label("gc")
            jitter = max(6, int(w * 0.06))
            graph.add(
                f"[{base}][{sliced}b]overlay=x='random({seed})*{jitter}-{jitter // 2}':"
                f"y={offset}:enable='between(t,{d * 0.2:.3f},{d * 0.8:.3f})'[{shifted}]"
            )
            current = shifted
        graph.add(f"[{current}]negate=enable='between(t,{d * 0.45:.3f},{d * 0.55:.3f})'[{out}]")
        return out

    if key == "strobe":
        _add_blend(graph, a, b, "if(lt(mod(N\\,2)\\,1)\\,A\\,B)", out)
        return out

    if key == "vhs":
        # A tape cut: colour separation ghosts, grain and a vertical tracking wobble.
        crossed = graph.label("cx")
        _add_cross(graph, a, b, f"min(1,max(0,({clock}-0.2)/0.6))", crossed)
        plain, ghosted = graph.label("vp"), graph.label("vg")
        ghost = max(3, int(w * 0.012))
        graph.add(f"[{crossed}]split[{plain}][{ghosted}]")
        graph.add(
            f"[{ghosted}]rgbashift=rh=-{ghost}:bh={ghost},noise=alls=16:allf=t+u,"
            f"eq=saturation=0.8:contrast=1.08[{ghosted}b]"
        )
        mixed = graph.label("vm")
        _add_cross(graph, plain, f"{ghosted}b", "0.75", mixed)
        wobble = max(1, int(h * 0.012))
        graph.add(
            f"[{mixed}]scale={w}:{h + 2 * wobble},setsar=1,"
            f"crop={w}:{h}:x=0:y='{wobble}+{wobble}*sin(t*{max(8.0, d * 40):.1f})'[{out}]"
        )
        return out

    if key == "kaleido":
        # The incoming shot is mirrored into four tiles and opens through a growing iris.
        quadrant_w, quadrant_h = w // 2, h // 2
        top, flip = graph.label("kt"), graph.label("kf")
        graph.add(f"[{b}]crop={quadrant_w}:{quadrant_h}:0:0,split[{top}][{flip}]")
        graph.add(f"[{flip}]hflip[{flip}h]")
        band = graph.label("kb")
        graph.add(f"[{top}][{flip}h]hstack=inputs=2[{band}]")
        upper, lower = graph.label("ku"), graph.label("kl")
        graph.add(f"[{band}]split[{upper}][{lower}]")
        graph.add(f"[{lower}]vflip[{lower}v]")
        tiles = graph.label("kk")
        graph.add(f"[{upper}][{lower}v]vstack=inputs=2,scale={w}:{h},setsar=1[{tiles}]")
        radius = f"{max(w, h) * 0.75:.1f}*(T/{d:.3f})"
        _add_blend(
            graph,
            a,
            tiles,
            f"if(lt(hypot(X-{w}/2\\,Y-{h}/2)\\,{radius})\\,B\\,A)",
            out,
        )
        return out

    if key in ("card_flip", "page_flip"):
        page = key == "page_flip"
        first = _card_half(graph, a, start=0.0, length=d / 2, growing=False, page=page, tag="cf", floor=0.02)
        second = _card_half(
            graph, b, start=d / 2, length=d / 2, growing=True, page=page, tag="cg", floor=0.04
        )
        graph.add(f"[{first}][{second}]concat=n=2:v=1:a=0[{out}]")
        return out

    if key == "cube_turn":
        shrink = d * 0.42
        side = d * 0.16
        grow = d - shrink - side
        first = _card_half(graph, a, start=0.0, length=shrink, growing=False, page=False, tag="cb")
        panel = _side_panel(graph, side)
        second = _card_half(
            graph, b, start=shrink + side, length=grow, growing=True, page=False, tag="cc", floor=0.05
        )
        graph.add(f"[{first}][{panel}][{second}]concat=n=3:v=1:a=0[{out}]")
        return out

    if key == "door_open":
        left, right = graph.label("dl"), graph.label("dr")
        graph.add(f"[{a}]split[{left}][{right}]")
        frames = max(2, int(round(d * fps)))
        shape = f"abs(cos(on/{frames}*PI/2))"
        timed = f"abs(cos(t/{d:.3f}*PI/2))"
        amount = f"abs(cos(T/{d:.3f}*PI/2))"
        # Each half of the outgoing frame is projected into the shrinking gap on that side;
        # the incoming shot shows through everywhere the doors are not.
        graph.add(
            f"[{left}]format=gbrp,perspective=sense=destination:eval=frame:interpolation=cubic:"
            f"x0=0:x1='{w}/2*({shape})':y0=0:y1=0:"
            f"x2=0:x3='{w}/2*({shape})':y2={h}:y3={h}[{left}p]"
        )
        graph.add(
            f"[{left}p]eq=brightness='-0.3*(1-({timed}))':eval=frame[{left}s]"
        )
        graph.add(
            f"[{right}]format=gbrp,perspective=sense=destination:eval=frame:interpolation=cubic:"
            f"x0='{w}-{w}/2*({shape})':x1={w}:y0=0:y1=0:"
            f"x2='{w}-{w}/2*({shape})':x3={w}:y2={h}:y3={h}[{right}p]"
        )
        graph.add(
            f"[{right}p]eq=brightness='-0.3*(1-({timed}))':eval=frame[{right}s]"
        )
        _add_blend(
            graph, b, f"{left}s", f"if(lt(X\\,{w}/2*({amount}))\\,B\\,A)", f"{left}h"
        )
        _add_blend(
            graph,
            f"{left}h",
            f"{right}s",
            f"if(gt(X\\,{w}-{w}/2*({amount}))\\,B\\,A)",
            out,
        )
        return out

    # ---------------------------------------------------------------- comedy / specialty
    if key == "record_scratch":
        # The outgoing shot drains of colour and hisses (a scratched still), then the cut lands.
        jitter = max(2, w // 120)
        noisy = graph.label("rn")
        graph.add(
            f"[{a}]scale={int(w * 1.06)}:{int(h * 1.06)},setsar=1,"
            f"eq=saturation=0.15:contrast=1.12,noise=alls=26:allf=t,"
            f"crop={w}:{h}:x='{jitter}+random(7)*{jitter}':y='{jitter}+random(9)*{jitter}'[{noisy}b]"
        )
        crossed = graph.label("rx")
        _add_cross(graph, f"{noisy}b", b, f"min(1,max(0,({clock}-0.55)/0.3))", crossed)
        hiss = graph.white()
        _add_blend(
            graph, crossed, hiss,
            f"A+(B-A)*0.3*between(T,{d * 0.55:.3f},{d * 0.66:.3f})", out,
        )
        return out

    if key == "smash_cut":
        # One frame of white at the switch, then the new shot is simply there.
        crossed = graph.label("sc")
        _add_cross(graph, a, b, f"if(gt({clock}\\,0.14)\\,1\\,0)", crossed)
        punch = graph.white()
        _add_blend(
            graph, crossed, punch,
            f"A+(B-A)*0.85*pow(max(0\\,1-abs(T/{d:.3f}-0.16)*9)\\,2)", out,
        )
        return out

    if key == "blackout":
        dark = graph.black()
        dimmed = graph.label("bo")
        _add_cross(graph, a, dark, f"min(1,max(0,{clock}/0.3))", dimmed)
        _add_cross(graph, dimmed, b, f"min(1,max(0,({clock}-0.62)/0.28))", out)
        return out

    if key == "signal_loss":
        # The clean feed and the torn feed are two branches of one split.
        clean, scratched = graph.label("cl"), graph.label("sg")
        graph.add(f"[{a}]split[{clean}][{scratched}]")
        graph.add(
            f"[{scratched}]noise=alls=46:allf=t+u,rgbashift=rh={max(4, w // 90)}:bh=-{max(4, w // 90)},"
            f"eq=saturation=0.2:contrast=1.2[{scratched}b]"
        )
        torn = graph.label("st")
        _add_cross(graph, clean, f"{scratched}b", f"min(1,max(0,{clock}/0.22))", torn)
        _add_cross(graph, torn, b, f"min(1,max(0,({clock}-0.72)/0.28))", out)
        return out

    if key == "awkward_pause":
        # Hold the last frame of the outgoing clip for the whole window, then jump straight in.
        # tpad extends the stream, so the result is trimmed back to exactly the window length:
        # a longer stream would break the surrounding concat maths.
        frozen = graph.label("ap")
        graph.add(
            f"[{a}]tpad=stop_mode=clone:stop_duration={d:.3f},"
            f"trim=start=0:end={d:.3f},setpts=PTS-STARTPTS[{frozen}]"
        )
        creeping = _zoom(graph, frozen, 1.01, 1.1)
        _add_cross(graph, creeping, b, f"min(1,max(0,({clock}-0.84)/0.16))", out)
        return out

    if key == "reaction_zoom":
        push = _zoom(graph, a, 1.0, 1.38)
        _add_cross(graph, push, b, f"min(1,max(0,({clock}-0.48)/0.32))", out)
        return out

    if key == "paper_reveal":
        # A skewed paper edge sweeps from the top-left corner to the bottom-right.
        _add_blend(
            graph, a, b,
            f"if(lt(X/{w}+0.3*Y/{h}\\,{clock}*1.5)\\,B\\,A)", out,
        )
        return out

    # ---------------------------------------------------------------- extra cinematic / digital
    if key == "film_burn":
        crossed = graph.label("fb")
        _add_cross(graph, a, b, smooth, crossed)
        burn = graph.solid("0xff8a2b", prefix="br")
        band = f"(Y/{h:.1f}+0.5*T/{d:.3f})"
        _add_blend(
            graph, crossed, burn,
            f"A+(B-A)*between({band}\\,0.70\\,0.96)*0.92", out,
        )
        return out

    if key == "light_leak":
        crossed = graph.label("ll")
        _add_cross(graph, a, b, smooth, crossed)
        leak = graph.solid("0xffd2a6", prefix="lk")
        sweep = f"(X/{w:.1f}-T/{d:.3f})"
        _add_blend(
            graph, crossed, leak,
            f"A+(B-A)*0.5*between({sweep}\\,0.45\\,0.95)", out,
        )
        return out

    if key == "scanline":
        crossed = graph.label("sn")
        _add_cross(graph, a, b, smooth, crossed)
        dark = graph.black()
        line = f"mod(Y+T*{max(24.0, h * 2.4):.1f}\\,9)"
        _add_blend(graph, crossed, dark, f"A*(0.68+0.32*between({line}\\,0\\,3))", out)
        return out

    if key == "static_tv":
        crossed = graph.label("tv")
        _add_cross(graph, a, b, f"min(1,max(0,({clock}-0.3)/0.4))", crossed)
        plain, snowy = graph.label("tp"), graph.label("tn")
        graph.add(f"[{crossed}]split[{plain}][{snowy}]")
        graph.add(f"[{snowy}]noise=alls=54:allf=t+u,eq=saturation=0.1[{snowy}b]")
        _add_cross(graph, plain, f"{snowy}b", f"0.85*sin(PI*T/{d:.3f})", out)
        return out

    # Unknown compose key: cross-fade rather than fail the render.
    _add_cross(graph, a, b, smooth, out)
    return out


# ---------------------------------------------------------------------------------------------
# Boundary application (shared by the renderer and previews)
# ---------------------------------------------------------------------------------------------


def apply_boundary(
    graph: _Graph,
    boundary: Boundary,
    a_video: str,
    a_audio: str,
    a_duration: float,
    b_video: str,
    b_audio: str,
    b_duration: float,
) -> tuple[str, str, float]:
    """Join two normalised streams. Returns ``(video_label, audio_label, duration)``."""
    entry = boundary.entry
    if entry.engine == "cut" or boundary.duration <= 0.01:
        out_v, out_a = graph.label("cv"), graph.label("ca")
        graph.add(f"[{a_video}][{a_audio}][{b_video}][{b_audio}]concat=n=2:v=1:a=1[{out_v}][{out_a}]")
        return out_v, out_a, a_duration + b_duration

    overlap = max(0.05, min(boundary.duration, a_duration, b_duration))
    out_v, out_a = graph.label("tv"), graph.label("ta")

    if entry.engine == "xfade":
        graph.add(
            f"[{a_video}][{b_video}]xfade=transition={entry.xfade_name(boundary.direction)}:"
            f"duration={overlap:.3f}:offset={max(0.0, a_duration - overlap):.3f}[{out_v}]"
        )
        graph.add(f"[{a_audio}][{b_audio}]acrossfade=d={overlap:.3f}:c1=tri:c2=tri[{out_a}]")
        return out_v, out_a, a_duration + b_duration - overlap

    # ---------------------------------------------------------------- compose
    head_a, tail_a = graph.label("wa"), graph.label("wt")
    head_b, tail_b = graph.label("wb"), graph.label("wu")
    graph.add(f"[{a_video}]split[{head_a}][{tail_a}]")
    graph.add(
        f"[{head_a}]trim=start=0:end={max(0.0, a_duration - overlap):.3f},"
        f"setsar=1,setpts=PTS-STARTPTS[{head_a}t]"
    )
    graph.add(
        f"[{tail_a}]trim=start={max(0.0, a_duration - overlap):.3f}:end={a_duration:.3f},"
        f"setsar=1,setpts=PTS-STARTPTS[{tail_a}t]"
    )
    graph.add(f"[{b_video}]split[{head_b}][{tail_b}]")
    graph.add(
        f"[{head_b}]trim=start=0:end={overlap:.3f},setsar=1,setpts=PTS-STARTPTS[{head_b}t]"
    )
    graph.add(f"[{tail_b}]trim=start={overlap:.3f},setsar=1,setpts=PTS-STARTPTS[{tail_b}t]")

    window = new_graph(
        graph.width,
        graph.height,
        graph.fps,
        overlap,
        boundary.direction,
        tag=f"b{graph._count}{entry.key[:2]}",
        lines=graph.lines,
    )
    composed = _compose(entry.key, window, f"{tail_a}t", f"{head_b}t")
    # concat needs one pixel format; the effect graphs work in gbrp.
    graph.add(f"[{composed}]format=yuv420p[{composed}y]")
    graph.add(f"[{head_a}t][{composed}y][{tail_b}t]concat=n=3:v=1:a=0[{out_v}]")

    a_head, a_tail = graph.label("aha"), graph.label("ata")
    b_head, b_tail = graph.label("ahb"), graph.label("atb")
    graph.add(f"[{a_audio}]asplit[{a_head}][{a_tail}]")
    graph.add(
        f"[{a_head}]atrim=start=0:end={max(0.0, a_duration - overlap):.3f},"
        f"asetpts=PTS-STARTPTS[{a_head}t]"
    )
    graph.add(
        f"[{a_tail}]atrim=start={max(0.0, a_duration - overlap):.3f}:end={a_duration:.3f},"
        f"asetpts=PTS-STARTPTS[{a_tail}t]"
    )
    graph.add(f"[{b_audio}]asplit[{b_head}][{b_tail}]")
    graph.add(f"[{b_head}]atrim=start=0:end={overlap:.3f},asetpts=PTS-STARTPTS[{b_head}t]")
    graph.add(f"[{b_tail}]atrim=start={overlap:.3f},asetpts=PTS-STARTPTS[{b_tail}t]")
    graph.add(
        f"[{a_tail}t][{b_head}t]acrossfade=d={overlap:.3f}:c1=tri:c2=tri[{out_a}x]"
    )
    graph.add(f"[{a_head}t][{out_a}x][{b_tail}t]concat=n=3:v=0:a=1[{out_a}]")
    return out_v, out_a, a_duration + b_duration - overlap


# ---------------------------------------------------------------------------------------------
# Saved favourites and custom presets
# ---------------------------------------------------------------------------------------------

PREFS_FILE = "transitions.json"


@dataclass
class Preset:
    name: str
    key: str
    duration: float = 0.5
    direction: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "key": self.key, "duration": self.duration, "direction": self.direction}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Preset":
        try:
            duration = float(data.get("duration") or 0.5)
        except (TypeError, ValueError):
            duration = 0.5
        return cls(
            name=str(data.get("name") or "Preset"),
            key=str(data.get("key") or "none"),
            duration=duration,
            direction=str(data.get("direction") or ""),
        )

    def label(self) -> str:
        return f"{self.name} · {short_label(self.key, self.direction)} {self.duration:.2f}s"


@dataclass
class Prefs:
    favorites: list[str] = field(default_factory=list)
    presets: list[Preset] = field(default_factory=list)

    def is_favorite(self, token: str) -> bool:
        return token in self.favorites

    def toggle_favorite(self, token: str) -> bool:
        if token in self.favorites:
            self.favorites.remove(token)
            return False
        self.favorites.append(token)
        return True

    def to_dict(self) -> dict[str, Any]:
        return {"favorites": list(self.favorites), "presets": [p.to_dict() for p in self.presets]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Prefs":
        return cls(
            favorites=[str(item) for item in data.get("favorites") or []],
            presets=[
                Preset.from_dict(item) for item in data.get("presets") or [] if isinstance(item, dict)
            ],
        )


def prefs_path(path: Path | None = None) -> Path:
    return path or (config_dir() / PREFS_FILE)


def load_prefs(path: Path | None = None) -> Prefs:
    target = prefs_path(path)
    if not target.is_file():
        return Prefs()
    try:
        data = json.loads(target.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError):
        return Prefs()
    return Prefs.from_dict(data if isinstance(data, dict) else {})


def save_prefs(prefs: Prefs, path: Path | None = None) -> Path:
    target = prefs_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(prefs.to_dict(), indent=2), encoding="utf-8")
    temp.replace(target)
    return target


def favorite_token(key: str, direction: str = "") -> str:
    entry = get(key)
    if entry.engine == "cut" or not entry.directional:
        return entry.key
    return f"{entry.key}:{entry.direction_for(direction)}"


def preset_from_token(token: str, duration: float) -> Preset:
    key, _, direction = token.partition(":")
    entry = get(key)
    return Preset(
        name=entry.label, key=entry.key, duration=float(duration), direction=entry.direction_for(direction)
    )


def random_choice(entries: Iterable[Transition], seed: int | None = None) -> Transition:
    pool = [entry for entry in entries if entry.engine != "cut"] or [TRANSITIONS["none"]]
    return random.Random(seed).choice(pool)


# ---------------------------------------------------------------------------------------------
# Standalone preview / sample rendering
# ---------------------------------------------------------------------------------------------


def _run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _sample_is_readable(path: Path, tools) -> bool:
    """A cached sample is reusable only when ffprobe can actually decode a video stream.

    Size alone is not enough: an interrupted render leaves a truncated file, and trusting it
    would poison every later preview that shares the same size key.
    """
    try:
        if not path.is_file() or path.stat().st_size <= 1000:
            return False
    except OSError:
        return False
    result = _run(
        [
            tools.ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
        ],
        timeout=60,
    )
    if result.returncode != 0:
        return False
    return "video" in (result.stdout or "")


def sample_clips(
    target_dir: Path, width: int, height: int, fps: int, duration: float = 3.0
) -> tuple[Path, Path]:
    """Two visually distinct synthetic clips shared by previews and visual-review samples."""
    tools = toolchain()
    if not tools.available:
        raise RuntimeError("ffmpeg/ffprobe not found")
    target_dir.mkdir(parents=True, exist_ok=True)
    key = f"{width}x{height}-{fps}-{duration:.1f}"
    first = target_dir / f"sample-a-{key}.mp4"
    second = target_dir / f"sample-b-{key}.mp4"
    specs = (
        (
            first,
            f"gradients=s={width}x{height}:r={fps}:d={duration}:c0=0x1b6ef3:c1=0x7b2ff7:"
            f"x0=0:y0=0:x1={width}:y1={height}:speed=0.06",
            440,
        ),
        (
            second,
            f"gradients=s={width}x{height}:r={fps}:d={duration}:c0=0xff7a18:c1=0xd92b4a:"
            f"x0={width}:y0=0:x1=0:y1={height}:speed=0.06",
            660,
        ),
    )
    for path, source, tone in specs:
        if _sample_is_readable(path, tools):
            continue
        # Render beside the final name and rename into place: a crashed or failed render can
        # never leave a truncated file that later runs would trust. The temporary name is
        # unique per call because preview threads may build the same sample concurrently;
        # whichever finishes first wins and the loser reuses the finished file.
        partial = path.with_name(
            f"{path.stem}.{os.getpid()}-{threading.get_ident()}.part{path.suffix}"
        )
        result = _run(
            [
                tools.ffmpeg, "-v", "error", "-y",
                "-f", "lavfi", "-i", source,
                "-f", "lavfi", "-i", f"sine=frequency={tone}:duration={duration}",
                "-t", f"{duration:.2f}", "-c:v", "libx264", "-preset", "veryfast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(partial),
            ]
        )
        if result.returncode != 0 or not _sample_is_readable(partial, tools):
            partial.unlink(missing_ok=True)
            raise RuntimeError(f"could not build sample clip: {(result.stderr or '').strip()[:300]}")
        try:
            os.replace(partial, path)
        except OSError:
            # A concurrent worker already published a valid sample; keep it and drop ours.
            partial.unlink(missing_ok=True)
            if not _sample_is_readable(path, tools):
                raise
    return first, second


def build_preview_command(
    boundary: Boundary,
    output: Path,
    a_path: Path,
    b_path: Path,
    *,
    width: int,
    height: int,
    fps: int,
    lead: float = 0.8,
    tail: float = 0.8,
    crf: int = 26,
) -> tuple[list[str], float]:
    """FFmpeg command for a preview: a lead-in, the transition itself, then a lead-out."""
    from . import media

    tools = toolchain()
    info_a = media.probe(a_path, tools)
    info_b = media.probe(b_path, tools)
    a_total = float(info_a.duration_s or 2.0)
    b_total = float(info_b.duration_s or 2.0)
    entry = boundary.entry
    overlap = clamp_duration(entry.key, boundary.duration, a_total, b_total)
    if overlap <= 0.01:
        overlap = max(0.05, min(0.6, a_total / 2, b_total / 2))
    start_a = max(0.0, a_total - overlap - lead)
    a_len = a_total - start_a
    b_take = min(b_total, overlap + tail)

    graph = new_graph(
        width, height, fps, a_len, entry.direction_for(boundary.direction), tag="pv"
    )
    lines = graph.lines

    def video(index: int, label: str, start: float, length: float) -> str:
        lines.append(
            f"[{index}:v]trim=start={start:.3f}:end={start + length:.3f},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=bicubic,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={fps},"
            f"format=yuv420p[{label}]"
        )
        return label

    def audio(index: int, label: str, start: float, length: float) -> str:
        lines.append(
            f"[{index}:a]atrim=start={start:.3f}:end={start + length:.3f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[{label}]"
        )
        return label

    a_v, a_a = video(0, "pva", start_a, a_len), audio(0, "paa", start_a, a_len)
    b_v, b_a = video(1, "pvb", 0.0, b_take), audio(1, "pba", 0.0, b_take)
    out_v, out_a, total = apply_boundary(
        graph,
        boundary_for(entry.key, overlap, boundary.direction),
        a_v,
        a_a,
        a_len,
        b_v,
        b_a,
        b_take,
    )
    lines.append(f"[{out_v}]format=yuv420p[vout]")
    args = [
        tools.ffmpeg, "-hide_banner", "-nostdin", "-y",
        "-i", str(a_path), "-i", str(b_path),
        "-filter_complex", ";".join(lines),
        "-map", "[vout]", "-map", f"[{out_a}]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(output),
    ]
    return args, total


def render_preview(
    output: Path,
    a_path: Path,
    b_path: Path,
    *,
    key: str = "fade",
    direction: str = "",
    duration: float = 0.6,
    width: int = 480,
    height: int = 854,
    fps: int = 25,
    lead: float = 0.8,
    tail: float = 0.8,
    crf: int = 26,
) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    args, _total = build_preview_command(
        boundary_for(key, duration, direction),
        output,
        a_path,
        b_path,
        width=width,
        height=height,
        fps=fps,
        lead=lead,
        tail=tail,
        crf=crf,
    )
    result = _run(args)
    if result.returncode != 0 or not output.is_file():
        raise RuntimeError((result.stderr or "preview render failed").strip()[-600:])
    return output


__all__ = [
    "Boundary",
    "CATEGORIES",
    "DIRECTIONS",
    "MAX_DURATION",
    "MIN_DURATION",
    "Preset",
    "Prefs",
    "TRANSITIONS",
    "Transition",
    "XFADE_NAMES",
    "apply_boundary",
    "boundary_for",
    "build_preview_command",
    "clamp_duration",
    "exists",
    "favorite_token",
    "get",
    "items",
    "label_for",
    "load_prefs",
    "preset_from_token",
    "prefs_path",
    "random_choice",
    "render_preview",
    "sample_clips",
    "save_prefs",
    "search",
    "short_label",
]
