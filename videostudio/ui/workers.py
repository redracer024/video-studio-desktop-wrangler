"""Background work that owns its database connection.

SQLite connections are thread-affine: a connection created on the GUI thread raises
``ProgrammingError: SQLite objects created in a thread can only be used in that same thread``
the moment a worker touches it. That is exactly what used to happen when the Settings page
handed its catalog connection to the OAuth worker.

The rule enforced here is simple: **a worker opens its own connection inside ``run()`` and
closes it before the thread exits.** Nothing that a worker needs is shared with the GUI.

``check_same_thread`` is deliberately left at its safe default (True). Disabling it would only
hide the misuse; it would not make concurrent use of one connection safe.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QThread, Signal

from .. import db
from ..publish.types import AUTH_EXPIRED, PublishError


def describe_error(exc: BaseException) -> tuple[str, str]:
    """Turn an exception into (message, kind) with advice a person can act on."""
    if isinstance(exc, PublishError):
        message = str(exc)
        if exc.kind == AUTH_EXPIRED and "Timed out" in message:
            return (
                message
                + " Reopen the browser window and finish the consent screen, or press Cancel and try again.",
                exc.kind,
            )
        if exc.kind == AUTH_EXPIRED and ("access_denied" in message or "denied" in message.lower()):
            return (message + " Choose the Google account that owns the channel and allow the upload scope.", exc.kind)
        return message, exc.kind
    if "database is locked" in str(exc).lower():
        return (
            "The catalog database is busy (another window may be writing to it). Close other copies of "
            "Video Studio or retry in a moment.",
            "transient",
        )
    return f"{type(exc).__name__}: {exc}", "permanent"


class DatabaseTask(QThread):
    """Run ``action(conn)`` on a fresh connection in this thread.

    ``action`` must not capture a connection created elsewhere — only the path.
    """

    succeeded = Signal(object)
    failed = Signal(str, str)  # message, kind
    note = Signal(str)

    def __init__(
        self,
        db_path: Path | str,
        action: Callable[[Any], Any],
        parent: Any = None,
        *,
        label: str = "",
    ) -> None:
        super().__init__(parent)
        self.db_path = Path(db_path)
        self.action = action
        self.label = label
        self.canceled = False

    def cancel(self) -> None:
        self.canceled = True
        self.requestInterruption()

    def should_cancel(self) -> bool:
        return self.canceled or self.isInterruptionRequested()

    def run(self) -> None:  # noqa: D102 - QThread API
        conn = None
        try:
            if self.label:
                self.note.emit(self.label)
            conn = db.open_database(self.db_path)
            result = self.action(conn)
        except BaseException as exc:  # noqa: BLE001 - every failure belongs in the UI
            message, kind = describe_error(exc)
            self.failed.emit(message, kind)
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - never mask the real error
                    pass
        if self.should_cancel():
            return
        self.succeeded.emit(result)
