"""End-to-end manifest interop with the website's *real* importer.

A manifest is built by the studio's own exporter (``manifest.build_manifest``) from a catalogue
whose identities are the website's (the stonewaller brutal guide). The website's own CLI adapts
it, verifies the checksum, plans it against the real manuscript registry, and applies it to a
throwaway overrides file. Nothing in the website repository is written.

Skipped when the website checkout is not on this machine.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from videostudio import coverage, db, manifest

WEBSITE = Path(os.environ.get("VIDEO_STUDIO_WEBSITE", "/home/ni/cure yourlife/cure-your-life-"))
SCRIPT = WEBSITE / "scripts" / "video-manifest-import.ts"

pytestmark = pytest.mark.skipif(
    not (SCRIPT.exists() and (WEBSITE / "node_modules").is_dir()),
    reason="the website checkout (with node_modules) is not available",
)


def _asset(conn, project_id: str, tmp: Path, name: str, *, chapter: int, key: str = "") -> str:
    path = tmp / name
    path.write_bytes(b"video")
    asset_id = db.new_id()
    now = db.utc_now()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " sha256, pattern, guide, chapter, duration_s, width, height, r2_key, imported_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 5, 1, ?, 'Stonewaller', 'brutal', ?, 10.5, 720, 1280, ?, ?, ?)",
        (asset_id, project_id, str(path), name, name, asset_id, f"Ch.{chapter}", key, now, now),
    )
    return asset_id


KEY = "video/handbooks/stonewaller/stonewaller-b{chapter:02d}-v01.mp4"


@pytest.fixture()
def studio(conn, tmp_path):
    project = db.get_or_create_project(conn, "BodySignal")["id"]
    media = tmp_path / "media"
    media.mkdir()
    first = _asset(conn, project, media, "stonewaller-b01-v01.mp4", chapter=1,
                   key=KEY.format(chapter=1))
    second = _asset(conn, project, media, "stonewaller-b02-v01.mp4", chapter=2,
                    key=KEY.format(chapter=2))
    keyless = _asset(conn, project, media, "stonewaller-b03-v01.mp4", chapter=3)

    for chapter, asset_id in ((1, first), (2, second)):
        coverage.choose(conn, project, pattern="Stonewaller", handbook="brutal",
                        chapter=chapter, asset_id=asset_id)
        coverage.approve(conn, project, pattern="Stonewaller", handbook="brutal", chapter=chapter)
    coverage.choose(conn, project, pattern="Stonewaller", handbook="brutal", chapter=3,
                    asset_id=keyless)
    coverage.approve(conn, project, pattern="Stonewaller", handbook="brutal", chapter=3)

    build = manifest.build_manifest(conn, project)
    path = manifest.write_manifest(tmp_path / "studio-manifest.json", build.payload)
    return {
        "conn": conn,
        "project": project,
        "manifest": path,
        "overrides": tmp_path / "overrides.json",
        "history": tmp_path / "history.json",
        "build": build,
    }


def run_importer(studio, *extra: str) -> tuple[dict, str]:
    command = [
        "npx", "tsx", "scripts/video-manifest-import.ts",
        "--manifest", str(studio["manifest"]),
        "--overrides", str(studio["overrides"]),
        "--history", str(studio["history"]),
        "--json",
        *extra,
    ]
    result = subprocess.run(command, cwd=WEBSITE, capture_output=True, text=True, timeout=180)
    stdout = result.stdout
    assert result.returncode == 0, result.stderr[-2000:] + stdout[-2000:]
    start = stdout.find("{")
    assert start >= 0, stdout
    plan, _end = json.JSONDecoder().raw_decode(stdout[start:])
    return plan, result.stderr


def test_a_real_studio_export_passes_the_real_importer(studio):
    assert studio["build"].payload["summary"]["assignments"] == 2
    assert [item["reason"] for item in studio["build"].skipped] == ["no-r2-key"]

    plan, _stderr = run_importer(studio)
    assert plan["applicable"] is True, plan["issues"]
    assert plan["checksum"]["verified"] is True
    assert plan["totals"]["new"] == 2
    assert plan["totals"]["skipped"] == 1
    assert plan["manifest"]["schema"] == "bodysignal.video-manifest"
    assert plan["manifest"]["mode"] == "full"
    assert {change["guideId"] for change in plan["changes"]} == {"brutal-stonewaller-house-with-no-door"}
    assert {change["chapter"] for change in plan["changes"]} == {1, 2}
    # The studio's keyless approval is carried through, labelled, and not invented as a key.
    assert plan["skipped"][0]["reason"] == "no-r2-key"

    applied, _ = run_importer(studio, "--apply")
    assert applied["totals"]["new"] == 2
    overrides = json.loads(studio["overrides"].read_text())
    guide = overrides["brutal-stonewaller-house-with-no-door"]
    assert guide["1"]["key"] == KEY.format(chapter=1)
    assert guide["1"]["source"] == "manifest"
    assert guide["2"]["key"] == KEY.format(chapter=2)
    assert "3" not in guide  # the keyless chapter was never assigned
    snapshot = studio["overrides"].read_text()

    replay, _ = run_importer(studio)
    assert replay["totals"]["new"] == 0
    assert replay["totals"]["unchanged"] == 2
    assert replay["applicable"] is True
    again, _ = run_importer(studio, "--apply")
    assert again["totals"]["new"] == 0
    assert studio["overrides"].read_text() == snapshot, "a repeated import changed the overrides"
    history = json.loads(studio["history"].read_text())
    assert len(history["imports"]) == 2


def test_manual_pins_are_reported_not_overwritten(studio):
    studio["overrides"].write_text(
        json.dumps(
            {
                "brutal-stonewaller-house-with-no-door": {
                    "1": "video/handbooks/stonewaller/human-choice.mp4"
                }
            }
        )
    )
    plan, _ = run_importer(studio)
    assert plan["applicable"] is True
    assert plan["totals"]["conflicts"] == 1
    assert plan["totals"]["new"] == 1  # chapter 2
    assert plan["issues"][0]["code"] == "manual-selection-conflict"

    allowed, _ = run_importer(studio, "--overwrite-manual", "brutal-stonewaller-house-with-no-door#1")
    assert allowed["totals"]["conflicts"] == 0
    # The authorised chapter is an update (a pin already exists); chapter 2 is new.
    assert allowed["totals"]["new"] == 1
    assert allowed["totals"]["updated"] == 1


def test_unknown_identities_block_the_import(studio):
    conn, project = studio["conn"], studio["project"]
    now = db.utc_now()
    conn.executemany(
        "INSERT INTO chapter_assignment (project_id, pattern_slug, pattern_name, handbook, chapter,"
        " r2_key, status, playback_verified, notes, updated_at, approved_at)"
        " VALUES (?, ?, ?, 'brutal', ?, ?, 'approved', 1, '', ?, ?)",
        [
            # The stonewaller brutal guide has 7 chapters; 99 is not one.
            (project, "stonewaller", "Stonewaller", 99, KEY.format(chapter=1), now, now),
            # No handbook publishes this pattern.
            (project, "sarcastic-one", "Sarcastic One", 1, "video/handbooks/sarcastic one/sarcastic one-b01-v01.mp4", now, now),
        ],
    )
    conn.commit()
    build = manifest.build_manifest(conn, project)
    manifest.write_manifest(studio["manifest"], build.payload)

    plan, _ = run_importer(studio)
    assert plan["applicable"] is False
    codes = {issue["code"] for issue in plan["issues"] if issue["blocking"]}
    assert "unknown-chapter" in codes
    assert "unknown-pattern" in codes
    # The records that do resolve are still planned; nothing is guessed for the rest.
    assert plan["totals"]["new"] == 2
    assert not studio["overrides"].exists()
