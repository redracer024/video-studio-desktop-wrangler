"""Vertical short-video viewer with a real file browser beside the player.

Desktop behaviour mirrors the PRD: Up/Down (or the wheel) walks the active queue, Left/Right moves
inside the current pattern/collection, the overlay shows a title, chips and a teaser, and the full
description expands in a scrollable sheet instead of covering the video forever.

The left panel is a searchable, filterable, sortable list of every catalogue clip. It is *the*
queue: Next/Previous and the keyboard shortcuts follow exactly the rows that survived the current
search, filters and sorting. The divider between the browser and the player is draggable and its
position is remembered per workspace.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import library
from . import theme
from .layout import SplitterWorkspace
from .model import ThumbnailLoader
from .player import VideoPlayer
from .state import AppState
from .viewer_browser import ViewerBrowser


class ViewerPage(QWidget):
    open_library = Signal(str)
    library_changed = Signal()
    fullscreen_changed = Signal(bool)

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.order: list[str] = []
        self.position = -1
        self.pattern_pool: list[str] = []
        self.pattern_index = -1
        self.repeat = False
        self._expanded = False
        self._poster_path = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        top = QHBoxLayout()
        top.setContentsMargins(16, 12, 16, 8)
        self.position_label = QLabel("")
        self.position_label.setObjectName("Meta")
        top.addWidget(self.position_label)
        top.addStretch(1)
        self.pattern_label = QLabel("")
        self.pattern_label.setObjectName("Badge")
        top.addWidget(self.pattern_label)
        self.reset_layout_button = QPushButton("Reset layout")
        self.reset_layout_button.setToolTip("Restore the default browser/player split")
        self.reset_layout_button.clicked.connect(self.reset_layout)
        top.addWidget(self.reset_layout_button)
        root.addLayout(top)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setObjectName("ViewerSplitter")
        self.browser = ViewerBrowser(state, self)
        self.splitter.addWidget(self.browser)

        stage = QWidget()
        stage.setMinimumWidth(360)
        stage_layout = QVBoxLayout(stage)
        stage_layout.setContentsMargins(8, 0, 0, 0)
        stage_layout.setSpacing(0)

        self.player_widget = VideoPlayer()
        self.loader = ThumbnailLoader(self)
        self.loader.ready.connect(self._poster_ready)
        self.player_widget.nextRequested.connect(self.next)
        self.player_widget.wheelNavigated.connect(lambda direction: self.next() if direction > 0 else self.previous())
        self.player_widget.fullscreenChanged.connect(self.fullscreen_changed.emit)
        stage_layout.addWidget(self.player_widget, 1)

        self.overlay = QFrame()
        self.overlay.setObjectName("Overlay")
        overlay_layout = QVBoxLayout(self.overlay)
        overlay_layout.setContentsMargins(18, 12, 18, 14)
        overlay_layout.setSpacing(6)

        self.title_label = QLabel("")
        self.title_label.setObjectName("Title")
        self.title_label.setWordWrap(True)
        overlay_layout.addWidget(self.title_label)

        chips = QHBoxLayout()
        chips.setSpacing(6)
        self.chip_container = QWidget()
        self.chip_layout = QHBoxLayout(self.chip_container)
        self.chip_layout.setContentsMargins(0, 0, 0, 0)
        self.chip_layout.setSpacing(6)
        chips.addWidget(self.chip_container)
        chips.addStretch(1)
        overlay_layout.addLayout(chips)

        self.teaser_label = QLabel("")
        self.teaser_label.setWordWrap(True)
        self.teaser_label.setStyleSheet(f"color:{theme.TEXT};")
        overlay_layout.addWidget(self.teaser_label)

        self.description_scroll = QScrollArea()
        self.description_scroll.setWidgetResizable(True)
        self.description_scroll.setFrameShape(QFrame.NoFrame)
        self.description_scroll.setMaximumHeight(150)
        self.description_label = QLabel("")
        self.description_label.setWordWrap(True)
        self.description_label.setStyleSheet(f"color:{theme.TEXT_DIM};")
        self.description_scroll.setWidget(self.description_label)
        self.description_scroll.setVisible(False)
        overlay_layout.addWidget(self.description_scroll)

        controls = QHBoxLayout()
        self.show_more = QPushButton("Show more")
        self.show_more.clicked.connect(self._toggle_description)
        controls.addWidget(self.show_more)
        controls.addStretch(1)
        for label, slot in (
            ("Approve", lambda: self._set_status("approved")),
            ("Reject", lambda: self._set_status("rejected")),
            ("Edit", self._edit_current),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            controls.addWidget(button)
        overlay_layout.addLayout(controls)
        stage_layout.addWidget(self.overlay)
        self.splitter.addWidget(stage)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([340, 900])
        root.addWidget(self.splitter, 1)

        self._status = QLabel("")
        self._status.setObjectName("Meta")
        self._status.setContentsMargins(18, 6, 18, 6)
        self._status.setWordWrap(True)
        # The page-level layout must keep reporting height-for-width (the title/teaser wrap), so
        # the scroll container keeps using the page's minimum height rather than its preferred one.
        policy = self._status.sizePolicy()
        policy.setHeightForWidth(True)
        self._status.setSizePolicy(policy)
        root.addWidget(self._status)

        self.browser.activated.connect(self.show_asset)
        self.browser.selection_changed.connect(self.show_asset)

        self.layout_group = SplitterWorkspace(
            self, state, "viewer", {"main": self.splitter}, defaults={"main": [340, 900]}
        )

        for keys, slot in (
            ("Up", self.previous),
            ("Down", self.next),
            ("Left", self.pattern_previous),
            ("Right", self.pattern_next),
            ("E", self._edit_current),
            ("Return", self._edit_current),
        ):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

    # ------------------------------------------------------------------ playback
    # Transport controls (play/pause, seek, volume, speed, loop, fullscreen) live in the player
    # widget; these thin delegates keep the page API stable for shortcuts and tests.
    def toggle_play(self) -> None:
        self.player_widget.toggle_playback()

    def toggle_mute(self) -> None:
        self.player_widget.toggle_mute()

    def _set_repeat(self, value: bool) -> None:
        self.repeat = value
        self.player_widget.set_loop(value)

    # ------------------------------------------------------------------ navigation
    def load_queue(self) -> None:
        """Adopt the browser's current order as the navigation queue."""
        self.order = self.browser.reload()
        if not self.order:
            self.position = -1
            return
        wanted = self.state.viewer_asset_id or ""
        self.position = self.order.index(wanted) if wanted in self.order else 0
        self.browser.set_current_id(self.order[self.position])
        self._load_current()

    def show_asset(self, asset_id: str) -> None:
        if not self.order:
            self.order = self.browser.asset_ids() or self._query_ids()
        if asset_id in self.order:
            self.position = self.order.index(asset_id)
        else:
            self.order = [asset_id]
            self.position = 0
        self.browser.set_current_id(asset_id)
        self._load_current()

    def _query_ids(self) -> list[str]:
        filt = self.state.current_filter or self.state.filter()
        rows = library.query(
            self.state.conn,
            library.AssetFilter(**{**filt.__dict__, "limit": None, "offset": 0}),
        )
        return [row["id"] for row in rows]

    def next(self) -> None:
        if self.position + 1 < len(self.order):
            self.position += 1
            self.browser.set_current_id(self.order[self.position])
            self._load_current()

    def previous(self) -> None:
        if self.position > 0:
            self.position -= 1
            self.browser.set_current_id(self.order[self.position])
            self._load_current()

    def pattern_next(self) -> None:
        if not self.pattern_pool:
            return
        self.pattern_index = min(len(self.pattern_pool) - 1, self.pattern_index + 1)
        self._load_id(self.pattern_pool[self.pattern_index], keep_pattern=True)

    def pattern_previous(self) -> None:
        if not self.pattern_pool:
            return
        self.pattern_index = max(0, self.pattern_index - 1)
        self._load_id(self.pattern_pool[self.pattern_index], keep_pattern=True)

    def _load_id(self, asset_id: str, keep_pattern: bool = False) -> None:
        if asset_id in self.order:
            self.position = self.order.index(asset_id)
        else:
            self.order = [asset_id]
            self.position = 0
        self.browser.set_current_id(asset_id)
        self._load_current(keep_pattern=keep_pattern)

    def _load_current(self, keep_pattern: bool = False) -> None:
        if not (0 <= self.position < len(self.order)):
            return
        asset_id = self.order[self.position]
        row = self.state.asset(asset_id)
        if row is None:
            return
        self.current_id = asset_id
        self.state.viewer_asset_id = asset_id
        self._remember_selection(asset_id)
        if not keep_pattern:
            pool = library.pattern_pool(self.state.conn, self.state.current_filter or self.state.filter(), asset_id)
            self.pattern_pool = [r["id"] for r in pool]
            self.pattern_index = -1
        self._render(row)

    def _remember_selection(self, asset_id: str) -> None:
        """Keep the selection across page switches and restarts (best effort, never blocking)."""
        try:
            with self.state.conn:
                self.state.conn.execute(
                    "INSERT INTO app_setting (key, value) VALUES ('viewer.last_asset', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (asset_id,),
                )
        except Exception:  # noqa: BLE001 - a remembered cursor is a convenience
            pass

    def _render(self, row) -> None:
        title = row["title"] or ""
        if not title:
            title = library.title_fallback(row)
        self.title_label.setText(title)
        teaser = row["teaser"] or ""
        self.teaser_label.setText(teaser or "No teaser yet — add one in the library panel.")
        description = row["description"] or row["prompt_text"] or ""
        self.description_label.setText(description)
        self.show_more.setVisible(bool(description) and len(description) > 160)
        if not self.show_more.isVisible():
            self._expanded = False
            self.description_scroll.setVisible(False)

        while self.chip_layout.count():
            item = self.chip_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()
        chips = []
        if row["pattern"]:
            chips.append(f"pattern · {row['pattern']}")
        if row["guide"]:
            chips.append(f"guide · {row['guide']}")
        if row["chapter"]:
            chips.append(str(row["chapter"])[:42])
        if row["collection_name"]:
            chips.append(row["collection_name"])
        if row["prompt_number"] is not None:
            chips.append(f"prompt #{row['prompt_number']}")
        chips.append(row["review_status"].replace("_", " "))
        remote_key = str(row["r2_key"] or "") if "r2_key" in row.keys() else ""
        if remote_key:
            chips.append("R2 linked")
        if not Path(row["path"] or "").is_file():
            chips.append("⚠ file missing")
        for text in chips[:5]:
            chip = QLabel(text)
            chip.setObjectName("Badge")
            self.chip_layout.addWidget(chip)

        self.position_label.setText(f"{self.position + 1} / {len(self.order)}")
        if self.pattern_pool:
            self.pattern_label.setText(
                f"◀ ▶ {row['pattern'] or row['collection_name'] or 'pattern'} · {len(self.pattern_pool)} related"
            )
        else:
            self.pattern_label.setText("")
        self._status.setText(
            f"{float(row['duration_s'] or 0):.2f}s · {row['width']}×{row['height']} · "
            f"{Path(row['path']).name}"
        )

        if Path(row["path"] or "").is_file():
            self.player_widget.set_source(row["path"], loop=self.repeat)
            self._request_poster(row)
        elif remote_key:
            self.player_widget.show_error(
                "The local file is missing. Preview the remote copy from the R2 page."
            )
        else:
            self.player_widget.show_error(f"File not found: {row['path']}")

    def _request_poster(self, row) -> None:
        """Fill the black gap before the first decoded frame with the clip's cached poster."""
        try:
            path = str(row["path"] or "")
            mtime = int(row["mtime_ns"] or 0)
        except (KeyError, IndexError):
            return
        if not path:
            return
        self._poster_path = path
        pixmap = self.loader.request(path, mtime)
        if pixmap is not None:
            self.player_widget.set_poster(pixmap)

    def _poster_ready(self, path: str, cache_file: str) -> None:
        if not cache_file or path != getattr(self, "_poster_path", ""):
            return
        from PySide6.QtGui import QPixmap

        pixmap = QPixmap(cache_file)
        if not pixmap.isNull():
            self.player_widget.set_poster(pixmap)

    def _toggle_description(self) -> None:
        self._expanded = not self._expanded
        self.description_scroll.setVisible(self._expanded)
        self.show_more.setText("Show less" if self._expanded else "Show more")

    def _set_status(self, status: str) -> None:
        asset_id = getattr(self, "current_id", None)
        if not asset_id:
            return
        library.update_asset(self.state.conn, asset_id, review_status=status)
        self.state.message(f"Marked {status.replace('_', ' ')}")
        self.library_changed.emit()
        self.browser.reload()
        self.order = self.browser.asset_ids() or self.order
        if asset_id in self.order:
            self.position = self.order.index(asset_id)
        row = self.state.asset(asset_id)
        if row is not None:
            self._render(row)

    def _edit_current(self) -> None:
        asset_id = getattr(self, "current_id", None)
        if asset_id:
            self.open_library.emit(asset_id)

    def refresh_from_library(self) -> None:
        """Keep the browser in sync when the Library changes the catalogue."""
        self.browser.reload()
        self.order = self.browser.asset_ids()
        current = self.state.viewer_asset_id
        if current in self.order:
            self.position = self.order.index(current)
            self.browser.set_current_id(current)

    # ------------------------------------------------------------------ layout
    def reset_layout(self) -> None:
        self.layout_group.reset()

    # ------------------------------------------------------------------ events
    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Down, Qt.Key_J):
            self.next()
        elif event.key() in (Qt.Key_Up, Qt.Key_K):
            self.previous()
        elif event.key() in (Qt.Key_Right, Qt.Key_L):
            self.pattern_next()
        elif event.key() in (Qt.Key_Left, Qt.Key_H):
            self.pattern_previous()
        else:
            super().keyPressEvent(event)

    def stop(self) -> None:
        self.layout_group.save()
        self.player_widget.stop()
