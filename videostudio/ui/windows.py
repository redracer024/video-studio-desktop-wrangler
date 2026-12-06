"""Independent application windows, one project per window.

Every window owns a private SQLite connection (connections are never shared across threads
or windows) against the same catalogue file. Concurrency between windows — in this process or
another — is coordinated in the database, not in memory: WAL mode, busy timeouts, atomic job
claims and transfer leases mean two windows can safely work side by side, and crash recovery
runs every time a window opens.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .main_window import MainWindow

_WINDOWS: list[MainWindow] = []


def windows() -> list[MainWindow]:
    return list(_WINDOWS)


def register(window: MainWindow) -> None:
    if window not in _WINDOWS:
        _WINDOWS.append(window)


def unregister(window: MainWindow) -> None:
    try:
        _WINDOWS.remove(window)
    except ValueError:
        pass


def window_for_project(project_id: str) -> MainWindow | None:
    for window in _WINDOWS:
        try:
            if window.state.project_id == project_id:
                return window
        except (AttributeError, RuntimeError):
            continue
    return None


def open_project_window(db_path: str | Path, project_id: str | None = None) -> MainWindow:
    """Open a new window bound to one project, with its own connection and recovery."""
    from .. import db
    from .main_window import MainWindow
    from .state import AppState

    db_path = Path(db_path).expanduser()
    conn = db.open_database(db_path)
    state = AppState(conn=conn, db_path=db_path)
    available = state.projects()
    if project_id:
        match = next((row for row in available if row["id"] == project_id), None)
        if match is not None:
            state.set_project(match["id"])
    if not state.project_id and available:
        from .. import projects as project_lib

        last = project_lib.get_last_project_id(conn)
        match = next((row for row in available if row["id"] == last), None)
        state.set_project((match or available[0])["id"])
    recovered = recover_at_startup(state)
    window = MainWindow(state)
    register(window)
    if recovered:
        state.message(
            f"Recovered {recovered} interrupted job(s) from a previous session — re-queue to resume."
        )
    window.show()
    try:
        window.raise_()
        window.activateWindow()
    except Exception:  # noqa: BLE001 - window managers vary; showing is what matters
        pass
    return window


def recover_at_startup(state) -> int:
    """Reclaim jobs and transfers orphaned by crashed workers. Returns the count recovered."""
    from .. import db

    total = 0
    try:
        total += len(db.recover_stale_publish_jobs(state.conn))
    except Exception:  # noqa: BLE001 - recovery must never block opening a window
        pass
    try:
        total += len(db.recover_stale_r2_transfers(state.conn))
    except Exception:  # noqa: BLE001 - recovery must never block opening a window
        pass
    return total
