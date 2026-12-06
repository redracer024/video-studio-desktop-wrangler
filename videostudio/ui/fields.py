"""Small shared form widgets.

``CharCounter`` is used wherever text has a platform-imposed length: the library metadata panel
and the publishing form both show the same live “used / allowed” readout, and it turns red the
moment the text would be rejected by the platform.
"""

from __future__ import annotations

from PySide6.QtWidgets import QLabel, QWidget

from . import theme


class CharCounter(QLabel):
    """A live “used / allowed” counter that turns red past the limit."""

    def __init__(self, limit: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.limit = limit
        self._text = ""
        self.setObjectName("Meta")
        self.setToolTip(f"{limit} characters allowed")
        self.set_text("")

    def set_limit(self, limit: int) -> None:
        self.limit = limit
        self.setToolTip(f"{limit} characters allowed")
        self.set_text(self._text)

    def set_text(self, text: str) -> None:
        self._text = text or ""
        used = len(self._text)
        self.setText(f"{used} / {self.limit}")
        self.setStyleSheet(f"color:{theme.ERROR if used > self.limit else theme.TEXT_DIM};")
        self.setToolTip(
            f"{used} characters used of {self.limit} allowed"
            if used <= self.limit
            else f"{used - self.limit} character(s) over the {self.limit} limit"
        )


__all__ = ["CharCounter"]
