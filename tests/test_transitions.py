"""The transition library: catalogue, duration maths, previews and real renders.

Catalogue and accounting tests are pure Python and finish in milliseconds. The render tests produce
real MP4s and inspect them with ffmpeg: dimensions, runtime, the first and last frame, audio
continuity, orientation and frame rate.

``test_every_transition_renders`` is parametrised over the whole catalogue, so a broken effect fails
under its own name instead of hiding behind the first one that happens to run.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from videostudio import edl, media, render, transitions
from videostudio.paths import require_toolchain


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------
def _yavg(path: Path, at: float) -> float:
    return _stat(path, at, "YAVG")


def _ymax(path: Path, at: float) -> float:
    return _stat(path, at, "YMAX")


def _stat(path: Path, at: float, name: str) -> float:
    tools = require_toolchain()
    result = subprocess.run(
        [
            tools.ffmpeg, "-v", "error", "-ss", f"{at:.3f}", "-i", str(path),
            "-frames:v", "1", "-vf", "scale=8:8,signalstats,metadata=print:file=-",
            "-f", "null", "-",
        ],
        capture_output=True, text=True, timeout=120, check=False,
    )
    match = re.search(rf"lavfi\.signalstats\.{name}=([\d.]+)", result.stdout + result.stderr)
    if not match:
        raise AssertionError(f"could not read {name} at {at}s: {result.stderr[:400]}")
    return float(match.group(1))


def _render(plan: edl.EditPlan, tmp_path: Path) -> render.RenderResult:
    options = render.RenderOptions(output_dir=tmp_path / "out", validate=True, keep_log=True)
    return render.Renderer(tools=require_toolchain(), options=options).render(plan)


def _plan_with(
    clip_a: Path,
    clip_b: Path,
    key: str,
    *,
    direction: str = "",
    duration: float = 0.5,
    preset: str = "vertical_720",
) -> edl.EditPlan:
    plan = edl.EditPlan(name=f"{key} test", preset=preset)
    plan.add_segment("a", str(clip_a), media.probe(clip_a).duration_s)
    segment = plan.add_segment("b", str(clip_b), media.probe(clip_b).duration_s)
    segment.transition = key
    segment.transition_duration_s = duration
    entry = transitions.get(key)
    segment.transition_direction = (direction or entry.default_direction) if entry.directional else ""
    return plan


# ---------------------------------------------------------------------------------------------
# catalogue
# ---------------------------------------------------------------------------------------------
REQUIRED_KEYS = (
    # standard
    "fade", "fade_black", "fade_white", "dissolve", "wipe", "slide", "push", "reveal",
    "circle_open", "rect_crop", "zoom_in", "pixelize",
    # modern
    "whip", "blur_dissolve", "rgb_split", "glitch", "flash", "shake", "zoom_burst", "spin",
    "strobe",
    # 3D / depth
    "card_flip", "page_flip", "cube_turn", "door_open", "depth_zoom",
    # comedy / specialty
    "record_scratch", "smash_cut", "blackout", "signal_loss", "awkward_pause",
    "reaction_zoom", "paper_reveal",
    # extra cinematic / digital
    "film_burn", "light_leak", "scanline", "static_tv",
)


def test_the_briefed_transitions_all_exist():
    missing = [key for key in REQUIRED_KEYS if not transitions.exists(key)]
    assert missing == [], f"missing transitions: {missing}"


def test_catalogue_is_consistent():
    assert len(transitions.TRANSITIONS) > 50, "the library should be substantial"
    for key, entry in transitions.TRANSITIONS.items():
        assert entry.key == key
        assert entry.label, key
        assert entry.category in transitions.CATEGORIES, key
        assert entry.engine in ("cut", "xfade", "compose"), key
        if entry.engine == "xfade":
            assert entry.xfade, f"{key} has no xfade mapping"
            for name in entry.xfade.values():
                assert name in transitions.XFADE_NAMES, f"{key} maps to unknown xfade {name}"
        else:
            assert not entry.xfade, f"{key} cannot be an xfade entry"
        if entry.directional:
            assert entry.default_direction in entry.directions, key
            assert set(entry.directions) <= set(transitions.DIRECTIONS), key


def test_every_ffmpeg_xfade_effect_is_reachable():
    covered = {name for entry in transitions.TRANSITIONS.values() for name in entry.xfade.values()}
    missing = set(transitions.XFADE_NAMES) - covered
    assert not missing, f"these xfade effects are not in the library: {sorted(missing)}"


def test_required_categories_are_populated():
    counts: dict[str, int] = {}
    for entry in transitions.TRANSITIONS.values():
        counts[entry.category] = counts.get(entry.category, 0) + 1
    # Every category the library actually advertises must contain effects; empty buckets are
    # filtered out of browsing rather than shown as dead ends.
    for category, _label in transitions.categories():
        assert counts.get(category, 0) >= 1, f"{category} is empty"
    for category in ("fades", "wipes", "slides", "shape", "cinematic", "digital", "three_d"):
        assert counts.get(category, 0) >= 4, f"{category} has only {counts.get(category, 0)} entries"
    assert counts.get("comedy", 0) >= 5


def test_search_filters_by_category_and_keyword():
    everything = transitions.items()
    assert everything == sorted(
        everything,
        key=lambda t: (list(transitions.CATEGORIES).index(t.category), t.label.lower()),
    )
    for entry in transitions.items("three_d"):
        assert entry.category == "three_d"
    assert any(entry.key == "whip" for entry in transitions.search("blur", "cinematic"))
    assert transitions.search("definitely-not-a-transition") == []


def test_unknown_keys_fall_back_to_a_cut():
    entry = transitions.get("legacy-transition-from-an-old-plan")
    assert entry.key == "none"
    assert transitions.exists("fade")
    assert not transitions.exists("legacy-transition-from-an-old-plan")


def test_labels_carry_direction_only_where_it_applies():
    assert transitions.label_for("wipe", "left").endswith("(left)")
    assert transitions.short_label("none") == "cut"
    assert "(" not in transitions.label_for("fade")


# ---------------------------------------------------------------------------------------------
# duration accounting
# ---------------------------------------------------------------------------------------------
def test_overlap_never_exceeds_half_of_either_clip():
    assert transitions.clamp_duration("fade", 3.0, 10.0, 10.0) == 3.0
    assert transitions.clamp_duration("fade", 10.0, 1.0, 8.0) == 0.5
    assert transitions.clamp_duration("fade", 10.0, 8.0, 0.4) == 0.2
    assert transitions.clamp_duration("none", 10.0, 8.0, 8.0) == 0.0


def test_plan_duration_subtracts_each_overlap(clip_factory):
    clips = [clip_factory(f"acc{i}", 2.0) for i in range(3)]
    plan = edl.EditPlan(name="accounting")
    for index, clip in enumerate(clips):
        segment = plan.add_segment(f"s{index}", str(clip), 2.0)
        if index:
            segment.transition = "slide"
            segment.transition_duration_s = 0.5 if index == 1 else 0.7
    assert abs(plan.total_duration() - 4.8) < 1e-6
    assert plan.boundary_at(1).duration == 0.5
    assert plan.boundary_at(2).duration == 0.7
    assert plan.boundary_at(0).is_cut


def test_plan_duration_clamps_when_clips_are_short(clip_factory):
    short = clip_factory("tiny_acc", 0.6, color="red", audio=False)
    plan = edl.EditPlan(name="clamped")
    plan.add_segment("a", str(short), 0.6)
    segment = plan.add_segment("b", str(short), 0.6)
    segment.transition = "whip"
    segment.transition_duration_s = 3.0
    segment.transition_direction = "left"
    assert abs(plan.boundary_at(1).duration - 0.3) < 1e-6
    assert abs(plan.total_duration() - 0.9) < 1e-6


def test_validation_accepts_every_catalogue_key(clip_factory):
    clip = clip_factory("validate_all", 2.0)
    for key, entry in transitions.TRANSITIONS.items():
        plan = edl.EditPlan(name=f"validate {key}", preset="vertical_720")
        plan.add_segment("a", str(clip), 2.0)
        segment = plan.add_segment("b", str(clip), 2.0)
        segment.transition = key
        segment.transition_duration_s = 0.4
        segment.transition_direction = entry.default_direction if entry.directional else ""
        assert plan.validate() == [], (key, plan.validate())


def test_validation_rejects_unknown_keys_and_directions(clip_factory):
    clip = clip_factory("validate_bad", 2.0)
    plan = edl.EditPlan(name="bad")
    plan.add_segment("a", str(clip), 2.0)
    segment = plan.add_segment("b", str(clip), 2.0)
    segment.transition = "nope"
    assert any("unknown transition" in problem for problem in plan.validate())

    segment.transition = "wipe"
    segment.transition_direction = "sideways"
    assert any("unknown transition direction" in problem for problem in plan.validate())

    segment.transition = "fade"
    segment.transition_direction = "left"
    assert any("which has none" in problem for problem in plan.validate())


def test_transitions_round_trip_through_json_and_the_database(conn, clip_factory):
    clip = clip_factory("roundtrip", 2.0)
    plan = edl.EditPlan(name="round trip", preset="wide_1080")
    plan.add_segment("a", str(clip), 2.0)
    first = plan.add_segment("b", str(clip), 2.0)
    first.transition = "cube_turn"
    first.transition_duration_s = 0.75
    first.transition_direction = "right"
    second = plan.add_segment("c", str(clip), 2.0)
    second.transition = "rgb_split"
    second.transition_duration_s = 0.4

    restored = edl.EditPlan.from_json(plan.to_json())
    assert [s.transition for s in restored.segments] == ["none", "cube_turn", "rgb_split"]
    assert restored.boundary_at(1).duration == 0.75
    assert restored.boundary_at(1).direction == "right"

    project = __import__("videostudio.db", fromlist=["db"]).get_or_create_project(conn, "Transitions")
    plan_id = edl.save_plan(conn, project["id"], plan)
    loaded = edl.load_plan(conn, plan_id)
    assert loaded is not None
    assert loaded.boundary_at(1).label() == restored.boundary_at(1).label()
    assert abs(loaded.total_duration() - plan.total_duration()) < 1e-9


def test_favourites_and_presets_persist(tmp_path: Path):
    target = tmp_path / "prefs" / "transitions.json"
    prefs = transitions.Prefs()
    token = transitions.favorite_token("wipe", "up")
    assert token == "wipe:up"
    assert prefs.toggle_favorite(token) is True
    assert prefs.is_favorite(token)
    prefs.presets.append(transitions.Preset("Punchy", "zoom_burst", 0.35))
    transitions.save_prefs(prefs, target)

    reloaded = transitions.load_prefs(target)
    assert reloaded.is_favorite("wipe:up")
    assert [preset.name for preset in reloaded.presets] == ["Punchy"]
    assert reloaded.presets[0].duration == 0.35
    assert transitions.load_prefs(tmp_path / "missing.json").favorites == []


def test_preset_from_token_keeps_the_direction():
    preset = transitions.preset_from_token("slide:down", 0.55)
    assert (preset.key, preset.direction, preset.duration) == ("slide", "down", 0.55)
    assert transitions.preset_from_token("fade", 0.4).direction == ""


def test_random_choice_is_reproducible_and_never_a_cut():
    pool = transitions.items("fades")
    assert transitions.random_choice(pool, seed=7).key == transitions.random_choice(pool, seed=7).key
    for seed in range(20):
        assert transitions.random_choice(pool, seed=seed).engine != "cut"


def test_preview_graph_uses_the_same_transition_as_the_timeline(clip_factory, tmp_path: Path):
    a = clip_factory("prev_a", 2.0)
    b = clip_factory("prev_b", 2.0, color="white")
    args, total = transitions.build_preview_command(
        transitions.boundary_for("wipe", 0.5, "right"), tmp_path / "p.mp4", a, b,
        width=320, height=568, fps=25,
    )
    graph = args[args.index("-filter_complex") + 1]
    assert "xfade=transition=wiperight" in graph
    assert total > 0.5

    args, _ = transitions.build_preview_command(
        transitions.boundary_for("whip", 0.4, "left"), tmp_path / "q.mp4", a, b,
        width=320, height=568, fps=25,
    )
    graph = args[args.index("-filter_complex") + 1]
    assert "xfade" not in graph, "composed transitions must not leak into xfade"
    assert "gblur" in graph


def test_logo_card_text_only_plan_is_valid_and_branded_out_of_the_box(clip_factory):
    clip = clip_factory("card_default", 2.0)
    plan = edl.EditPlan(name="card")
    plan.add_segment("a", str(clip), 2.0)
    plan.outro.mode = "logo_card"
    plan.outro.duration_s = 1.0
    assert any("blank" in problem for problem in plan.validate())
    plan.outro.brand_name = "BodySignal"
    assert plan.validate() == []


# ---------------------------------------------------------------------------------------------
# real renders: every catalogue entry
# ---------------------------------------------------------------------------------------------
@pytest.mark.ffmpeg
@pytest.mark.parametrize("key", sorted(transitions.TRANSITIONS))
def test_every_transition_renders(key, clip_factory, tmp_path: Path):
    a = clip_factory("xr_a", 2.0, color="navy")
    b = clip_factory("xr_b", 2.0, color="orange")
    entry = transitions.TRANSITIONS[key]
    direction = entry.default_direction if entry.directional else ""
    output = tmp_path / f"{key}.mp4"
    transitions.render_preview(
        output, a, b, key=key, direction=direction, duration=0.4,
        width=160, height=284, fps=25, lead=0.3, tail=0.3,
    )
    assert output.is_file() and output.stat().st_size > 2_000
    info = media.probe(output)
    assert (info.width, info.height) == (160, 284), key
    assert abs(info.fps - 25) < 0.5, (key, info.fps)
    assert info.has_audio is True, key
    # lead 0.3 + transition 0.4 + tail 0.3; a composed/xfade boundary consumes the overlap
    expected = 1.8 if entry.engine == "cut" else 1.0
    assert abs(info.duration_s - expected) < 0.35, (key, info.duration_s)
    # no black tail and no frozen last frame
    assert _ymax(output, max(0.05, info.duration_s - 0.15)) > 10, key


@pytest.mark.ffmpeg
@pytest.mark.parametrize("key", ["fade", "wipe", "whip", "glitch", "card_flip", "cube_turn"])
def test_rendered_transition_keeps_both_clips_and_no_blank_frames(key, clip_factory, tmp_path: Path):
    black = clip_factory("dark_a", 2.0, color="black", audio=False)
    white = clip_factory("bright_b", 2.0, color="white")
    plan = _plan_with(black, white, key, duration=0.6)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert (result.validation["width"], result.validation["height"]) == (720, 1280)

    total = result.duration_s
    assert abs(total - 3.4) < 0.25, (key, total)
    assert _yavg(result.path, 0.1) < 60, f"{key}: the first frame must still be clip A"
    assert _yavg(result.path, total - 0.15) > 190, f"{key}: the last frame must be clip B"

    window_start = 2.0 - 0.6
    peaks = [_ymax(result.path, window_start + step) for step in (0.05, 0.2, 0.35, 0.5)]
    assert max(peaks) > 40, f"{key}: the transition window is black"


@pytest.mark.ffmpeg
def test_audio_stays_continuous_across_a_transition(clip_factory, tmp_path: Path):
    a = clip_factory("aud_a", 2.0)
    b = clip_factory("aud_b", 2.0, color="green")
    plan = _plan_with(a, b, "whip", duration=0.5)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    info = media.probe(result.path)
    assert info.has_audio is True
    assert abs((info.duration_s or 0) - result.duration_s) < 0.2

    tools = require_toolchain()
    silenced = subprocess.run(
        [tools.ffmpeg, "-v", "info", "-i", str(result.path), "-af",
         "silencedetect=noise=-35dB:d=0.3", "-f", "null", "-"],
        capture_output=True, text=True, timeout=180, check=False,
    ).stderr
    assert "silence_duration" not in silenced, silenced[-500:]


@pytest.mark.ffmpeg
@pytest.mark.parametrize(
    "preset,size",
    [("vertical_720", (720, 1280)), ("wide_1080", (1920, 1080))],
)
def test_orientation_is_respected(preset, size, clip_factory, tmp_path: Path):
    a = clip_factory("ori_a", 2.0, size=(1280, 704))
    b = clip_factory("ori_b", 2.0, size=(320, 568), color="teal")
    plan = _plan_with(a, b, "card_flip", direction="left", duration=0.5, preset=preset)
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert (result.validation["width"], result.validation["height"]) == size
    info = media.probe(result.path)
    assert abs(info.width / info.height - size[0] / size[1]) < 0.01


@pytest.mark.ffmpeg
def test_mixed_input_frame_rates_are_normalised(clip_factory, tmp_path: Path):
    a = clip_factory("fps24", 2.0, fps=24)
    b = clip_factory("fps60", 2.0, fps=60, color="purple")
    plan = _plan_with(a, b, "slide", duration=0.5)
    plan.fps = 30
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    info = media.probe(result.path)
    assert abs(info.fps - 30) < 0.5, info.fps
    assert abs(result.duration_s - 3.5) < 0.25, result.duration_s
    assert _ymax(result.path, result.duration_s - 0.2) > 10


@pytest.mark.ffmpeg
def test_all_cuts_in_a_four_clip_timeline_stay_in_sync(clip_factory, tmp_path: Path):
    colors = ["navy", "orange", "green", "white"]
    clips = [clip_factory(f"four_{index}", 1.5, color=color) for index, color in enumerate(colors)]
    plan = edl.EditPlan(name="four", preset="vertical_720")
    keys = ["fade", "whip", "cube_turn"]
    for index, clip in enumerate(clips):
        segment = plan.add_segment(f"s{index}", str(clip), 1.5)
        if index:
            segment.transition = keys[index - 1]
            segment.transition_duration_s = 0.4
            segment.transition_direction = transitions.get(keys[index - 1]).default_direction if transitions.get(keys[index - 1]).directional else ""
    result = _render(plan, tmp_path)
    assert result.status == "ok", result.error
    assert abs(result.duration_s - (6.0 - 3 * 0.4)) < 0.25, result.duration_s
    assert info_has_audio(result.path)


def info_has_audio(path: Path) -> bool:
    return media.probe(path).has_audio is True


# ---------------------------------------------------------------------------------------------
# review artefacts
# ---------------------------------------------------------------------------------------------
@pytest.mark.ffmpeg
def test_review_samples_can_be_rendered_on_demand(tmp_path: Path):
    """Watchable clips for human review, written only when explicitly asked for.

    The two sources are deliberately *structured* (a moving test pattern over a solid field) so a
    person can judge a wipe, a flip or a cube turn instead of guessing from flat colours.
    """
    import os

    if os.environ.get("VIDEO_STUDIO_SAMPLES", "") != "1":
        pytest.skip("set VIDEO_STUDIO_SAMPLES=1 to render review clips")
    tools = require_toolchain()
    a, b = tmp_path / "sample-pattern.mp4", tmp_path / "sample-solid.mp4"
    subprocess.run(
        [tools.ffmpeg, "-v", "error", "-y", "-f", "lavfi",
         "-i", "testsrc2=s=360x640:r=25:d=2",
         "-f", "lavfi", "-i", "sine=frequency=330:duration=2", "-t", "2",
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(a)],
        check=True, capture_output=True, timeout=180,
    )
    subprocess.run(
        [tools.ffmpeg, "-v", "error", "-y", "-f", "lavfi",
         "-i", "color=c=0x101018:s=360x640:r=25:d=2",
         "-f", "lavfi", "-i", "sine=frequency=520:duration=2", "-t", "2",
         "-vf", "drawbox=x=40:y=200:w=280:h=240:color=0xff8a3d@0.9:t=fill",
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(b)],
        check=True, capture_output=True, timeout=180,
    )
    target = Path("docs/samples/transitions")
    target.mkdir(parents=True, exist_ok=True)
    rendered = []
    for key in (
        "fade", "wipe", "whip", "glitch", "vhs", "kaleido",
        "card_flip", "page_flip", "cube_turn", "door_open", "depth_zoom",
    ):
        output = target / f"{key}.mp4"
        transitions.render_preview(
            output, a, b, key=key, duration=0.6, width=360, height=640, fps=25,
            direction=transitions.get(key).default_direction,
        )
        rendered.append(output)
    assert len(rendered) == 11
    assert all(path.stat().st_size > 5_000 for path in rendered)
