#!/usr/bin/env python3
"""Capture real screenshots of the identity review workspace at 1366×768.

The script never opens the live catalogue for writing: it copies ``library.sqlite3`` (including
the WAL) to a temporary folder, loads the website's manuscript registry there, and makes its
demonstration decisions only in that copy. Nothing from the real approval tables is touched.

Usage::

    .venv/bin/python scripts/capture_identity_review.py \
        --db ~/.local/share/video-studio/library.sqlite3 \
        --handbooks "/home/ni/cure yourlife/cure-your-life-/content-import/pattern-handbooks" \
        --out docs/screenshots/review

Screenshots are written as PNG at 1320×730 inside a 1366×768 screen budget; the window frame and
task bar are the only things they leave out.
"""

from __future__ import annotations

import argparse
import os
import shutil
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(Path.home() / ".local/share/video-studio/library.sqlite3"))
    parser.add_argument("--handbooks", required=True, help="website content-import/pattern-handbooks")
    parser.add_argument("--out", default=str(ROOT / "docs/screenshots/review"))
    parser.add_argument("--project", default="bodysignal")
    args = parser.parse_args(argv)

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ.setdefault("QT_QPA_OFFSCREEN_NO_GLX", "1")

    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import QApplication

    from videostudio import db, identity, media
    from videostudio.ui import theme
    from videostudio.ui.identity_review import IdentityReviewDialog
    from videostudio.ui.state import AppState

    workdir = Path(tempfile.mkdtemp(prefix="video-studio-review-"))
    catalog = workdir / "library.sqlite3"
    copy_database(Path(args.db).expanduser(), catalog)
    os.environ["VIDEO_STUDIO_DATA_DIR"] = str(workdir)  # thumbnails and reports stay here

    conn = db.open_database(catalog)
    project = conn.execute(
        "SELECT * FROM project WHERE slug = ? OR name = ? COLLATE NOCASE",
        (args.project, args.project),
    ).fetchone()
    if project is None:
        project = conn.execute("SELECT * FROM project ORDER BY created_at LIMIT 1").fetchone()
    if project is None:
        print("the copied catalogue has no project", file=sys.stderr)
        return 1
    registry = identity.load_registry(Path(args.handbooks).expanduser())
    identity.store_registry(conn, registry)

    app = QApplication(sys.argv[:1])
    app.setStyleSheet(theme.QSS)
    state = AppState(conn=conn, db_path=catalog)
    state.set_project(str(project["id"]))
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    poster_dir = workdir / "posters"

    def poster_for(dialog, name: str) -> None:
        clip = next(iter(dialog._current["clips"]), None) if dialog._current else None
        path = (clip or {}).get("playback_path") or ""
        if not path or not Path(path).is_file():
            return
        try:
            frame = media.thumbnail(path, poster_dir / f"{name}.jpg", width=640)
        except Exception:  # noqa: BLE001 - a screenshot without a poster is still honest
            return
        pixmap = QPixmap(str(frame))
        if not pixmap.isNull():
            dialog.player.set_poster(pixmap)

    def capture(dialog, name: str, *, poster: bool = True) -> Path:
        dialog.resize(1320, 730)
        dialog.show()
        for _ in range(8):
            app.processEvents()
        if poster:
            poster_for(dialog, name)
        dialog.player.show_controls()
        for _ in range(3):
            app.processEvents()
        target = out / f"{name}-1366x768.png"
        dialog.grab().save(str(target))
        print(f"wrote {target}")
        return target

    def select_kind(dialog, kind: str, index: int = 0) -> None:
        position = dialog.kind_combo.findData(kind)
        dialog.kind_combo.setCurrentIndex(position)
        for _ in range(3):
            app.processEvents()
        if dialog.table.rowCount() > index:
            dialog.table.selectRow(index)
            for _ in range(4):
                app.processEvents()

    # 1. Unresolved pattern codes: proposals, parsed identity, playback, explicit actions.
    patterns = IdentityReviewDialog(state)
    select_kind(patterns, "pattern")
    for _ in range(3):
        app.processEvents()
    row = next(
        (i for i, item in enumerate(patterns._visible_items()) if item["key"] == "pattern:mar"),
        0,
    )
    patterns.table.selectRow(row)
    for _ in range(4):
        app.processEvents()
    capture(patterns, "review-pattern-code")
    patterns.shutdown()

    # 2. Chapter discrepancies: manuscript headings, no suggestion, needs manual review.
    chapters = IdentityReviewDialog(state)
    select_kind(chapters, "chapter")
    capture(chapters, "review-chapter-discrepancy")

    # 3. Playback review: the real poster and transport controls, then the identity menus with a
    #    deliberate choice and note filled in — the moment before confirming.
    capture(chapters, "review-playback-controls")
    first_clip = chapters._current["clips"][0]
    chapters.set_choice(first_clip["pattern_id"] or "angry-one", first_clip["handbook"] or "brutal", 6)
    chapters.note_edit.setText("compared the chapter 6 heading with the clip")
    for _ in range(3):
        app.processEvents()
    capture(chapters, "review-confirmation-step")
    chapters.shutdown()

    # 4. A recorded decision: the same clip resolves, the chapter stays unapproved, and the
    #    summary shows the before/after counts. Demonstration only, in this copy.
    clips = chapters._current["clips"]
    decided_key = chapters._current["key"]
    asset_id = clips[0]["asset_id"]
    handbook = clips[0]["handbook"] or "brutal"
    pattern = clips[0]["pattern_id"] or ""
    identity.record_decision(
        conn,
        str(project["id"]),
        subject_kind="asset",
        subject_id=asset_id,
        action="select",
        pattern_id=pattern,
        handbook=handbook,
        chapter=6,
        evidence="screenshot run: compared with the chapter 6 heading",
        note="demonstration decision in an isolated copy",
    )
    confirmed = IdentityReviewDialog(state)
    confirmed.kind_combo.setCurrentIndex(confirmed.kind_combo.findData("chapter"))
    for _ in range(4):
        app.processEvents()
    row = next(
        (i for i, item in enumerate(confirmed._visible_items()) if item["key"] == decided_key),
        0,
    )
    if confirmed.table.rowCount():
        confirmed.table.selectRow(row)
        for _ in range(4):
            app.processEvents()
        # Show the clip that was actually decided, so the history pane proves the outcome.
        position = confirmed.clip_combo.findData(asset_id)
        if position >= 0:
            confirmed.clip_combo.setCurrentIndex(position)
            for _ in range(3):
                app.processEvents()
    capture(confirmed, "review-identity-confirmed")
    confirmed.shutdown()
    print(f"isolated copy: {catalog}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
