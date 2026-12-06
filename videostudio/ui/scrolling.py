"""Page-level scrolling.

Every page is placed inside a :class:`PageScroll`. The page fills the window, follows it when it
is resized, and -- only when the window is smaller than the page's minimum layout -- the page
scrolls instead of clipping controls off the bottom edge.

Why the geometry is driven here instead of relying on ``setWidgetResizable(True)``: a resizable
``QScrollArea`` treats the content layout's ``heightForWidth`` as a floor. Every page here has
word-wrapping labels, so ``hasHeightForWidth()`` is true, and ``QVBoxLayout`` answers with its
*preferred* height (928px for the viewer page) rather than the height the page actually needs
(448px). Qt then pads the page to that preferred height and adds a page scrollbar, which is how
the bottom controls used to end up below the fold at 1366x768 and even at 1920x1080.

``PageScroll`` therefore keeps ``widgetResizable`` off and sizes the page from
``minimumSizeHint()`` in :meth:`PageScroll._fit_content`. Inner lists and panels keep their own
scrollbars; Qt forwards a wheel event to the parent only once the inner view cannot scroll
further, so hovering a list scrolls the list, not the page.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QResizeEvent, QShowEvent
from PySide6.QtWidgets import QFrame, QScrollArea, QSizePolicy, QWidget


class PageScroll(QScrollArea):
    """A page container that fills the window and scrolls only when the page cannot shrink."""

    def __init__(self, content: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PageScroll")
        # Geometry is managed in _fit_content(); Qt's own resizable path would pad the page to
        # its preferred height because of the wrapping labels inside it.
        self.setWidgetResizable(False)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        content.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._content = content
        self.setWidget(content)
        content.installEventFilter(self)

    @property
    def content(self) -> QWidget:
        return self._content

    # ------------------------------------------------------------------ sizing
    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_content()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        self._fit_content()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self._content and event.type() == QEvent.LayoutRequest:
            # A page whose content grew (an expanded description, a longer detail label, a new
            # editor clip) re-fits itself on the next layout pass instead of scrolling
            # needlessly. The re-fit is deferred because the child's new minimum size hint is
            # only final after the event currently in flight has finished being handled.
            self._fit_content()
            QTimer.singleShot(0, self._fit_content)
        return super().eventFilter(watched, event)

    def _fit_content(self) -> None:
        content = self.widget()
        if content is None:
            return
        viewport = self.viewport().size()
        needed = content.minimumSizeHint()
        width = max(viewport.width(), needed.width())
        height = max(viewport.height(), needed.height())
        target = QSize(width, height)
        if content.size() != target:
            content.resize(target)

    def fix_minimum_height(self) -> None:
        """Give the page a floor so it scrolls before its layout collapses."""
        content = self.widget()
        if content is not None:
            content.setMinimumHeight(content.minimumSizeHint().height())
