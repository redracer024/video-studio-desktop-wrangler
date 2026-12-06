"""Desktop entry point.

Run with ``video-studio-ui`` (or ``python -m videostudio.ui.app``). ``--screenshot`` renders the
window to a PNG with the offscreen Qt platform, which is how the UI is smoke-tested without a
display.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from .. import db
from ..paths import default_db_path, ensure_app_dirs
from .state import AppState


def use_offscreen_platform() -> str:
    """Pin Qt to the offscreen platform, overriding an inherited ``QT_QPA_PLATFORM``.

    ``setdefault`` was not enough: a desktop session exports ``QT_QPA_PLATFORM=xcb`` (KDE does),
    so a screenshot run opened a real window on the user's display and every shot was clamped to
    that window's managed size instead of the requested one.
    """
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return os.environ["QT_QPA_PLATFORM"]


#: Cuts staged by ``--screenshot-demo``. The editor's headline feature is the transition band on a
#: timeline row, which is invisible in a shot of an empty assembly.
DEMO_CUTS: tuple[tuple[str, float], ...] = (("whip", 0.35), ("cube_turn", 0.75), ("dissolve", 0.5))


def build_state(db_path: Path, project: str | None = None, create_if_missing: bool = True) -> AppState:
    from .. import projects as project_lib

    conn = db.open_database(db_path)
    state = AppState(conn=conn, db_path=db_path)
    projects = state.projects()
    if not projects and create_if_missing:
        state.ensure_project(project or "BodySignal")
    elif projects:
        wanted = project
        chosen = None
        if wanted:
            for row in projects:
                if row["name"] == wanted or row["slug"] == wanted:
                    chosen = row
                    break
        if chosen is None and not wanted:
            # Reopen where the user left off instead of always landing on the first project.
            last = project_lib.get_last_project_id(conn)
            chosen = next((row for row in projects if row["id"] == last), None)
        state.set_project((chosen or projects[0])["id"])
    elif project:
        state.ensure_project(project)
    return state


def seed_demo_assembly(window, state: AppState, clips: int = 4) -> int:
    """Stage a real assembly (clips, trims, transitions) for a documentation screenshot.

    Only reachable through ``--screenshot-demo``; nothing is written to the catalogue and no
    render is started. Returns the number of clips added.
    """
    from .. import library, transitions

    rows = library.query(
        state.conn,
        library.AssetFilter(project_id=state.project_id or None, min_duration=2.0, limit=clips),
    )
    if len(rows) < 2:
        return 0
    page = window.editor_page
    for row in rows:
        page.add_asset(row["id"])
    for index, (key, seconds) in enumerate(DEMO_CUTS, start=1):
        if index >= len(rows):
            break
        page.apply_transition(transitions.boundary_for(key, seconds), index)
    # Select a cut that carries a transition so the trim/transition controls show real values.
    page.timeline.setCurrentRow(1)
    return len(rows)


def wait_for_timeline_icons(app, page, timeout_s: float = 3.0) -> None:
    """Pump the event loop until the editor's poster thumbnails have landed.

    Thumbnails are generated on a worker pool, so a screenshot taken immediately after staging the
    assembly would show empty rows.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        items = [page.timeline.item(i) for i in range(page.timeline.count())]
        if items and all(item is not None and not item.icon().isNull() for item in items):
            return
        time.sleep(0.02)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="video-studio-ui", description="Video Studio desktop interface")
    parser.add_argument("--db", default=None, help="catalog database path")
    parser.add_argument("--project", default=None, help="project name to open")
    parser.add_argument("--screenshot", default=None, help="write a PNG of the window and exit")
    parser.add_argument(
        "--screenshot-page",
        default="library",
        choices=("library", "viewer", "editor", "imports", "publish", "settings"),
    )
    parser.add_argument(
        "--screenshot-size",
        default="",
        help="window size for --screenshot, e.g. 1366x768 (defaults to the saved/1st-run size)",
    )
    parser.add_argument(
        "--screenshot-demo",
        action="store_true",
        help="stage an assembly from the library before --screenshot (documentation images)",
    )
    args = parser.parse_args(argv)

    if args.screenshot:
        # Screenshots are a headless, silent operation: never paint on (or play into) the
        # session the command was launched from.
        use_offscreen_platform()

    ensure_app_dirs()
    from PySide6.QtWidgets import QApplication, QInputDialog

    from . import theme
    from .main_window import MainWindow

    app = QApplication(sys.argv[:1])
    app.setApplicationName("Video Studio")
    app.setOrganizationName("Video Studio")
    app.setStyleSheet(theme.QSS)

    from . import windows as window_registry

    db_path = Path(args.db).expanduser() if args.db else default_db_path()
    state = build_state(db_path, args.project)
    if not state.project_id and not args.screenshot:
        name, accepted = QInputDialog.getText(None, "New project", "Project name", text="BodySignal")
        state.ensure_project((name if accepted else "BodySignal").strip() or "BodySignal")

    window = MainWindow(state)
    window_registry.register(window)
    recovered = window_registry.recover_at_startup(state)
    if recovered:
        state.message(
            f"Recovered {recovered} interrupted job(s) from a previous session — re-queue to resume."
        )
    if args.screenshot:
        window.viewer_page.player_widget.set_volume(0)
        window.editor_page.preview.set_volume(0)
    shot_size: tuple[int, int] | None = None
    if args.screenshot and args.screenshot_size:
        try:
            width, height = (int(part) for part in args.screenshot_size.lower().split("x", 1))
            shot_size = (width, height)
            window.resize(width, height)
        except ValueError:
            print(f"ignoring --screenshot-size {args.screenshot_size!r}; expected WIDTHxHEIGHT")
    window.show()
    window.raise_()
    window.activateWindow()
    if shot_size is not None:
        # ``show()`` and page switching both let Qt re-apply layout size hints, which used to leave
        # every screenshot at the same "natural" size. Re-apply the requested size last.
        window.resize(*shot_size)

    if args.screenshot:
        pages = {"library": 0, "viewer": 1, "editor": 2, "imports": 3, "publish": 4, "settings": 5}
        target = Path(args.screenshot).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)

        def grab() -> None:
            # Switching pages resizes the newly visible page on the next layout pass; give Qt
            # that pass before grabbing, otherwise the shot shows a half-sized page.
            if shot_size is not None:
                window.resize(*shot_size)
            if args.screenshot_page == "viewer":
                # Video is a native child window: pause so the poster frame and controls are what
                # the screenshot shows (a headless X server never paints decoded frames anyway).
                window.viewer_page.player_widget.pause()
            window.layout().activate()
            if args.screenshot_demo:
                wait_for_timeline_icons(app, window.editor_page)
            for _ in range(6):
                app.processEvents()
            window.grab().save(str(target))
            app.quit()

        def capture() -> None:
            if args.screenshot_demo and not seed_demo_assembly(window, state):
                print("no clips in the catalogue; the editor screenshot will be empty")
            window.select_page(pages[args.screenshot_page])
            for _ in range(3):
                app.processEvents()
            QTimer.singleShot(400, grab)

        from PySide6.QtCore import QTimer

        QTimer.singleShot(4000, capture)
        code = app.exec()
        window_registry.unregister(window)
        try:
            state.conn.close()
        except Exception:  # noqa: BLE001 - best effort at shutdown
            pass
        return code

    code = app.exec()
    for open_window in window_registry.windows():
        window_registry.unregister(open_window)
        try:
            open_window.state.conn.close()
        except Exception:  # noqa: BLE001 - best effort at shutdown
            pass
    return code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
