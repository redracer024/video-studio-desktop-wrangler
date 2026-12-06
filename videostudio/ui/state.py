"""Shared UI state: the catalog connection, active project and cross-page signals."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from .. import db, library


class LibrarySignalHub(QObject):
    """Signals that keep pages in sync without them importing each other."""

    library_changed = Signal()
    project_changed = Signal(str)
    add_to_assembly = Signal(str)  # asset id
    open_in_viewer = Signal(str)  # asset id
    status_message = Signal(str)


@dataclass
class AppState:
    conn: sqlite3.Connection
    db_path: Path
    project_id: str = ""
    project_name: str = ""
    #: The Viewer's remembered clip, so switching pages returns to the same video rather than
    #: jumping back to the first row.
    viewer_asset_id: str = ""

    def __post_init__(self) -> None:
        self.hub = LibrarySignalHub()
        self.current_filter: library.AssetFilter | None = None

    # ------------------------------------------------------------------ projects
    def projects(self) -> list[sqlite3.Row]:
        return library.projects(self.conn)

    def ensure_project(self, name: str) -> sqlite3.Row:
        project = db.get_or_create_project(self.conn, name)
        self.set_project(project["id"])
        return project

    def set_project(self, project_id: str) -> None:
        from .. import projects as project_lib

        self.project_id = project_id
        row = self.conn.execute("SELECT name FROM project WHERE id = ?", (project_id,)).fetchone()
        self.project_name = row["name"] if row else ""
        try:
            db.push_recent_project(self.conn, project_id)
            project_lib.set_last_project_id(self.conn, project_id)
            self.conn.commit()
        except Exception:  # noqa: BLE001 - bookkeeping must never break a project switch
            pass
        self.hub.project_changed.emit(project_id)

    # ------------------------------------------------------------------ helpers
    def filter(self, **kwargs) -> library.AssetFilter:
        return library.AssetFilter(project_id=self.project_id or None, **kwargs)

    def asset(self, asset_id: str) -> sqlite3.Row | None:
        return library.get_asset(self.conn, asset_id)

    def notify_changed(self) -> None:
        self.hub.library_changed.emit()

    def message(self, text: str) -> None:
        self.hub.status_message.emit(text)
