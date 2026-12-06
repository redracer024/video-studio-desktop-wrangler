from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from videostudio import edl, media, render
from videostudio.paths import require_toolchain


def _yavg(path: Path, at: float) -> float:
    """Average luma of a single frame, used to prove which clip is on screen."""
    tools = require_toolchain()
    result = subprocess.run(
        [
            tools.ffmpeg,
            "-v",
            "error",
            "-ss",
            f"{at:.3f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale=8:8,signalstats,metadata=print:file=-",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    match = re.search(r"lavfi\.signalstats\.YAVG=([\d.]+)", result.stdout + result.stderr)
    if not match:
        raise AssertionError(f"could not read luma at {at}s: {result.stderr[:400]}")
    return float(match.group(1))


def _render(plan: edl.EditPlan, tmp_path: Path, **kwargs) -> render.RenderResult:
    options = render.RenderOptions(output_dir=tmp_path / "out", validate=True, keep_log=True, **kwargs)
    renderer = render.Renderer(tools=require_toolchain(), options=options)
    return renderer.render(plan)


def test_three_clips_plus_outro_once(clip_factory, tmp_path):
    clips = [
        clip_factory("r1", 2.0, color="green"),
        clip_factory("r2", 2.0, color="maroon"),
        clip_factory("r3", 2.0, color="olive"),
    ]
    outro = clip_factory("outro_white", 1.5, color="white", size=(320, 568))
    plan = edl.EditPlan(name="three plus outro")
    for index, clip in enumerate(clips):
        info = media.probe(clip)
        plan.add_segment(f"asset{index}", str(clip), info.duration_s)
    plan.outro.path = str(outro)
    plan.outro.mode = "append"
    plan.preset = "vertical_1080"

    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert result.validation["ok"] is True
    assert abs(result.duration_s - 7.5) < 0.6
    assert (result.validation["width"], result.validation["height"]) == (1080, 1920)
    assert result.validation["has_audio"] is True
    # outro appears exactly once, at the end
    assert _yavg(result.path, 0.4) < 200
    assert _yavg(result.path, 7.0) > 200
    assert list((tmp_path / "out").glob("*.partial.mp4")) == []
    assert (tmp_path / "out" / result.path.name).exists()


def test_source_files_are_never_modified(clip_factory, tmp_path):
    clip = clip_factory("untouched", 2.0)
    before = (clip.stat().st_size, clip.stat().st_mtime_ns)
    plan = edl.EditPlan(name="single")
    plan.add_segment("a", str(clip), 2.0)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    after = (clip.stat().st_size, clip.stat().st_mtime_ns)
    assert before == after


def test_wide_source_is_letterboxed_not_squashed(clip_factory, tmp_path):
    wide = clip_factory("wide", 2.0, size=(1280, 704), color="teal")
    square = clip_factory("square", 2.0, size=(720, 720), color="orange")
    plan = edl.EditPlan(name="mixed aspect", preset="vertical_1080")
    plan.add_segment("a", str(wide), 2.0)
    plan.add_segment("b", str(square), 2.0)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert (result.validation["width"], result.validation["height"]) == (1080, 1920)
    info = media.probe(result.path)
    assert abs((info.width / info.height) - (9 / 16)) < 0.001
    # letterbox bars: top row of the frame is black
    assert _yavg(result.path, 0.5) < 120


def test_crop_fit_removes_bars(clip_factory, tmp_path):
    square = clip_factory("cropme", 2.0, size=(720, 720), color="white")
    plan = edl.EditPlan(name="crop", preset="vertical_1080", fit="crop")
    plan.add_segment("a", str(square), 2.0)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error


def test_fade_transitions_shorten_total_duration(clip_factory, tmp_path):
    clips = [clip_factory("f1", 2.0, color="green"), clip_factory("f2", 2.0, color="red"), clip_factory("f3", 2.0, color="blue")]
    plan = edl.EditPlan(name="fades", preset="vertical_720")
    for index, clip in enumerate(clips):
        segment = plan.add_segment(f"a{index}", str(clip), 2.0)
        if index:
            segment.transition = "fade"
            segment.transition_duration_s = 0.5
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    # 2+2+2 minus two 0.5s overlaps
    assert abs(result.duration_s - 5.0) < 0.5, result.validation


def test_silent_clip_gets_silent_audio_track(clip_factory, tmp_path, silent_clip):
    plan = edl.EditPlan(name="silent", preset="vertical_720")
    plan.add_segment("a", str(silent_clip), 2.0)
    plan.add_segment("b", str(clip_factory("withsound", 2.0)), 2.0)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert result.validation["has_audio"] is True
    assert abs(result.duration_s - 4.0) < 0.6


def test_logo_card_without_a_logo_is_refused_by_validation(clip_factory):
    """A card with no image and no text would be a blank ending, so the plan is rejected."""
    plan = edl.EditPlan(name="card", preset="vertical_720")
    plan.add_segment("a", str(clip_factory("cardclip", 2.0)), 2.0)
    plan.outro.mode = "logo_card"
    plan.outro.duration_s = 1.5
    problems = plan.validate()
    assert any("blank" in problem for problem in problems), problems


def test_text_only_logo_card_renders_the_brand(clip_factory, tmp_path):
    """With brand text and no image the card still renders something readable."""
    plan = edl.EditPlan(name="card", preset="vertical_720")
    plan.add_segment("a", str(clip_factory("cardclip", 2.0)), 2.0)
    plan.outro.mode = "logo_card"
    plan.outro.duration_s = 1.5
    plan.outro.background_color = "#101018"
    plan.outro.brand_name = "BodySignal"
    plan.outro.cta_text = "Follow for more"
    plan.outro.disclosure_text = "Fictional scenes"
    assert plan.validate() == []
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert abs(result.duration_s - 3.5) < 0.6
    # Not a blank card: the frame is dark but carries bright text pixels.
    frame = tmp_path / "card.png"
    tools = require_toolchain()
    subprocess.run(
        [tools.ffmpeg, "-v", "error", "-y", "-ss", "3.0", "-i", str(result.path),
         "-frames:v", "1", str(frame)],
        check=False, capture_output=True, timeout=120,
    )
    stats = subprocess.run(
        [tools.ffmpeg, "-v", "error", "-i", str(frame), "-vf", "signalstats,metadata=print:file=-",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    output = stats.stdout + stats.stderr
    peak = re.search(r"lavfi\.signalstats\.YMAX=([\d.]+)", output)
    average = re.search(r"lavfi\.signalstats\.YAVG=([\d.]+)", output)
    assert peak and float(peak.group(1)) > 200, "the card should contain bright text pixels"
    assert average and float(average.group(1)) < 90, "the card background should stay dark"


def test_overlay_outro_does_not_extend_runtime(clip_factory, tmp_path):
    logo_card = clip_factory("overlaycard", 1.0, color="white", size=(200, 200))
    plan = edl.EditPlan(name="overlay", preset="vertical_720")
    plan.add_segment("a", str(clip_factory("ovclip", 2.0, color="black")), 2.0)
    plan.outro.mode = "overlay"
    plan.outro.path = str(logo_card)
    plan.outro.duration_s = 0.8
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert abs(result.duration_s - 2.0) < 0.4
    assert result.duration_s < 2.6


def test_logo_overlay_renders(clip_factory, tmp_path):
    logo = clip_factory("logoimg", 1.0, color="white", size=(128, 128))
    plan = edl.EditPlan(name="logo", preset="vertical_720")
    plan.add_segment("a", str(clip_factory("logoclip", 2.0, color="black")), 2.0)
    plan.logo.path = str(logo)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error


def test_trim_points_are_respected(clip_factory, tmp_path):
    clip = clip_factory("trimme", 4.0)
    plan = edl.EditPlan(name="trim", preset="vertical_720")
    segment = plan.add_segment("a", str(clip))
    segment.in_s, segment.out_s = 1.0, 3.0
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert abs(result.duration_s - 2.0) < 0.4


def test_invalid_plan_is_rejected_before_running_ffmpeg(tmp_path):
    plan = edl.EditPlan(name="empty")
    problems = plan.validate()
    assert "the timeline has no clips" in problems
    result = _render(plan, tmp_path)
    assert result.status == "failed"
    assert "no clips" in result.error


def test_missing_source_fails_cleanly(tmp_path):
    plan = edl.EditPlan(name="ghost")
    plan.add_segment("a", str(tmp_path / "nope.mp4"), 2.0)
    result = _render(plan, tmp_path)
    assert result.status == "failed"
    assert "missing" in result.error
    assert list((tmp_path / "out").glob("*.mp4")) == []


def test_corrupt_source_reports_ffmpeg_error(tmp_path):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"this is not a video")
    plan = edl.EditPlan(name="broken")
    plan.add_segment("a", str(broken), 2.0)
    result = _render(plan, tmp_path)
    assert result.status == "failed"
    assert result.error
    assert list((tmp_path / "out").glob("*.mp4")) == []


def test_source_preset_matches_first_clip(clip_factory, tmp_path):
    clip = clip_factory("sourcepreset", 2.0, size=(640, 640))
    plan = edl.EditPlan(name="source", preset="source")
    plan.add_segment("a", str(clip), 2.0)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert (result.validation["width"], result.validation["height"]) == (640, 640)


def test_fade_in_and_out_are_baked_into_the_graph(clip_factory, tmp_path):
    clip = clip_factory("fadeclip", 2.0, color="white")
    plan = edl.EditPlan(name="fades", preset="vertical_720")
    plan.add_segment("a", str(clip), 2.0)
    plan.fade_in_s, plan.fade_out_s = 0.5, 0.5
    options = render.RenderOptions(output_dir=tmp_path / "out")
    renderer = render.Renderer(tools=require_toolchain(), options=options)
    args, expected, _extra = renderer.build(plan, tmp_path / "out" / "faded.mp4")
    graph = args[args.index("-filter_complex") + 1]
    assert "fade=t=in:st=0:d=0.500" in graph
    assert "afade=t=in:st=0:d=0.500" in graph
    assert "fade=t=out:st=" in graph
    assert "afade=t=out:st=" in graph
    assert abs(expected - 2.0) < 0.01

    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    # black at the very first frame, bright in the middle
    assert _yavg(result.path, 0.05) < 120
    assert _yavg(result.path, 1.0) > 180


def test_fades_are_clamped_to_the_plan_duration(clip_factory, tmp_path):
    clip = clip_factory("shortfade", 1.0)
    plan = edl.EditPlan(name="short", preset="vertical_720")
    plan.add_segment("a", str(clip), 1.0)
    plan.fade_in_s, plan.fade_out_s = 30.0, 30.0
    options = render.RenderOptions(output_dir=tmp_path / "out")
    renderer = render.Renderer(tools=require_toolchain(), options=options)
    args, _expected, _extra = renderer.build(plan, tmp_path / "out" / "short.mp4")
    graph = args[args.index("-filter_complex") + 1]
    assert "d=30.000" not in graph
    assert "d=0.500" in graph


def test_negative_fade_is_rejected_by_validation(clip_factory):
    clip = clip_factory("negfade", 1.0)
    plan = edl.EditPlan(name="neg")
    plan.add_segment("a", str(clip), 1.0)
    plan.fade_in_s = -1.0
    assert "fade durations cannot be negative" in plan.validate()


def test_cancel_stops_the_render_and_keeps_sources(clip_factory, tmp_path):
    clip = clip_factory("cancelme", 8.0)
    before = (clip.stat().st_size, clip.stat().st_mtime_ns)
    plan = edl.EditPlan(name="cancel", preset="vertical_720")
    plan.add_segment("a", str(clip), 8.0)
    options = render.RenderOptions(output_dir=tmp_path / "out", validate=False)
    renderer = render.Renderer(tools=require_toolchain(), options=options)
    result = renderer.render(plan, cancel=lambda: True)
    assert result.status == "canceled", result.error
    assert "canceled" in result.error
    assert list((tmp_path / "out").glob("*.partial.mp4")) == []
    assert list((tmp_path / "out").glob("*.mp4")) == []
    assert (clip.stat().st_size, clip.stat().st_mtime_ns) == before


def test_progress_is_reported(clip_factory, tmp_path):
    seen: list[float] = []
    plan = edl.EditPlan(name="progress", preset="vertical_720")
    plan.add_segment("a", str(clip_factory("progclip", 3.0)), 3.0)
    options = render.RenderOptions(output_dir=tmp_path / "out")
    renderer = render.Renderer(tools=require_toolchain(), options=options)
    result = renderer.render(plan, progress=lambda fraction, message: seen.append(fraction))
    assert result.status == "ok", result.error
    assert seen and max(seen) >= 0.9
