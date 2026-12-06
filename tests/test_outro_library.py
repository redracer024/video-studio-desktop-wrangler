"""Outro library: unlimited per-project entries, safe removal and A/B comparison planning."""

from __future__ import annotations

from pathlib import Path

import pytest

from videostudio import db, edl, outro_library, render


def _project(conn, name="Outros"):
    return str(db.get_or_create_project(conn, name)["id"])


def test_import_keeps_every_outro_and_never_moves_files(conn, clip_factory):
    project = _project(conn)
    first = clip_factory("outro-cinematic", duration=1.5, size=(1080, 1920))
    second = clip_factory("outro-short", duration=1.0, size=(1080, 1920))
    result = outro_library.import_outros(
        conn, project, [first, second], variant="cinematic", tags="launch, Short"
    )
    assert result.ok
    assert len(result.imported) == 2
    rows = db.list_outro_clips(conn, project)
    assert len(rows) == 2
    assert all(Path(row["path"]).is_file() for row in rows)
    assert {row["duration_s"] for row in rows} == {1.5, 1.0}
    assert all("9:16" in row["aspect"] for row in rows)


def test_reimport_refreshes_one_row(conn, clip_factory):
    project = _project(conn)
    clip = clip_factory("outro-again", duration=1.0)
    first = outro_library.import_outros(conn, project, [clip]).imported[0]
    second = outro_library.import_outros(conn, project, [clip]).imported[0]
    assert first["id"] == second["id"]
    assert len(db.list_outro_clips(conn, project)) == 1


def test_libraries_are_project_scoped(conn, clip_factory):
    alpha = _project(conn, "Alpha")
    beta = _project(conn, "Beta")
    clip = clip_factory("shared-outro", duration=1.0)
    outro_library.import_outros(conn, alpha, [clip])
    assert len(db.list_outro_clips(conn, alpha)) == 1
    assert db.list_outro_clips(conn, beta) == []


def test_removal_drops_reference_but_keeps_file(conn, clip_factory):
    project = _project(conn)
    clip = clip_factory("outro-keep", duration=1.0)
    row = outro_library.import_outros(conn, project, [clip]).imported[0]
    db.delete_outro_clip(conn, str(row["id"]))
    assert db.get_outro_clip(conn, str(row["id"])) is None
    assert clip.is_file()


def test_rename_tags_favourite_and_filters(conn, clip_factory):
    project = _project(conn)
    one = outro_library.import_outros(conn, project, [clip_factory("o-one", duration=1.0)]).imported[0]
    two = outro_library.import_outros(conn, project, [clip_factory("o-two", duration=1.0)]).imported[0]
    db.update_outro_clip(conn, str(one["id"]), name="Cinematic launch", tags="Launch, hero", variant="cinematic")
    db.update_outro_clip(conn, str(two["id"]), name="Sarcastic stinger", tags="funny", variant="sarcastic", favorite=1)
    assert [row["name"] for row in db.list_outro_clips(conn, project, favorites_only=True)] == [
        "Sarcastic stinger"
    ]
    assert [row["name"] for row in db.list_outro_clips(conn, project, tag="hero")] == [
        "Cinematic launch"
    ]
    assert [row["name"] for row in db.list_outro_clips(conn, project, variant="sarcastic")] == [
        "Sarcastic stinger"
    ]
    assert db.outro_variants(conn, project) == ["cinematic", "sarcastic"]
    assert db.outro_tags(conn, project) == ["funny", "hero", "launch"]


def test_platform_defaults_are_independent_and_explicit(conn, clip_factory):
    project = _project(conn)
    cinematic = outro_library.import_outros(
        conn, project, [clip_factory("o-cine", duration=1.0)]
    ).imported[0]
    short = outro_library.import_outros(
        conn, project, [clip_factory("o-short-default", duration=0.8)]
    ).imported[0]
    db.set_outro_default(conn, project, "youtube", str(cinematic["id"]))
    db.set_outro_default(conn, project, "tiktok", str(short["id"]))
    db.set_outro_default(conn, project, "reels", "")
    assert db.get_outro_default(conn, project, "youtube") == cinematic["id"]
    assert db.get_outro_default(conn, project, "tiktok") == short["id"]
    assert db.get_outro_default(conn, project, "reels") == ""
    assert set(db.outro_defaults(conn, project)) == {"youtube", "tiktok", "reels"}
    # Deleting the library entry turns any platform default into an explicit No Outro.
    db.delete_outro_clip(conn, str(cinematic["id"]))
    assert db.get_outro_default(conn, project, "youtube") == ""


def test_apply_and_no_outro_leave_clips_alone(conn, clip_factory):
    project = _project(conn)
    row = outro_library.import_outros(
        conn, project, [clip_factory("o-apply", duration=1.2)]
    ).imported[0]
    plan = edl.EditPlan(name="A")
    plan.add_segment("asset", str(clip_factory("a-clip", duration=2.0)), 2.0)
    before = [segment.path for segment in plan.segments]
    outro_library.apply_clip(plan, row, transition="fade", transition_duration_s=0.4)
    assert plan.outro.library_id == row["id"]
    assert plan.outro.path == row["path"]
    assert plan.outro.mode == "append"
    assert plan.outro.transition == "fade"
    assert plan.outro.transition_duration_s == pytest.approx(0.4)
    assert plan.outro.trim_s == 0.0
    assert [segment.path for segment in plan.segments] == before
    outro_library.no_outro(plan)
    assert plan.outro.mode == "none" and plan.outro.path == "" and plan.outro.library_id == ""


def test_batch_rotation_is_ordered_and_shuffle_is_opt_in(conn, clip_factory):
    project = _project(conn)
    rows = outro_library.import_outros(
        conn,
        project,
        [clip_factory("rot-one", duration=1.0), clip_factory("rot-two", duration=1.0)],
    ).imported
    source = clip_factory("rot-clip", duration=2.0)
    plan_ids = []
    for index in range(3):
        plan = edl.EditPlan(name=f"P{index}")
        plan.add_segment("a", str(source), 2.0)
        plan_ids.append(edl.save_plan(conn, project, plan))
    changed = outro_library.batch_apply(
        conn, project, plan_ids, rows, transition="fade", transition_duration_s=0.3, rotate=True
    )
    assert changed == 3
    applied = [edl.load_plan(conn, plan_id).outro.path for plan_id in plan_ids]
    assert applied == [rows[0]["path"], rows[1]["path"], rows[0]["path"]]
    # Without rotate, every target gets the first choice.
    outro_library.batch_apply(conn, project, plan_ids[:2], rows, transition="none")
    assert [edl.load_plan(conn, pid).outro.path for pid in plan_ids[:2]] == [rows[0]["path"]] * 2


def test_comparison_combinations_and_short_plan(clip_factory):
    source = edl.EditPlan(name="Full")
    source.add_segment("a", str(clip_factory("cmp-clip", duration=6.0)), 6.0)
    row = {
        "id": "o1",
        "name": "Cinematic",
        "variant": "cinematic",
        "path": str(clip_factory("cmp-outro", duration=5.0)),
        "transition": "none",
        "transition_duration_s": 0.0,
        "transition_direction": "",
    }
    combos = outro_library.combinations([row], ["fade", "dissolve"], duration_s=0.5)
    assert len(combos) == 2
    short = outro_library.comparison_plan(source, combos[0], lead_s=2.0, outro_s=1.5)
    assert len(short.segments) == 1
    assert short.segments[0].duration() == pytest.approx(2.0)
    assert short.outro.trim_s == pytest.approx(1.5)
    assert short.outro_seconds() == pytest.approx(1.5)
    assert short.total_duration() < source.total_duration()
    # The full plan is untouched: comparisons are throwaway recipes.
    assert source.segments[0].duration() == pytest.approx(6.0)
    assert source.outro.path == ""


def test_comparison_preview_renders_only_the_join(clip_factory, ffmpeg_bin, tmp_path):
    clip = clip_factory("join-source", duration=4.0)
    outro = clip_factory("join-outro", duration=4.0)
    source = edl.EditPlan(name="Full")
    source.add_segment("a", str(clip), 4.0)
    source.preset = "vertical_720"
    row = {
        "id": "o1", "name": "Cinematic", "variant": "", "path": str(outro),
        "transition": "none", "transition_duration_s": 0.0, "transition_direction": "",
    }
    combo = outro_library.combinations([row], ["fade"], duration_s=0.5)[0]
    short = outro_library.comparison_plan(source, combo, lead_s=1.5, outro_s=1.5)
    short.normalize_audio = False
    renderer = render.Renderer(
        options=render.RenderOptions(
            output_dir=tmp_path, validate=False, keep_log=False,
            extra_ffmpeg_args=["-preset", "veryfast"],
        )
    )
    result = renderer.render(short, output_dir=tmp_path)
    assert result.status == "ok", result.error
    # 1.5s tail + 1.5s outro − 0.5s overlap: the whole video (8s) is never rendered.
    assert result.duration_s == pytest.approx(2.5, abs=0.35)
