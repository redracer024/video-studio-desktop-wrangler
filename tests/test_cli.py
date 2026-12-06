from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from videostudio.cli import main


def run(capsys, *args: str) -> tuple[int, str]:
    code = main(list(args))
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_full_cli_workflow(capsys, tmp_path, synthetic_batch, clip_factory):
    database = str(tmp_path / "cli.sqlite3")
    code, out = run(capsys, "--db", database, "init", "--project", "Alpha")
    assert code == 0 and "Alpha" in out

    code, out = run(capsys, "--db", database, "add-root", str(synthetic_batch["root"]), "--project", "Alpha")
    assert code == 0 and "root" in out

    code, out = run(capsys, "--db", database, "import", "--project", "Alpha", "--workers", "2", "--quiet")
    assert code == 0, out
    assert "new" in out

    code, out = run(capsys, "--db", database, "ls", "--project", "Alpha")
    assert code == 0
    assert "batch3__prompt-001__wk-b01.mp4" not in out  # column is the title, not the filename
    assert "DRAWBRIDGE" in out

    asset_id = _first_asset_id(database)
    code, out = run(capsys, "--db", database, "show", asset_id[:8])
    assert code == 0
    assert "prompt" in out and "review" in out

    code, out = run(capsys, "--db", database, "review", asset_id[:8], "--status", "approved", "--title", "Chosen", "--tag", "recovery")
    assert code == 0
    code, out = run(capsys, "--db", database, "ls", "--project", "Alpha", "--status", "approved")
    assert "Chosen" in out

    code, out = run(capsys, "--db", database, "conflicts")
    assert code == 0 and "missing" in out.lower()

    plan_path = tmp_path / "plan.json"
    code, out = run(
        capsys,
        "--db",
        database,
        "assemble",
        asset_id[:8],
        "--name",
        "Solo",
        "--preset",
        "vertical_720",
        "--json-out",
        str(plan_path),
    )
    assert code == 0, out
    plan = json.loads(plan_path.read_text())
    assert plan["segments"] and plan["preset"] == "vertical_720"

    outro = clip_factory("cli_outro", 1.0, color="white")
    out_dir = tmp_path / "renders"
    code, out = run(
        capsys,
        "--db",
        database,
        "render",
        "--plan",
        str(plan_path),
        "--outro",
        str(outro),
        "--out",
        str(out_dir),
        "--quiet",
    )
    assert code == 0, out
    assert "wrote" in out
    produced = list(out_dir.glob("*.mp4"))
    assert len(produced) == 1

    export = tmp_path / "meta.csv"
    code, out = run(capsys, "--db", database, "export-metadata", "--out", str(export), "--project", "Alpha")
    assert code == 0 and export.exists()
    assert "filename" in export.read_text()

    code, out = run(capsys, "--db", database, "stats", "--project", "Alpha")
    assert code == 0 and "asset" in out


def _first_asset_id(database: str) -> str:
    import sqlite3

    connection = sqlite3.connect(database)
    try:
        row = connection.execute("SELECT id FROM asset ORDER BY filename LIMIT 1").fetchone()
        return row[0]
    finally:
        connection.close()


def test_parse_command_on_real_folder(capsys, real_root):
    code, out = run(capsys, "parse", str(real_root), "--limit", "3")
    assert code == 0
    assert "manifests:" in out
    assert "entries:" in out


def test_render_without_project_still_writes_file(capsys, tmp_path, synthetic_batch, clip_factory):
    database = str(tmp_path / "np.sqlite3")
    run(capsys, "--db", database, "init", "--project", "Alpha")
    run(capsys, "--db", database, "add-root", str(synthetic_batch["root"]), "--project", "Alpha")
    run(capsys, "--db", database, "import", "--project", "Alpha", "--quiet")
    asset_id = _first_asset_id(database)
    out_dir = tmp_path / "np_renders"
    code, out = run(capsys, "--db", database, "render", asset_id[:8], "--out", str(out_dir), "--quiet")
    assert code == 0, out
    assert len(list(out_dir.glob("*.mp4"))) == 1


def test_bad_render_reports_failure(capsys, tmp_path):
    database = str(tmp_path / "bad.sqlite3")
    run(capsys, "--db", database, "init", "--project", "Alpha")
    plan_path = tmp_path / "empty.json"
    plan_path.write_text(json.dumps({"name": "Empty", "segments": [], "preset": "vertical_1080"}))
    code, out = run(capsys, "--db", database, "render", "--plan", str(plan_path), "--out", str(tmp_path / "r"), "--quiet")
    assert code == 1
    assert "no clips" in out
