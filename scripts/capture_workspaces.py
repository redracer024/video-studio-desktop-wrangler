#!/usr/bin/env python3
"""Capture the resizable workspaces at 1366×768 on an isolated catalogue copy.

The real catalogue is copied (with its WAL/SHM) into a temporary folder first; the app window,
the outro dialog and the R2 fixture inventory only ever touch that copy, and the cache/config
directories are redirected there too. Nothing in the live library, R2 bucket or publishing
settings is read for writing.

The R2 pane has no live account in a headless capture, so it is populated with a small fixture
inventory that mirrors the BodySignal key layout (``video/handbooks/...`` plus outros). The
screenshot therefore demonstrates the tree, breadcrumbs and scoped totals, not a live scan.

Usage::

    .venv/bin/python scripts/capture_workspaces.py \
        --db ~/.local/share/video-studio/library.sqlite3 \
        --out docs/screenshots/workspaces
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def copy_database(source: Path, target: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = source.with_name(source.name + suffix) if suffix else source
        if candidate.exists():
            shutil.copyfile(candidate, target.with_name(target.name + suffix) if suffix else target)


def pump(app, seconds: float = 0.4) -> None:
    import time

    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def fixture_scan(prefix: str) -> "object":
    from videostudio import r2

    keys = [
        f"{prefix}angry-one/angry-one-b01-v01.mp4",
        f"{prefix}angry-one/angry-one-b02-v01.mp4",
        f"{prefix}angry-one/angry-one-r01-v01.mp4",
        f"{prefix}martyr/martyr-b01-v01.mp4",
        f"{prefix}martyr/martyr-b02-v01.mp4",
        f"{prefix}self-righteous-one/self-righteous-one-b01-v01.mp4",
        "video/outros/brand-logo.mp4",
        "video/renders/assembly-001.mp4",
    ]
    objects = [
        {"Key": key, "Size": 1_800_000 + index * 1000, "ETag": "", "LastModified": "2026-12-05 18:24:00"}
        for index, key in enumerate(keys)
    ]
    return r2.BucketScan(bucket="bodysignal-media", root_prefix="", objects=objects, pages=2)


def make_outro(target: Path, colour: str) -> Path:
    from videostudio.media import require_toolchain

    tools = require_toolchain()
    subprocess.run(
        [
            tools.ffmpeg, "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={colour}:s=320x568:r=30",
            "-t", "2.5", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(target),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(Path.home() / ".local/share/video-studio/library.sqlite3"))
    parser.add_argument("--out", default=str(ROOT / "docs/screenshots/workspaces"))
    parser.add_argument("--size", default="1366x768")
    args = parser.parse_args(argv)

    width, height = (int(part) for part in args.size.lower().split("x", 1))
    workdir = Path(tempfile.mkdtemp(prefix="video-studio-workspaces-"))
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ.setdefault("QT_QPA_OFFSCREEN_NO_GLX", "1")
    os.environ["VIDEO_STUDIO_CACHE_DIR"] = str(workdir / "cache")
    os.environ["VIDEO_STUDIO_CONFIG_DIR"] = str(workdir / "config")

    from PySide6.QtWidgets import QApplication

    from videostudio import db, outro_library, r2
    from videostudio.ui.main_window import MainWindow
    from videostudio.ui.outro_library import OutroLibraryDialog
    from videostudio.ui.state import AppState

    catalog = workdir / "library.sqlite3"
    copy_database(Path(args.db).expanduser(), catalog)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    app = QApplication([])
    conn = db.open_database(catalog)
    project = conn.execute(
        "SELECT project_id, COUNT(*) c FROM asset GROUP BY project_id ORDER BY c DESC LIMIT 1"
    ).fetchone()
    if project is None:
        print("no project with clips in that catalogue", file=sys.stderr)
        return 1
    state = AppState(conn=conn, db_path=catalog)
    state.set_project(project["project_id"])
    window = MainWindow(state)
    window.resize(width, height)
    window.show()
    pump(app, 0.6)

    # ------------------------------------------------------------------ Viewer
    window.select_page(1)
    pump(app, 0.8)
    viewer = window.viewer_page
    viewer.browser.view.setFocus()
    pump(app, 0.4)
    window.grab().save(str(out / f"viewer-browser-{width}x{height}.png"))
    print(f"viewer: {viewer.browser.model.rowCount()} rows in the browser, current={viewer.current_id}")

    # ------------------------------------------------------------------ Coverage
    window.select_page(6)
    coverage = window.coverage_page
    pump(app, 0.3)
    index = coverage.pattern_combo.findText("Angry One")
    if index < 0:
        index = 0
    coverage.pattern_combo.setCurrentIndex(index)
    handbook = coverage.handbook_combo.findData("brutal")
    coverage.handbook_combo.setCurrentIndex(max(0, handbook))
    pump(app, 0.4)
    target = next((i for i, row in enumerate(coverage._rows) if row.chapter == 1), 0)
    coverage.table.selectRow(target)
    pump(app, 0.6)
    window.grab().save(str(out / f"coverage-candidates-{width}x{height}.png"))
    print(
        f"coverage: chapter {coverage._current.chapter if coverage._current else '?'}, "
        f"{coverage.candidate_table.rowCount()} candidate row(s), "
        f"label={coverage.candidate_count.text()!r}"
    )
    # A second split, to show the dividers are real.
    coverage.panes.setSizes([120, height - 260])
    coverage.work.setSizes([340, 720])
    pump(app, 0.4)
    window.grab().save(str(out / f"coverage-expanded-player-{width}x{height}.png"))

    # ------------------------------------------------------------------ R2
    window.select_page(5)
    r2_page = window.r2_page
    settings, prefix = r2.settings_for_project(conn, state.project_id)
    r2_page.apply_scan(fixture_scan(prefix))
    r2_page.navigate_prefix(prefix)
    pump(app, 0.4)
    window.grab().save(str(out / f"r2-tree-{width}x{height}.png"))
    print(f"r2 fixture: {len(r2_page._scan.objects)} indexed objects under {prefix!r}")

    # ------------------------------------------------------------------ Outro library
    folder = workdir / "outros"
    folder.mkdir()
    blue = make_outro(folder / "brand-cinematic.mp4", "navy")
    green = make_outro(folder / "brand-short.mp4", "darkgreen")
    outro_library.import_outros(conn, state.project_id, [blue, green])
    dialog = OutroLibraryDialog(window, state, current_library_id="")
    dialog.resize(min(1080, width - 20), min(700, height - 30))
    dialog.show()
    pump(app, 0.8)
    dialog.list.setCurrentRow(0)
    pump(app, 0.4)
    dialog.grab().save(str(out / f"outro-library-{width}x{height}.png"))
    print(f"outro library: {dialog.list.count()} available entries")
    dialog.close()
    window.close()
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
