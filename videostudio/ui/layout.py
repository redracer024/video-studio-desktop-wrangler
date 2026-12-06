"""Per-workspace splitter layouts: draggable panels that survive page switches and restarts.

Every workspace page names its splitters (``main``, ``candidates``, ``preview`` …). Positions are
stored in the catalogue's ``app_setting`` table under a key scoped to the workspace, the splitter
name and the project — exactly like the window layout in :mod:`videostudio.ui.help`, so a headless
test run only touches its temporary catalogue.

Restoring is deliberately defensive: a stored state can be stale (a panel was added or removed),
so anything that fails to restore falls back to the page's own default sizes and a Reset action is
always available.
"""

from __future__ import annotations

import sqlite3

from PySide6.QtCore import QByteArray, QObject, QTimer
from PySide6.QtWidgets import QSplitter

#: Saved under ``layout.<scope>.<workspace>.splitter.<name>``.
KEY_TEMPLATE = "layout.{scope}.{workspace}.splitter.{name}"


def _key(project_id: str, workspace: str, name: str) -> str:
    scope = project_id or "global"
    return KEY_TEMPLATE.format(scope=scope, workspace=workspace, name=name)


def load_splitter_state(
    conn: sqlite3.Connection | None, project_id: str, workspace: str, name: str
) -> QByteArray | None:
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT value FROM app_setting WHERE key = ?", (_key(project_id, workspace, name),)
        ).fetchone()
    except sqlite3.Error:
        return None
    value = str(row["value"] or "") if row else ""
    if not value:
        return None
    try:
        return QByteArray.fromBase64(value.encode("ascii"))
    except (ValueError, TypeError):
        return None


def save_splitter_state(
    conn: sqlite3.Connection | None,
    project_id: str,
    workspace: str,
    name: str,
    splitter: QSplitter,
) -> None:
    if conn is None or not name:
        return
    state = bytes(splitter.saveState().toBase64()).decode("ascii")
    try:
        with conn:
            conn.execute(
                "INSERT INTO app_setting (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_key(project_id, workspace, name), state),
            )
    except sqlite3.Error:
        pass  # a layout is a convenience: never let it break a page


class SplitterWorkspace(QObject):
    """Owns the named splitters of one workspace and keeps their positions.

    ``defaults`` are the initial pixel sizes per splitter; they are also what Reset restores.
    Positions are written 400 ms after the last drag so a continuous drag does not hammer the
    catalogue, and again explicitly on demand (page switch, project switch, window close).
    """

    SAVE_DELAY_MS = 400

    def __init__(
        self,
        parent: QObject | None,
        state,
        workspace: str,
        splitters: dict[str, QSplitter],
        defaults: dict[str, list[int]] | None = None,
    ) -> None:
        super().__init__(parent)
        self.state = state
        self.workspace = workspace
        self.splitters = dict(splitters)
        self.defaults: dict[str, list[int]] = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self.SAVE_DELAY_MS)
        self._timer.timeout.connect(self.save)
        for name, splitter in self.splitters.items():
            splitter.setObjectName(f"Splitter_{workspace}_{name}")
            splitter.setChildrenCollapsible(False)
            splitter.setHandleWidth(6)
            self.defaults[name] = list((defaults or {}).get(name) or splitter.sizes())
            splitter.splitterMoved.connect(self._schedule_save)
        self.restore()
        try:
            state.hub.project_changed.connect(lambda _pid: self.restore())
        except (AttributeError, RuntimeError, TypeError):
            pass

    # ------------------------------------------------------------------ storage
    def _schedule_save(self, *_args) -> None:
        self._timer.start()

    def save(self) -> None:
        if self._timer.isActive():
            self._timer.stop()
        project_id = getattr(self.state, "project_id", "") or ""
        for name, splitter in self.splitters.items():
            save_splitter_state(self.state.conn, project_id, self.workspace, name, splitter)

    def restore(self) -> None:
        """Apply the saved positions for the active project, else the defaults.

        Called on construction and whenever the project changes. A saved state that no longer
        matches the widgets is ignored rather than forced.
        """
        project_id = getattr(self.state, "project_id", "") or ""
        for name, splitter in self.splitters.items():
            stored = load_splitter_state(self.state.conn, project_id, self.workspace, name)
            restored = False
            if stored is not None and not stored.isEmpty():
                try:
                    restored = bool(splitter.restoreState(stored))
                except (ValueError, TypeError):
                    restored = False
            if not restored:
                wanted = self.defaults.get(name)
                if wanted and len(wanted) == splitter.count():
                    splitter.setSizes(wanted)

    def reset(self) -> None:
        """Drop the saved positions and go back to the page defaults."""
        project_id = getattr(self.state, "project_id", "") or ""
        for name, splitter in self.splitters.items():
            wanted = self.defaults.get(name)
            if wanted and len(wanted) == splitter.count():
                splitter.setSizes(wanted)
            try:
                with self.state.conn:
                    self.state.conn.execute(
                        "DELETE FROM app_setting WHERE key = ?",
                        (_key(project_id, self.workspace, name),),
                    )
            except sqlite3.Error:
                pass
        self.restore()


def nudge(splitter: QSplitter, index: int, delta: int) -> None:
    """Move one divider by ``delta`` pixels, clamped by the children's minimum sizes.

    Keyboard-driven resizing (Ctrl+Alt+←/→) uses this: the same splitter handle, the same limits,
    so a panel can never be dragged below its usable minimum.
    """
    sizes = splitter.sizes()
    if not (0 < index < len(sizes)):
        return
    moved = max(1, delta)
    low = splitter.widget(index - 1).minimumWidth() if splitter.orientation() == splitter.Horizontal else splitter.widget(index - 1).minimumHeight()
    high = splitter.widget(index).minimumWidth() if splitter.orientation() == splitter.Horizontal else splitter.widget(index).minimumHeight()
    moved = min(moved, max(0, sizes[index - 1] - low))
    moved = min(moved, max(0, sizes[index] - high))
    if moved <= 0:
        return
    sizes[index - 1] -= moved
    sizes[index] += moved
    splitter.setSizes(sizes)


__all__ = [
    "SplitterWorkspace",
    "load_splitter_state",
    "nudge",
    "save_splitter_state",
]
