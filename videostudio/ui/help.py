"""Keyboard shortcut reference (F1) and the persistent window layout.

The shortcut list is intentionally plain data: the dialog renders it as text, and it stays easy to
check against the real ``QShortcut`` bindings in each page.

The window layout (size, active page and every named ``QSplitter`` position) is stored in the
catalogue's ``app_setting`` table rather than a dotfile: it then travels with the same local
database the rest of the app uses, and a headless test run only ever touches its temporary
catalogue.
"""

from __future__ import annotations

import json
import sqlite3

from PySide6.QtCore import QByteArray
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

#: (section, [(keys, action), ...]) — the single source of truth for the help dialog.
SHORTCUTS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Everywhere",
        (
            ("Ctrl+1 … Ctrl+8", "Jump to Library, Viewer, Editor, Imports, Publish, R2, Coverage, Settings"),
            ("F1", "Show this shortcut reference"),
            ("Ctrl+S", "Save the editing project while the Editor is open"),
        ),
    ),
    (
        "Library",
        (
            ("A", "Approve the selected clips"),
            ("R", "Reject the selected clips"),
            ("N", "Mark the selected clips as needing review"),
            ("F", "Toggle favorite"),
            ("Ctrl+E", "Add the selected clip to the Editor timeline"),
            ("Ctrl+Shift+A", "Select every visible result"),
            ("Ctrl+F", "Focus the search field"),
        ),
    ),
    (
        "Viewer",
        (
            ("Space or K", "Play / pause"),
            ("J / L", "Back / forward 5 seconds"),
            ("M", "Mute / unmute"),
            ("F", "Fullscreen (Esc leaves it)"),
            ("↑ / ↓", "Previous / next clip"),
            ("← / →", "Previous / next clip in the same pattern"),
            ("E or Enter", "Open the current clip in the Library editor"),
        ),
    ),
    (
        "Editor",
        (
            ("Ctrl+Z", "Undo the last timeline change"),
            ("Ctrl+Shift+Z or Ctrl+Y", "Redo"),
            ("Space", "Play / pause the preview"),
            ("J / L", "Skip 5 seconds in the preview"),
            ("M", "Mute the preview"),
        ),
    ),
    (
        "Coverage",
        (
            ("Alt+↓ / Alt+↑", "Next / previous candidate video for the selected chapter"),
        ),
    ),
    (
        "Mouse",
        (
            ("Wheel over the player", "Change clip only when the player has focus"),
            ("Wheel over a page", "Scroll the page; inner lists keep their own wheel"),
            ("Click the seek bar", "Seek — it can never switch clips"),
            ("Click the picture", "Pause / resume when “click to pause” is on"),
            ("Drag timeline rows", "Reorder clips; sources are never modified"),
        ),
    ),
)

LAYOUT_KEY = "window_layout"


def layout_key(project_id: str = "") -> str:
    """Per-project layout key. The legacy global key is the fallback for upgrades."""
    return f"window_layout.{project_id}" if project_id else LAYOUT_KEY


def shortcuts_text() -> str:
    """The reference as plain text, used by the dialog."""
    lines: list[str] = []
    for section, entries in SHORTCUTS:
        lines.append(section)
        width = max(len(keys) for keys, _ in entries)
        for keys, action in entries:
            lines.append(f"  {keys.ljust(width)}   {action}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


class ShortcutsDialog(QDialog):
    """Read-only reference, reachable from the sidebar and with F1."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Keyboard shortcuts")
        self.setMinimumSize(560, 520)
        layout = QVBoxLayout(self)
        title = QLabel("Keyboard shortcuts")
        title.setObjectName("Title")
        layout.addWidget(title)
        self.text = QPlainTextEdit(shortcuts_text())
        self.text.setReadOnly(True)
        self.text.setObjectName("Shortcuts")
        layout.addWidget(self.text, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


# ---------------------------------------------------------------------- layout persistence
def load_layout(conn: sqlite3.Connection | None, project_id: str = "") -> dict:
    """Read the saved layout from the catalogue, tolerating a missing or damaged value.

    Layouts are per project; a pre-upgrade global layout is used once when the project has
    none yet, then saved under the project's own key from then on.
    """
    if conn is None:
        return {}
    try:
        row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (layout_key(project_id),)).fetchone()
        if row is None and project_id:
            row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (LAYOUT_KEY,)).fetchone()
    except sqlite3.Error:
        return {}
    if row is None:
        return {}
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_layout(
    conn: sqlite3.Connection | None, window, splitters, page: int, project_id: str = ""
) -> None:
    """Persist geometry, the active page and named splitter positions in the catalogue."""
    if conn is None:
        return
    payload = {
        "geometry": bytes(window.saveGeometry().toBase64()).decode("ascii"),
        "page": int(page),
        "splitters": {
            widget.objectName(): bytes(widget.saveState().toBase64()).decode("ascii")
            for widget in splitters
            if widget.objectName()
        },
    }
    try:
        with conn:
            conn.execute(
                "INSERT INTO app_setting (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (layout_key(project_id), json.dumps(payload)),
            )
    except sqlite3.Error:
        pass  # a layout is a convenience: never let it block closing the window


def apply_layout(window, splitters, data: dict) -> int | None:
    """Restore what ``save_layout`` wrote. Returns the page to select, if any."""
    geometry = data.get("geometry")
    if isinstance(geometry, str) and geometry:
        try:
            window.restoreGeometry(QByteArray.fromBase64(geometry.encode("ascii")))
        except (ValueError, TypeError):
            pass
    states = data.get("splitters") or {}
    if isinstance(states, dict):
        for widget in splitters:
            name = widget.objectName()
            state = states.get(name)
            if name and isinstance(state, str) and state:
                try:
                    widget.restoreState(QByteArray.fromBase64(state.encode("ascii")))
                except (ValueError, TypeError):
                    pass
    page = data.get("page")
    return int(page) if isinstance(page, int) else None


__all__ = [
    "LAYOUT_KEY",
    "SHORTCUTS",
    "ShortcutsDialog",
    "apply_layout",
    "load_layout",
    "save_layout",
    "shortcuts_text",
]
