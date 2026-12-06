"""FFmpeg assembly: cut, normalise, concat, transition, outro, encode and validate.

Two strategies are used:

``simple``      one ``concat`` filter across all segments, used when no transitions are set.
``runs``        segments are concatenated into runs at hard cuts, then runs are cross-faded with
                ``xfade``/``acrossfade``. This keeps durations exact instead of guessing offsets
                into a single long stream.

Both paths normalise every input to the same frame size, pixel format, SAR, fps and audio
layout, so mismatched Agnes output (720×1280 vs 1280×704, 10s vs 12s) concatenates cleanly.
Source files are only ever read.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import hashlib

from . import db, edl, media, transitions
from .paths import Toolchain, cache_dir, default_render_dir, require_toolchain

ProgressFn = Callable[[float, str], None]

AUDIO_RATE = 48000
FPS_FALLBACK = 30


class RenderError(RuntimeError):
    pass


@dataclass
class RenderOptions:
    output_dir: Path | None = None
    preset: str | None = None
    validate: bool = True
    threads: int | None = None
    keep_log: bool = True
    extra_ffmpeg_args: list[str] = field(default_factory=list)


@dataclass
class RenderResult:
    render_id: str = ""
    status: str = "failed"
    path: Path | None = None
    expected_duration_s: float = 0.0
    duration_s: float = 0.0
    validation: dict[str, object] = field(default_factory=dict)
    log_path: Path | None = None
    command: list[str] = field(default_factory=list)
    error: str = ""


def _even(value: int) -> int:
    return value - (value % 2)


def resolve_dimensions(plan: edl.EditPlan, first_probe: media.MediaInfo | None) -> tuple[int, int, str]:
    """Target frame size and bitrate for a plan."""
    preset = edl.PRESETS.get(plan.preset) or edl.PRESETS["vertical_1080"]
    if preset.width and preset.height:
        width, height = preset.width, preset.height
    else:
        if first_probe and first_probe.width and first_probe.height:
            width, height = first_probe.width, first_probe.height
        else:
            width, height = 1080, 1920
        if plan.max_width:
            width = min(width, plan.max_width)
        if plan.max_height:
            height = min(height, plan.max_height)
    width = max(2, _even(width))
    height = max(2, _even(height))
    return width, height, preset.bitrate


def _fit_filter(width: int, height: int, fit: str) -> str:
    if fit == "crop":
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=bicubic,"
            f"crop={width}:{height}"
        )
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=bicubic,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
    )


def _overlay_position(position: str, margin: int = 32) -> str:
    return {
        "top-left": f"{margin}:{margin}",
        "top-right": f"main_w-overlay_w-{margin}:{margin}",
        "bottom-left": f"{margin}:main_h-overlay_h-{margin}",
        "center": "(main_w-overlay_w)/2:(main_h-overlay_h)/2",
    }.get(position, f"main_w-overlay_w-{margin}:main_h-overlay_h-{margin}")


_ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Headline,{font},{head_size},{head_colour},&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,1,0,1,0,0,5,{margin},{margin},0,1
Style: Action,{font},{cta_size},{cta_colour},&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,{margin},{margin},0,1
Style: Small,{font},{small_size},{small_colour},&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,{margin},{margin},0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _ass_colour(value: str, fallback: str = "#ffffff") -> str:
    """``#rrggbb`` to ASS's ``&H00bbggrr``."""
    text = (value or fallback).strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in text):
        text = fallback.lstrip("#")
    red, green, blue = text[0:2], text[2:4], text[4:6]
    return f"&H00{blue}{green}{red}".upper()


def _escape_ass(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def _card_ass(outro: "edl.Outro", width: int, height: int, duration: float) -> Path | None:
    """Write the subtitle file that carries the card's text, or ``None`` when there is none."""
    headline = (outro.brand_name or "").strip()
    action = (outro.cta_text or "").strip()
    small = (outro.disclosure_text or "").strip()
    if not (headline or action or small):
        return None
    short = min(width, height)
    body = _ASS_HEADER.format(
        width=width,
        height=height,
        font=outro.font_family or "DejaVu Sans",
        head_size=max(18, int(short * 0.085)),
        cta_size=max(14, int(short * 0.045)),
        small_size=max(10, int(short * 0.028)),
        head_colour=_ass_colour(outro.text_color),
        cta_colour=_ass_colour(outro.text_color),
        small_colour=_ass_colour(outro.text_color, "#c9c9d4"),
        margin=int(width * 0.08),
    )
    lines: list[str] = []
    cursor = 0.42 if outro.path else 0.46
    if headline:
        lines.append(
            f"Dialogue: 0,0:00:00.00,9:59:59.00,Headline,,0,0,0,,"
            f"{{\\pos({width // 2},{int(height * cursor)})}}{_escape_ass(headline)}"
        )
        cursor += 0.10
    if action:
        lines.append(
            f"Dialogue: 0,0:00:00.00,9:59:59.00,Action,,0,0,0,,"
            f"{{\\pos({width // 2},{int(height * cursor)})}}{_escape_ass(action)}"
        )
        cursor += 0.08
    if small:
        lines.append(
            f"Dialogue: 0,0:00:00.00,9:59:59.00,Small,,0,0,0,,"
            f"{{\\pos({width // 2},{int(height * (cursor + 0.04))})}}{_escape_ass(small)}"
        )
    payload = body + "\n".join(lines) + "\n"
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
    target = cache_dir() / "cards" / f"{digest}.ass"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        target.write_text(payload, encoding="utf-8")
    return target


def _escape_filter_path(path: Path) -> str:
    text = str(path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return f"'{text}'"


def _brand_card(
    outro: "edl.Outro",
    filters: list[str],
    width: int,
    height: int,
    fps: int,
    duration: float,
    add_input: Callable[[list[str]], int],
) -> str:
    """Draw the branded end card.

    The card is deterministic and never blank: the background colour, an accent rule, the optional
    logo image, then the brand name / call to action / small print burned in with libass (the
    FFmpeg on this machine has no ``drawtext``; ``ass`` uses the same font stack).
    """
    colour = outro.background_color if _valid_color(outro.background_color) else "#000000"
    accent = outro.accent_color if _valid_color(outro.accent_color) else "#1b6ef3"
    short = min(width, height)
    filters.append(
        f"color=c={colour}:s={width}x{height}:r={fps}:d={duration:.3f},format=yuv420p[cardbg]"
    )
    current = "cardbg"
    rule_height = max(2, int(short * 0.006))
    rule_width = max(24, int(width * 0.18))
    rule_y = int(height * 0.34) if outro.path else int(height * 0.36)
    filters.append(
        f"[{current}]drawbox=x={(width - rule_width) // 2}:y={rule_y}:w={rule_width}:h={rule_height}:"
        f"color={accent}@1:t=fill[cardrule]"
    )
    current = "cardrule"
    if outro.path and Path(outro.path).is_file():
        logo_index = add_input(
            ["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", outro.path]
        )
        logo_size = max(16, int(min(width * 0.5, height * 0.22)))
        filters.append(
            f"[{logo_index}:v]scale={logo_size}:{logo_size}:force_original_aspect_ratio=decrease,"
            f"format=rgba[cardlogo]"
        )
        logo_y = max(8, int(height * 0.18))
        filters.append(
            f"[{current}][cardlogo]overlay=(main_w-overlay_w)/2:{logo_y}:eof_action=repeat[cardwithlogo]"
        )
        current = "cardwithlogo"
    ass_file = _card_ass(outro, width, height, duration)
    if ass_file is not None:
        filters.append(f"[{current}]ass=filename={_escape_filter_path(ass_file)}[cardtext]")
        current = "cardtext"
    filters.append(f"[{current}]setsar=1,fps={fps},format=yuv420p[ovf]")
    return "ovf"


@dataclass
class _SegmentPlan:
    input_index: int
    duration: float
    has_audio: bool
    audio_input_index: int | None
    video_label: str
    audio_label: str
    transition: str
    transition_duration: float
    gain_db: float
    transition_direction: str = ""
    index: int = 0


class Renderer:
    def __init__(self, conn=None, tools: Toolchain | None = None, options: RenderOptions | None = None) -> None:
        self.conn = conn
        self.tools = tools or require_toolchain()
        self.options = options or RenderOptions()
        self._probe_cache: dict[str, media.MediaInfo] = {}

    # ------------------------------------------------------------------ probing helpers
    def probe(self, path: str) -> media.MediaInfo:
        if path not in self._probe_cache:
            self._probe_cache[path] = media.probe(path, self.tools)
        return self._probe_cache[path]

    # ------------------------------------------------------------------ command building
    def build(self, plan: edl.EditPlan, output: Path) -> tuple[list[str], float, float]:
        """Return (ffmpeg args, expected duration seconds, expected duration for sizing)."""
        problems = plan.validate()
        if problems:
            raise RenderError("; ".join(problems))

        first_probe = self.probe(plan.segments[0].path)
        width, height, bitrate = resolve_dimensions(plan, first_probe)
        fps = plan.fps or FPS_FALLBACK
        preset = edl.PRESETS.get(plan.preset) or edl.PRESETS["vertical_1080"]

        inputs: list[str] = []
        filters: list[str] = []
        planned: list[_SegmentPlan] = []
        input_count = 0

        def add_input(args: list[str]) -> int:
            nonlocal input_count
            inputs.extend(args)
            index = input_count
            input_count += 1
            return index

        for index, segment in enumerate(plan.segments):
            source_index = add_input(["-i", segment.path])
            info = self.probe(segment.path)
            end = segment.out_s if segment.out_s is not None else info.duration_s
            duration = max(0.05, float(end or 0.0) - float(segment.in_s))
            video_label = f"[sv{index}]"
            audio_label = f"[sa{index}]"
            filters.append(
                f"[{source_index}:v]trim=start={segment.in_s:.3f}:end={segment.in_s + duration:.3f},"
                f"setpts=PTS-STARTPTS,{_fit_filter(width, height, plan.fit)},setsar=1,fps={fps},"
                f"format=yuv420p{video_label}"
            )
            audio_input_index: int | None = None
            if info.has_audio:
                chain = (
                    f"atrim=start={segment.in_s:.3f}:end={segment.in_s + duration:.3f},asetpts=PTS-STARTPTS,"
                    f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo"
                )
                if abs(segment.gain_db) > 0.01:
                    chain += f",volume={segment.gain_db:.2f}dB"
                filters.append(f"[{source_index}:a]{chain}{audio_label}")
            else:
                audio_input_index = add_input(
                    ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
                )
                filters.append(
                    f"[{audio_input_index}:a]atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
                    f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo{audio_label}"
                )
            planned.append(
                _SegmentPlan(
                    input_index=source_index,
                    duration=duration,
                    has_audio=info.has_audio,
                    audio_input_index=audio_input_index,
                    video_label=video_label.strip("[]"),
                    audio_label=audio_label.strip("[]"),
                    transition=segment.transition if index else "none",
                    transition_duration=segment.transition_duration_s,
                    gain_db=segment.gain_db,
                    transition_direction=segment.transition_direction,
                    index=index,
                )
            )

        # ---------------------------------------------------------------- outro segment
        outro_extra_duration = 0.0
        overlay_stage: str = ""
        appended_outro: _SegmentPlan | None = None
        if plan.outro.mode == "append" and plan.outro.path:
            outro_index = add_input(["-i", plan.outro.path])
            outro_info = self.probe(plan.outro.path)
            duration = float(outro_info.duration_s or 0.0)
            if duration <= 0:
                raise RenderError("outro file has no readable duration")
            # A comparison preview asks for only the head of the outro; zero keeps the full file.
            trim = float(plan.outro.trim_s or 0.0)
            if trim > 0:
                duration = min(duration, trim)
            outro_v = f"[ov]"
            outro_a = f"[oa]"
            filters.append(
                f"[{outro_index}:v]trim=start=0:end={duration:.3f},setpts=PTS-STARTPTS,"
                f"{_fit_filter(width, height, plan.fit)},setsar=1,fps={fps},format=yuv420p{outro_v}"
            )
            if outro_info.has_audio:
                filters.append(
                    f"[{outro_index}:a]atrim=start=0:end={duration:.3f},asetpts=PTS-STARTPTS,"
                    f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo{outro_a}"
                )
            else:
                silence_index = add_input(
                    ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
                )
                filters.append(
                    f"[{silence_index}:a]atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
                    f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo{outro_a}"
                )
            appended_outro = _SegmentPlan(
                input_index=outro_index,
                duration=duration,
                has_audio=outro_info.has_audio,
                audio_input_index=None,
                video_label="ov",
                audio_label="oa",
                # The clip-to-outro cut is a real edit point: the plan decides whether it is
                # a hard cut or a transition, and the overlap shortens the total accordingly.
                transition=plan.outro.transition,
                transition_duration=plan.outro.transition_duration_s,
                transition_direction=plan.outro.transition_direction,
                gain_db=0.0,
            )
            outro_extra_duration = duration
        elif plan.outro.mode == "logo_card":
            card_duration = max(0.5, plan.outro.duration_s)
            color = plan.outro.background_color if _valid_color(plan.outro.background_color) else "#000000"
            card_index = -1
            video_src = _brand_card(
                plan.outro, filters, width, height, fps, card_duration, add_input
            )
            silence_index = add_input(
                ["-f", "lavfi", "-t", f"{card_duration:.3f}", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
            )
            filters.append(
                f"[{silence_index}:a]atrim=0:{card_duration:.3f},asetpts=PTS-STARTPTS,"
                f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo[oa]"
            )
            appended_outro = _SegmentPlan(
                input_index=card_index,
                duration=card_duration,
                has_audio=False,
                audio_input_index=silence_index,
                video_label=video_src,
                audio_label="oa",
                transition=plan.outro.transition,
                transition_duration=plan.outro.transition_duration_s,
                transition_direction=plan.outro.transition_direction,
                gain_db=0.0,
            )
            outro_extra_duration = card_duration

        # ---------------------------------------------------------------- concat / transitions
        all_segments = planned + ([appended_outro] if appended_outro else [])
        use_transitions = any(
            not transitions.get(seg.transition).engine == "cut" and seg.transition_duration > 0.01
            for seg in all_segments
        )
        if use_transitions:
            video_label, audio_label, duration_total = self._build_runs(
                all_segments, filters, width, height, fps
            )
        else:
            concat_inputs = "".join(f"[{s.video_label}][{s.audio_label}]" for s in all_segments)
            filters.append(f"{concat_inputs}concat=n={len(all_segments)}:v=1:a=1[vc][ac]")
            video_label, audio_label = "vc", "ac"
            duration_total = sum(s.duration for s in all_segments)

        # ---------------------------------------------------------------- logo / outro overlays
        current_video = video_label
        if plan.logo.path:
            logo_index = add_input(["-i", plan.logo.path])
            logo_height = max(8, int(height * max(0.05, min(0.6, plan.logo.scale))))
            filters.append(f"[{logo_index}:v]scale=-2:{logo_height},format=rgba,colorchannelmixer=aa={max(0.0, min(1.0, plan.logo.opacity)):.2f}[lg]")
            out_label = "vlogo"
            filters.append(f"[{current_video}][lg]overlay={_overlay_position(plan.logo.position)}:eof_action=repeat[{out_label}]")
            current_video = out_label
        if plan.outro.mode == "overlay" and plan.outro.path:
            overlay_index = add_input(["-i", plan.outro.path])
            overlay_height = max(8, int(height * max(0.05, min(0.6, plan.outro.overlay_scale))))
            start_at = max(0.0, duration_total - max(0.5, plan.outro.duration_s))
            filters.append(f"[{overlay_index}:v]scale=-2:{overlay_height},format=rgba,setpts=PTS-STARTPTS[og]")
            out_label = "voutro"
            filters.append(
                f"[{current_video}][og]overlay={_overlay_position(plan.outro.overlay_position)}:"
                f"enable='gte(t,{start_at:.3f})':eof_action=pass[{out_label}]"
            )
            current_video = out_label

        if plan.normalize_audio:
            filters.append(
                f"[{audio_label}]loudnorm=I={plan.target_lufs:.1f}:TP=-1.5:LRA=11[anorm]"
            )
            audio_label = "anorm"

        # ---------------------------------------------------------------- global fades
        fade_in = max(0.0, min(plan.fade_in_s, duration_total / 2.0))
        fade_out = max(0.0, min(plan.fade_out_s, duration_total / 2.0))
        fade_out_start = max(0.0, duration_total - fade_out)
        if fade_in > 0:
            filters.append(f"[{current_video}]fade=t=in:st=0:d={fade_in:.3f}[vfi]")
            current_video = "vfi"
            filters.append(f"[{audio_label}]afade=t=in:st=0:d={fade_in:.3f}[afi]")
            audio_label = "afi"
        if fade_out > 0:
            filters.append(
                f"[{current_video}]fade=t=out:st={fade_out_start:.3f}:d={fade_out:.3f}[vfo]"
            )
            current_video = "vfo"
            filters.append(
                f"[{audio_label}]afade=t=out:st={fade_out_start:.3f}:d={fade_out:.3f}[afo]"
            )
            audio_label = "afo"

        expected = duration_total
        if plan.outro.mode == "append":
            expected = duration_total  # already includes the appended outro
        # ------------------------------------------------------------------ encode args
        out_path = str(output)
        args = [self.tools.ffmpeg, "-hide_banner", "-nostdin", "-y", *inputs]
        args += ["-filter_complex", ";".join(filters)]
        args += ["-map", f"[{current_video}]", "-map", f"[{audio_label}]"]
        args += [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-profile:v",
            "high",
            "-level",
            "4.1",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(max(1, fps * 2)),
            "-movflags",
            "+faststart",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            str(AUDIO_RATE),
            "-ac",
            "2",
        ]
        if bitrate:
            rate = _parse_bitrate(bitrate)
            args += ["-b:v", bitrate, "-maxrate", f"{int(rate * 1.5)}", "-bufsize", f"{int(rate * 2)}"]
        else:
            args += ["-crf", "19"]
        if self.options.threads:
            args += ["-threads", str(self.options.threads)]
        args += self.options.extra_ffmpeg_args
        args += ["-progress", "pipe:1", "-nostats", out_path]
        return args, expected, outro_extra_duration

    def _build_runs(
        self,
        segments: list[_SegmentPlan],
        filters: list[str],
        width: int,
        height: int,
        fps: int,
    ) -> tuple[str, str, float]:
        """Join clips one boundary at a time, so every transition type shares one code path.

        Each boundary overlaps the *tail* of everything built so far with the *head* of the next
        clip. Durations stay exact: ``total = sum(clips) - sum(overlaps)``. Audio is cross-faded
        over the same window, so lip-sync and room tone stay aligned.
        """
        graph = transitions.new_graph(
            width, height, fps, 0.0, segments[0].transition_direction, lines=filters
        )
        current_video = segments[0].video_label
        current_audio = segments[0].audio_label
        current_duration = segments[0].duration
        previous_duration = segments[0].duration

        for segment in segments[1:]:
            overlap = transitions.clamp_duration(
                segment.transition, segment.transition_duration, previous_duration, segment.duration
            )
            boundary = transitions.boundary_for(
                segment.transition, overlap, segment.transition_direction
            )
            current_video, current_audio, current_duration = transitions.apply_boundary(
                graph,
                boundary,
                current_video,
                current_audio,
                current_duration,
                segment.video_label,
                segment.audio_label,
                segment.duration,
            )
            previous_duration = segment.duration
        return current_video, current_audio, current_duration

    # ------------------------------------------------------------------ execution
    def render(
        self,
        plan: edl.EditPlan,
        output_dir: Path | None = None,
        progress: ProgressFn | None = None,
        plan_id: str | None = None,
        project_id: str | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> RenderResult:
        output_dir = Path(output_dir or self.options.output_dir or default_render_dir())
        output_dir.mkdir(parents=True, exist_ok=True)
        render_id = db.new_id()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        slug = db.slugify(plan.name, "assembly")[:40]
        final_path = output_dir / f"{slug}-{plan.preset}-{stamp}-{render_id[:8]}.mp4"
        temp_path = final_path.with_suffix(".partial.mp4")
        result = RenderResult(render_id=render_id, path=final_path, status="failed")

        try:
            args, expected, _extra = self.build(plan, temp_path)
        except (RenderError, media.MediaError, OSError) as exc:
            result.error = str(exc)
            self._record(plan, plan_id, project_id, result, preset=plan.preset)
            return result

        result.expected_duration_s = expected
        result.command = args
        estimate = _estimate_bytes(args, expected)
        if not _has_space(output_dir, estimate):
            result.error = f"not enough free disk space in {output_dir} (need about {estimate // (1024 * 1024)} MiB)"
            self._record(plan, plan_id, project_id, result, preset=plan.preset)
            return result

        log_path = final_path.with_suffix(".ffmpeg.log") if self.options.keep_log else None
        started = db.utc_now()
        log = open(log_path, "w", encoding="utf-8") if log_path else None  # noqa: SIM115 - closed in finally
        try:
            process = subprocess.Popen(  # noqa: S603 - args are constructed, never shell-expanded
                args,
                stdout=subprocess.PIPE,
                stderr=log if log is not None else subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert process.stdout is not None
            watcher: threading.Thread | None = None
            if cancel is not None:
                watcher = threading.Thread(target=_watch_cancel, args=(process, cancel), daemon=True)
                watcher.start()
            try:
                for line in process.stdout:
                    key, _, value = line.strip().partition("=")
                    if key == "out_time_ms" and progress and expected > 0:
                        try:
                            seconds = int(value) / 1_000_000
                        except ValueError:
                            continue
                        progress(min(0.99, seconds / expected), f"rendering {seconds:.1f}s / {expected:.1f}s")
                    elif key == "progress" and value == "end" and progress:
                        progress(0.99, "finalising")
                process.wait(timeout=60)
            except BaseException:
                _terminate(process)
                raise
            finally:
                if watcher is not None:
                    watcher.join(timeout=2.0)
        finally:
            if log is not None:
                log.close()
        result.log_path = log_path
        if cancel is not None and cancel():
            result.status = "canceled"
            result.error = "render canceled before it finished"
            temp_path.unlink(missing_ok=True)
            self._record(plan, plan_id, project_id, result, preset=plan.preset, started=started)
            return result
        if process.returncode != 0:
            result.error = _log_tail(log_path) or f"ffmpeg exited with status {process.returncode}"
            temp_path.unlink(missing_ok=True)
            self._record(plan, plan_id, project_id, result, preset=plan.preset)
            return result

        if self.options.validate:
            validation = media.verify_render(temp_path, expected, self.tools)
            result.validation = validation
            if not validation.get("ok"):
                result.duration_s = float(validation.get("duration_s") or 0.0)
                result.error = "validation failed: " + "; ".join(str(p) for p in validation.get("problems", []))
                temp_path.unlink(missing_ok=True)
                self._record(plan, plan_id, project_id, result, preset=plan.preset)
                return result
            result.duration_s = float(validation.get("duration_s") or 0.0)
        else:
            result.validation = {"ok": True, "skipped": True}
            try:
                result.duration_s = self.probe(str(temp_path)).duration_s or 0.0
            except media.MediaError:
                result.duration_s = 0.0

        os.replace(temp_path, final_path)
        result.path = final_path
        result.status = "ok"
        if progress:
            progress(1.0, "done")
        self._record(plan, plan_id, project_id, result, preset=plan.preset, started=started)
        return result

    def _record(
        self,
        plan: edl.EditPlan,
        plan_id: str | None,
        project_id: str | None,
        result: RenderResult,
        preset: str,
        started: str | None = None,
    ) -> None:
        if self.conn is None or not project_id:
            return
        validation = json.dumps(result.validation, default=str)[:8000]
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO render (id, project_id, edit_plan_id, preset, path, status, width, height,"
                " duration_s, size_bytes, sha256, expected_duration_s, validation, error, started_at, finished_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result.render_id,
                    project_id,
                    plan_id,
                    preset,
                    str(result.path or ""),
                    result.status,
                    result.validation.get("width"),
                    result.validation.get("height"),
                    result.duration_s,
                    result.validation.get("size_bytes"),
                    media.sha256_file(result.path) if result.path and result.path.exists() else "",
                    result.expected_duration_s,
                    validation,
                    result.error[:2000],
                    started or db.utc_now(),
                    db.utc_now(),
                ),
            )
            db.audit(self.conn, "render." + result.status, result.render_id, {"path": str(result.path or "")})


def _watch_cancel(process: subprocess.Popen, should_cancel: Callable[[], bool], interval: float = 0.2) -> None:
    """Stop ffmpeg promptly when the caller asks for a cancel."""
    while process.poll() is None:
        if should_cancel():
            _terminate(process)
            return
        time.sleep(interval)


def _terminate(process: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover
        process.kill()


def _log_tail(path: Path | None, limit: int = 1200) -> str:
    if not path or not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return "\n".join(lines[-8:])[-limit:]


def _parse_bitrate(value: str) -> int:
    value = value.strip().lower()
    if value.endswith("k"):
        return int(float(value[:-1]) * 1000)
    if value.endswith("m"):
        return int(float(value[:-1]) * 1_000_000)
    try:
        return int(value)
    except ValueError:
        return 6_000_000


def _estimate_bytes(args: list[str], duration: float) -> int:
    bitrate = 8_000_000
    mins = 0
    for flag in ("-b:v",):
        if flag in args:
            bitrate = _parse_bitrate(args[args.index(flag) + 1])
    per_second = (bitrate + 192_000) / 8
    return int(per_second * duration) + 32 * 1024 * 1024


def _has_space(directory: Path, needed: int) -> bool:
    try:
        return shutil.disk_usage(directory).free > needed
    except OSError:
        return True


def _valid_color(value: str) -> bool:
    value = value.strip()
    if not value.startswith("#"):
        return False
    hexpart = value[1:]
    return len(hexpart) in (3, 6, 8) and all(c in "0123456789abcdefABCDEF" for c in hexpart)


def render_plan(
    plan: edl.EditPlan,
    output_dir: Path | None = None,
    progress: ProgressFn | None = None,
    conn=None,
    plan_id: str | None = None,
    project_id: str | None = None,
    options: RenderOptions | None = None,
) -> RenderResult:
    renderer = Renderer(conn=conn, tools=require_toolchain(), options=options)
    return renderer.render(plan, output_dir=output_dir, progress=progress, plan_id=plan_id, project_id=project_id)


def renders_for_project(conn, project_id: str, limit: int = 50) -> list:
    return list(
        conn.execute(
            "SELECT r.*, p.name AS plan_name FROM render r LEFT JOIN edit_plan p ON p.id = r.edit_plan_id"
            " WHERE r.project_id = ? ORDER BY r.started_at DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
    )
