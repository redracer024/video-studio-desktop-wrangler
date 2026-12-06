"""Non-destructive edit plans (EDL) and render presets.

An edit plan never modifies source media: it stores paths, in/out points and overrides, and a
render writes a brand-new file. Every plan serializes to plain JSON so it can be diffed,
exported and rebuilt elsewhere.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import db, transitions

EDL_VERSION = 1


@dataclass
class Preset:
    key: str
    label: str
    width: int | None
    height: int | None
    bitrate: str
    fps: int = 30
    description: str = ""


PRESETS: dict[str, Preset] = {
    "vertical_1080": Preset(
        "vertical_1080",
        "Vertical 9:16 · 1080×1920",
        1080,
        1920,
        "8M",
        description="Default social short. Letterboxes narrower sources, never squashes them.",
    ),
    "vertical_720": Preset("vertical_720", "Vertical 9:16 · 720×1280", 720, 1280, "5M"),
    "square_1080": Preset("square_1080", "Square 1:1 · 1080×1080", 1080, 1080, "6M"),
    "wide_1080": Preset("wide_1080", "Widescreen 16:9 · 1920×1080", 1920, 1080, "8M"),
    "source": Preset(
        "source",
        "Match source",
        None,
        None,
        "",
        description="Uses the first clip's probed dimensions (useful for 720×704 Agnes output).",
    ),
}

OUTRO_MODES = ("none", "append", "logo_card", "overlay")
FIT_MODES = ("letterbox", "crop")
#: Every transition key the library understands (see :mod:`videostudio.transitions`).
TRANSITIONS: tuple[str, ...] = tuple(transitions.TRANSITIONS)


@dataclass
class Segment:
    asset_id: str = ""
    path: str = ""
    in_s: float = 0.0
    out_s: float | None = None
    label: str = ""
    transition: str = "none"
    transition_duration_s: float = 0.3
    transition_direction: str = ""
    gain_db: float = 0.0

    def duration(self, probed: float | None = None) -> float:
        end = self.out_s if self.out_s is not None else probed
        if end is None:
            return 0.0
        return max(0.0, float(end) - float(self.in_s))


#: path + mtime + size -> measured seconds. Durations are asked for on every UI refresh, so
#: probing an unchanged file over and over would be wasteful.
_OUTRO_SECONDS: dict[tuple[str, int, int], float] = {}


def outro_media_seconds(path: str | Path | None) -> float:
    """Real duration of an outro file, or 0.0 when it cannot be measured.

    Cached by path, modification time and size, so editing or replacing the outro is picked up
    immediately while scrolling the editor stays cheap.
    """
    if not path:
        return 0.0
    target = Path(str(path)).expanduser()
    try:
        stat = target.stat()
    except OSError:
        return 0.0
    key = (str(target), int(stat.st_mtime_ns), int(stat.st_size))
    cached = _OUTRO_SECONDS.get(key)
    if cached is not None:
        return cached
    try:
        from . import media

        measured = float(media.probe(target).duration_s or 0.0)
    except Exception:  # noqa: BLE001 - an unreadable outro must not break the editor
        measured = 0.0
    if measured > 0:
        _OUTRO_SECONDS[key] = measured
    return measured


def forget_outro_seconds(path: str | Path | None = None) -> None:
    """Drop cached measurements (all of them, or just one file)."""
    if path is None:
        _OUTRO_SECONDS.clear()
        return
    target = str(Path(str(path)).expanduser())
    for key in [k for k in _OUTRO_SECONDS if k[0] == target]:
        del _OUTRO_SECONDS[key]


@dataclass
class Outro:
    path: str = ""
    #: Library entry this ending came from, when it was picked from the outro library. It is a
    #: reference only: the plan still carries its own path and transition so a deleted library
    #: row never breaks an existing assembly.
    library_id: str = ""
    mode: str = "none"
    duration_s: float = 4.0
    #: When > 0, only the first N seconds of the outro file are used. Zero means the whole file,
    #: which keeps every plan saved before this existed rendering exactly as before. Short A/B
    #: comparison previews set this so they never render a minute of outro to judge a cut.
    trim_s: float = 0.0
    overlay_position: str = "bottom-right"
    overlay_scale: float = 0.24
    background_color: str = "#000000"
    # Text drawn on a logo card. The card is never blank: it always has the background colour and
    # an accent rule, and these strings carry the brand name, call to action and small print.
    brand_name: str = ""
    cta_text: str = ""
    disclosure_text: str = ""
    text_color: str = "#ffffff"
    accent_color: str = "#1b6ef3"
    font_family: str = ""
    # The cut between the last source clip and the appended outro is its own edit point.
    # It defaults to a hard cut so plans saved before this existed render exactly as before.
    transition: str = "none"
    transition_duration_s: float = 0.0
    transition_direction: str = ""

    @property
    def appends(self) -> bool:
        """True when the outro adds footage after the last clip."""
        return self.mode in ("append", "logo_card")


@dataclass
class Logo:
    path: str = ""
    position: str = "top-right"
    scale: float = 0.18
    opacity: float = 1.0


@dataclass
class EditPlan:
    name: str = "Untitled assembly"
    segments: list[Segment] = field(default_factory=list)
    outro: Outro = field(default_factory=Outro)
    logo: Logo = field(default_factory=Logo)
    preset: str = "vertical_1080"
    fit: str = "letterbox"
    fps: int = 30
    normalize_audio: bool = True
    target_lufs: float = -16.0
    fade_in_s: float = 0.0
    fade_out_s: float = 0.0
    max_width: int | None = None
    max_height: int | None = None
    notes: str = ""
    #: Target platform this assembly is cut for (YouTube, TikTok, Reels…). It selects which
    #: project default ending was offered, and travels with the saved plan.
    platform: str = ""
    version: int = EDL_VERSION

    # ------------------------------------------------------------------ validation
    def validate(self) -> list[str]:
        problems: list[str] = []
        if not self.segments:
            problems.append("the timeline has no clips")
        if self.preset not in PRESETS:
            problems.append(f"unknown preset {self.preset!r}")
        if self.fit not in FIT_MODES:
            problems.append(f"unknown fit mode {self.fit!r}")
        if self.outro.mode not in OUTRO_MODES:
            problems.append(f"unknown outro mode {self.outro.mode!r}")
        for index, segment in enumerate(self.segments, start=1):
            if not segment.path:
                problems.append(f"segment {index} has no source path")
            elif not Path(segment.path).is_file():
                problems.append(f"segment {index} source is missing: {segment.path}")
            if segment.in_s < 0:
                problems.append(f"segment {index} has a negative in point")
            if segment.out_s is not None and segment.out_s <= segment.in_s:
                problems.append(f"segment {index} out point must be after its in point")
            if segment.transition not in TRANSITIONS:
                problems.append(f"segment {index} has an unknown transition {segment.transition!r}")
            elif segment.transition_direction and not transitions.get(
                segment.transition
            ).directional:
                problems.append(
                    f"segment {index} sets a direction on {transitions.get(segment.transition).label}, "
                    "which has none"
                )
            elif segment.transition_direction and segment.transition_direction not in transitions.get(
                segment.transition
            ).directions:
                problems.append(
                    f"segment {index} has an unknown transition direction "
                    f"{segment.transition_direction!r}"
                )
            if segment.transition_duration_s < 0:
                problems.append(f"segment {index} has a negative transition length")
        if self.outro.mode in ("append", "logo_card") and not self.outro.path and self.outro.mode == "append":
            problems.append("outro mode is 'append' but no outro file is set")
        if self.outro.transition not in TRANSITIONS:
            problems.append(f"the outro has an unknown transition {self.outro.transition!r}")
        else:
            entry = transitions.get(self.outro.transition)
            if self.outro.transition_direction and not entry.directional:
                problems.append(
                    f"the outro sets a direction on {entry.label}, which has none"
                )
            elif self.outro.transition_direction and self.outro.transition_direction not in entry.directions:
                problems.append(
                    f"the outro has an unknown transition direction {self.outro.transition_direction!r}"
                )
        if self.outro.transition_duration_s < 0:
            problems.append("the outro has a negative transition length")
        if self.outro.mode == "append" and self.outro.path and not Path(self.outro.path).is_file():
            problems.append(f"outro file is missing: {self.outro.path}")
        if self.outro.mode == "logo_card" and self.outro.path and not Path(self.outro.path).is_file():
            problems.append(f"outro logo is missing: {self.outro.path}")
        if self.outro.mode == "logo_card" and not (self.outro.brand_name or self.outro.cta_text or self.outro.disclosure_text):
            if not self.outro.path:
                problems.append(
                    "logo card has no image and no brand text, so the ending would be blank: "
                    "choose a logo or fill in the brand name / call to action"
                )
        if self.logo.path and not Path(self.logo.path).is_file():
            problems.append(f"logo is missing: {self.logo.path}")
        if self.outro.duration_s <= 0:
            problems.append("outro duration must be positive")
        if self.fade_in_s < 0 or self.fade_out_s < 0:
            problems.append("fade durations cannot be negative")
        return problems

    # ------------------------------------------------------------------ serialization
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EditPlan":
        segments = [Segment(**s) for s in data.get("segments", [])]
        outro = Outro(**(data.get("outro") or {}))
        logo = Logo(**(data.get("logo") or {}))
        known = {
            "name",
            "preset",
            "fit",
            "fps",
            "normalize_audio",
            "target_lufs",
            "fade_in_s",
            "fade_out_s",
            "max_width",
            "max_height",
            "notes",
            "platform",
            "version",
        }
        kwargs = {k: v for k, v in data.items() if k in known}
        return cls(segments=segments, outro=outro, logo=logo, **kwargs)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_json(cls, text: str) -> "EditPlan":
        return cls.from_dict(json.loads(text))

    # ------------------------------------------------------------------ edits
    def add_segment(self, asset_id: str, path: str, duration: float | None = None, label: str = "") -> Segment:
        segment = Segment(asset_id=asset_id, path=path, in_s=0.0, out_s=duration, label=label)
        self.segments.append(segment)
        return segment

    def move(self, index: int, delta: int) -> bool:
        target = index + delta
        if not (0 <= index < len(self.segments) and 0 <= target < len(self.segments)):
            return False
        self.segments[index], self.segments[target] = self.segments[target], self.segments[index]
        return True

    def remove(self, index: int) -> bool:
        if 0 <= index < len(self.segments):
            del self.segments[index]
            return True
        return False

    def outro_seconds(self) -> float:
        """How much footage the branded ending adds, measured from the file when possible.

        ``append`` mode plays the outro file at its real length, so an 8-second MP4 adds eight
        seconds even though the spin box still holds its default. The configured value is only
        a fallback for a missing file, where the estimate is better than nothing but rendering
        will refuse the plan anyway.
        """
        if not self.outro.appends:
            return 0.0
        if self.outro.mode == "append":
            measured = outro_media_seconds(self.outro.path)
            if measured > 0:
                limit = float(self.outro.trim_s or 0.0)
                return min(measured, limit) if limit > 0 else measured
        return max(0.0, float(self.outro.duration_s))

    def outro_overlap(self) -> float:
        """Seconds the outro transition consumes, never more than the clips allow."""
        if not self.segments or not self.outro.appends:
            return 0.0
        return transitions.clamp_duration(
            self.outro.transition,
            self.outro.transition_duration_s,
            self.segments[-1].duration(),
            self.outro_seconds(),
        )

    def total_duration(self) -> float:
        """Expected runtime, honouring the overlap each transition consumes."""
        total = 0.0
        previous = 0.0
        for index, segment in enumerate(self.segments):
            duration = segment.duration()
            total += duration
            if index:
                overlap = transitions.clamp_duration(
                    segment.transition, segment.transition_duration_s, previous, duration
                )
                total -= overlap
            previous = duration
        total += self.outro_seconds() - self.outro_overlap()
        return total

    def clips_duration(self) -> float:
        """Runtime of the timeline clips alone, transitions included."""
        return self.total_duration() - self.outro_seconds() + self.outro_overlap()

    def boundary_at(self, index: int) -> transitions.Boundary:
        """The transition that runs into ``index`` (a cut for the first clip)."""
        if not (0 < index < len(self.segments)):
            return transitions.Boundary("none", 0.0, "")
        segment = self.segments[index]
        previous = self.segments[index - 1].duration()
        overlap = transitions.clamp_duration(
            segment.transition, segment.transition_duration_s, previous, segment.duration()
        )
        return transitions.boundary_for(segment.transition, overlap, segment.transition_direction)


def save_plan(conn: sqlite3.Connection, project_id: str, plan: EditPlan, plan_id: str | None = None) -> str:
    payload = plan.to_json()
    now = db.utc_now()
    with db.transaction(conn):
        if plan_id:
            conn.execute(
                "UPDATE edit_plan SET name = ?, edl = ?, updated_at = ? WHERE id = ?",
                (plan.name, payload, now, plan_id),
            )
            return plan_id
        plan_id = db.new_id()
        conn.execute(
            "INSERT INTO edit_plan (id, project_id, name, edl, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (plan_id, project_id, plan.name, payload, now, now),
        )
    return plan_id


def load_plan(conn: sqlite3.Connection, plan_id: str) -> EditPlan | None:
    row = conn.execute("SELECT edl FROM edit_plan WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        return None
    return EditPlan.from_json(row["edl"])


def list_plans(conn: sqlite3.Connection, project_id: str | None = None) -> list[sqlite3.Row]:
    if project_id:
        return list(
            conn.execute("SELECT * FROM edit_plan WHERE project_id = ? ORDER BY updated_at DESC", (project_id,))
        )
    return list(conn.execute("SELECT * FROM edit_plan ORDER BY updated_at DESC"))


def plan_from_assets(rows: list[sqlite3.Row], name: str = "Assembly") -> EditPlan:
    plan = EditPlan(name=name)
    for row in rows:
        if row["duration_s"]:
            plan.add_segment(row["id"], row["path"], float(row["duration_s"]), label=row["filename"])
        else:
            plan.add_segment(row["id"], row["path"], None, label=row["filename"])
    return plan
