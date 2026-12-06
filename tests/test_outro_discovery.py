"""Outro library: every registered and on-disk outro is selectable, and the choice renders."""

from __future__ import annotations

import shutil

import pytest

from videostudio import db, edl, outro_library


@pytest.fixture()
def project(tmp_path, clip_factory):
    conn = db.open_database(tmp_path / "outros.sqlite3")
    row = db.get_or_create_project(conn, "BodySignal")
    yield conn, row["id"], tmp_path
    conn.close()


def _outro(tmp_path, clip_factory, name: str, color: str):
    source = clip_factory(name, 1.0, (320, 568), color)
    target = tmp_path / f"{name}.mp4"
    shutil.copyfile(source, target)
    return target


def test_discovery_unions_library_presets_assemblies_and_files(project, clip_factory, tmp_path):
    conn, project_id, _ = project
    first = _outro(tmp_path, clip_factory, "outro-a", "navy")
    second = _outro(tmp_path, clip_factory, "outro-b", "green")
    third = _outro(tmp_path, clip_factory, "outro-c", "maroon")
    outro_library.import_outros(conn, project_id, [first, second])
    folder = tmp_path / "studio-outros"
    folder.mkdir()
    shutil.copyfile(third, folder / "extra-ending.mp4")

    plan = edl.EditPlan(name="Assembly")
    edl.save_plan(conn, project_id, plan)
    db.save_outro_preset(conn, "Launch ending", outro_path=str(third))

    entries = outro_library.discover_outros(conn, project_id, extra_dirs=[folder])
    paths = {str(entry["path"]) for entry in entries}
    assert str(first) in paths and str(second) in paths and str(folder / "extra-ending.mp4") in paths
    sources = {entry["source"] for entry in entries}
    assert {"library", "preset", "discovered"} <= sources
    discovered = next(entry for entry in entries if entry["path"] == str(folder / "extra-ending.mp4"))
    assert discovered["library_id"] == "" and discovered["source"] == "discovered"
    assert discovered["exists"] is True


def test_discovery_marks_missing_files_without_hiding_them(project, clip_factory, tmp_path):
    conn, project_id, _ = project
    file = _outro(tmp_path, clip_factory, "gone", "olive")
    outro_library.import_outros(conn, project_id, [file])
    file.unlink()

    entries = outro_library.discover_outros(conn, project_id)
    entry = next(item for item in entries if item["path"] == str(file))
    assert entry["exists"] is False
    assert entry["library_id"]


def test_second_outro_can_actually_be_the_assembly_ending(project, clip_factory, tmp_path):
    conn, project_id, _ = project
    first = _outro(tmp_path, clip_factory, "ending-one", "navy")
    second = _outro(tmp_path, clip_factory, "ending-two", "green")
    outro_library.import_outros(conn, project_id, [first, second])
    rows = db.list_outro_clips(conn, project_id)
    by_name = {row["name"]: row for row in rows}
    assert {"ending-one", "ending-two"} <= set(by_name)

    plan = edl.EditPlan(name="Assembly")
    plan_id = edl.save_plan(conn, project_id, plan)
    outro_library.apply_clip(plan, by_name["ending-two"])
    edl.save_plan(conn, project_id, plan, plan_id)

    reloaded = edl.load_plan(conn, plan_id)
    assert reloaded is not None
    assert reloaded.outro.path == str(second)
    assert reloaded.outro.library_id == str(by_name["ending-two"]["id"])


def test_no_outro_is_an_explicit_choice_that_persists(project, clip_factory, tmp_path):
    conn, project_id, _ = project
    file = _outro(tmp_path, clip_factory, "ending", "navy")
    outro_library.import_outros(conn, project_id, [file])
    row = db.list_outro_clips(conn, project_id)[0]

    plan = edl.EditPlan(name="No outro")
    plan_id = edl.save_plan(conn, project_id, plan)
    outro_library.apply_clip(plan, row)
    outro_library.no_outro(plan)
    edl.save_plan(conn, project_id, plan, plan_id)
    reloaded = edl.load_plan(conn, plan_id)
    assert reloaded is not None
    assert reloaded.outro.mode == "none" and reloaded.outro.path == ""
    assert reloaded.outro.library_id == ""


def test_render_plan_uses_the_selected_outro_path(project, clip_factory, tmp_path):
    """A selected library ending is the path the renderer receives — not a UI-only value."""
    conn, project_id, _ = project
    opener = _outro(tmp_path, clip_factory, "opener", "maroon")
    ending = _outro(tmp_path, clip_factory, "ending", "navy")
    outro_library.import_outros(conn, project_id, [ending])
    row = db.list_outro_clips(conn, project_id)[0]

    plan = edl.EditPlan(name="Render")
    plan.add_segment("asset-1", str(opener), 1.0, label="opener")
    outro_library.apply_clip(plan, row)
    plan_id = edl.save_plan(conn, project_id, plan)

    from videostudio import render

    args, _duration, _sized = render.Renderer(conn).build(
        edl.load_plan(conn, plan_id), tmp_path / "out.mp4"
    )
    assert str(ending) in args
