"""Searchable, filterable file browser for the Viewer.

The viewer used to rely on Next/Previous only, which made a thousand-clip catalog unnavigable.
This panel is the missing overview: every catalogue clip in one scrollable list with its filename,
pattern, handbook, chapter and status, plus search and the filters the review workflow needs.

Rows are kept in a plain model and painted by a compact delegate, so only the visible rows ask for
a poster; thumbnails are extracted lazily by :class:`ThumbnailLoader` and cached on disk. Nothing
loads every video or poster into memory.

The order this panel returns is the order the Viewer navigates: Next/Previous walk exactly what is
on screen, after search, filters and sorting.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from .. import library
from . import theme
from .model import ThumbnailLoader
from .state import AppState

ROW_ROLE = Qt.UserRole + 1
ROW_HEIGHT = 54

SORTS: tuple[tuple[str, str], ...] = (
    ("Filename (A–Z)", "filename"),
    ("Newest imported", "newest"),
    ("Oldest imported", "oldest"),
    ("Pattern (A–Z)", "pattern"),
    ("Chapter (1→9)", "chapter"),
    ("Duration (short first)", "duration"),
)
STATUS_FILTERS: tuple[tuple[str, str], ...] = (
    ("Any status", ""),
    ("Approved", "approved"),
    ("Rejected", "rejected"),
    ("Unresolved (no catalogue match)", "unresolved"),
)
FILE_FILTERS: tuple[tuple[str, str], ...] = (
    ("Any availability", ""),
    ("Local file only", "local"),
    ("R2-linked", "r2"),
    ("Missing local file", "missing"),
)


def _chapter_number(text: str) -> int:
    match = re.search(r"\d+", text or "")
    return int(match.group()) if match else 10**6


def _imported_stamp(row: Any) -> str:
    return str(row["created_at"] or row["imported_at"] or "")


class ViewerFileModel(QAbstractListModel):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.rows: list[dict[str, Any]] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self.rows)):
            return None
        row = self.rows[index.row()]
        if role == ROW_ROLE:
            return row
        if role == Qt.DisplayRole:
            return row.get("filename", "")
        if role == Qt.ToolTipRole:
            return row.get("tooltip", "")
        return None

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def index_of(self, asset_id: str) -> int:
        for position, row in enumerate(self.rows):
            if row.get("id") == asset_id:
                return position
        return -1


class ViewerRowDelegate(QStyledItemDelegate):
    """Dense two-line rows with a lazily loaded poster."""

    def __init__(self, loader: ThumbnailLoader, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.loader = loader
        self._title = QFont()
        self._title.setPointSize(9)
        self._title.setWeight(QFont.DemiBold)
        self._meta = QFont()
        self._meta.setPointSize(8)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        return QSize(200, ROW_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        row = index.data(ROW_ROLE) or {}
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = option.rect.adjusted(2, 2, -2, -2)
        selected = bool(option.state & QStyle.State_Selected)
        painter.fillRect(rect, QColor("#2a2d40" if selected else theme.BG_CARD))
        if selected:
            painter.setPen(QPen(QColor(theme.ACCENT), 1))
            painter.drawRect(rect)
        status = row.get("review_status") or "imported"
        painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()),
                         QColor(theme.STATUS_COLORS.get(status, theme.TEXT_DIM)))

        thumb = QRect(rect.left() + 8, rect.top() + 5, 60, rect.height() - 10)
        painter.fillRect(thumb, QColor("#0d0e13"))
        pixmap = self.loader.cached(row.get("path", ""), int(row.get("mtime_ns") or 0))
        if pixmap is None:
            # Request only what is painted: off-screen rows cost nothing.
            pixmap = self.loader.request(row.get("path", ""), int(row.get("mtime_ns") or 0))
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.scaled(thumb.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            painter.drawPixmap(thumb, scaled)
        else:
            painter.setPen(QColor(theme.TEXT_DIM))
            painter.setFont(self._meta)
            painter.drawText(thumb, Qt.AlignCenter, "…" if row.get("path") else "—")

        text_left = thumb.right() + 10
        text_width = max(60, rect.right() - text_left - 66)
        painter.setFont(self._title)
        painter.setPen(QColor(theme.TEXT))
        painter.drawText(
            QRect(text_left, rect.top() + 6, text_width, 18),
            Qt.AlignLeft | Qt.AlignVCenter,
            QFontMetrics(self._title).elidedText(str(row.get("filename", "")), Qt.ElideMiddle, text_width),
        )
        painter.setFont(self._meta)
        painter.setPen(QColor(theme.TEXT_DIM))
        painter.drawText(
            QRect(text_left, rect.top() + 26, text_width, 15),
            Qt.AlignLeft | Qt.AlignVCenter,
            QFontMetrics(self._meta).elidedText(str(row.get("meta", "")), Qt.ElideRight, text_width),
        )

        # Right-hand badges: availability and status stay visible even when the text is narrow.
        badges = []
        if row.get("missing"):
            badges.append(("missing", theme.ERROR))
        elif row.get("r2_key"):
            badges.append(("R2", theme.ACCENT))
        else:
            badges.append(("local", theme.TEXT_DIM))
        painter.setFont(self._meta)
        x = rect.right() - 6
        metrics = QFontMetrics(self._meta)
        for text, colour in reversed(badges):
            width = metrics.horizontalAdvance(text) + 8
            badge = QRect(x - width, rect.top() + 6, width, 15)
            painter.setPen(QPen(QColor(colour), 1))
            painter.drawRoundedRect(badge, 4, 4)
            painter.drawText(badge, Qt.AlignCenter, text)
            x -= width + 4
        painter.restore()


class ViewerBrowser(QWidget):
    """Left-hand file browser for the Viewer."""

    selection_changed = Signal(str)
    activated = Signal(str)
    count_changed = Signal(int, int)  # shown, total

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setObjectName("ViewerBrowser")
        self.setMinimumWidth(300)
        self.setMaximumWidth(620)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 8, 8)
        layout.setSpacing(6)

        heading = QHBoxLayout()
        title = QLabel("Videos")
        title.setObjectName("Subtitle")
        heading.addWidget(title)
        heading.addStretch(1)
        self.reset_filters = QPushButton("Clear")
        self.reset_filters.setToolTip("Clear search, filters and sorting")
        self.reset_filters.clicked.connect(self.clear_filters)
        heading.addWidget(self.reset_filters)
        layout.addLayout(heading)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search filename, pattern, chapter or folder…")
        self.search.setClearButtonEnabled(True)
        self.search.setToolTip("Search the whole catalogue, not just the loaded rows")
        self.search.textChanged.connect(lambda _t: self._search_timer.start())
        layout.addWidget(self.search)

        file_row = QHBoxLayout()
        file_row.setSpacing(6)
        self.file_filter = QComboBox()
        for label, value in FILE_FILTERS:
            self.file_filter.addItem(label, value)
        self.file_filter.setToolTip("Filter by where the media lives")
        self.file_filter.currentIndexChanged.connect(lambda _i: self.reload())
        file_row.addWidget(self.file_filter, 1)
        self.status_filter = QComboBox()
        for label, value in STATUS_FILTERS:
            self.status_filter.addItem(label, value)
        self.status_filter.setToolTip("Filter by editorial status")
        self.status_filter.currentIndexChanged.connect(lambda _i: self.reload())
        file_row.addWidget(self.status_filter, 1)
        layout.addLayout(file_row)

        self.sort_combo = QComboBox()
        for label, value in SORTS:
            self.sort_combo.addItem(label, value)
        self.sort_combo.setToolTip("Sorting also decides what Next / Previous walks")
        self.sort_combo.currentIndexChanged.connect(lambda _i: self.reload())
        layout.addWidget(self.sort_combo)

        self.model = ViewerFileModel(self)
        self.loader = ThumbnailLoader(self)
        self.view = QListView()
        self.view.setModel(self.model)
        self.view.setItemDelegate(ViewerRowDelegate(self.loader, self))
        self.view.setSelectionMode(QAbstractItemView.SingleSelection)
        self.view.setUniformItemSizes(True)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.view.setObjectName("ViewerFileList")
        self.view.setMinimumHeight(140)
        self.view.selectionModel().currentChanged.connect(self._current_changed)
        self.view.doubleClicked.connect(lambda _index: self._activate_current())
        self.view.activated.connect(lambda _index: self._activate_current())
        layout.addWidget(self.view, 1)

        self.count_label = QLabel("No videos loaded")
        self.count_label.setObjectName("Meta")
        self.count_label.setWordWrap(True)
        layout.addWidget(self.count_label)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(220)
        self._search_timer.timeout.connect(self.reload)
        self._suppress = False
        self._total = 0
        self.reload()

    # ------------------------------------------------------------------ data
    def _base_filter(self) -> library.AssetFilter:
        return library.AssetFilter(
            project_id=self.state.project_id or None,
            wide_search=self.search.text().strip() or None,
            limit=None,
            offset=0,
        )

    def _rows(self) -> list[dict[str, Any]]:
        if not self.state.project_id:
            return []
        try:
            rows = library.query(self.state.conn, self._base_filter())
        except Exception:  # noqa: BLE001 - a broken catalogue must not blank the whole page
            return []
        status = self.status_filter.currentData() or ""
        availability = self.file_filter.currentData() or ""
        out: list[dict[str, Any]] = []
        for row in rows:
            path = str(row["path"] or "")
            missing = not path or not Path(path).is_file()
            r2_key = str(row["r2_key"] or "") if "r2_key" in row.keys() else ""
            if availability == "local" and (missing or r2_key):
                continue
            if availability == "r2" and not r2_key:
                continue
            if availability == "missing" and not missing:
                continue
            if status == "approved" and row["review_status"] != "approved":
                continue
            if status == "rejected" and row["review_status"] != "rejected":
                continue
            if status == "unresolved" and row["prompt_record_id"]:
                continue
            entry = dict(row)
            entry["missing"] = missing
            entry["r2_key"] = r2_key
            entry["meta"] = self._meta_text(entry)
            entry["tooltip"] = self._tooltip(entry)
            out.append(entry)
        self._sort(out)
        return out

    @staticmethod
    def _meta_text(row: dict[str, Any]) -> str:
        bits = []
        if row.get("pattern"):
            bits.append(str(row["pattern"]))
        guide = str(row.get("guide") or "")
        chapter = str(row.get("chapter") or "")
        if guide or chapter:
            bits.append(" ".join(part for part in (guide, f"ch.{chapter}" if chapter else "") if part))
        duration = float(row.get("duration_s") or 0)
        if duration:
            bits.append(f"{duration:.1f}s")
        bits.append(str(row.get("review_status") or "").replace("_", " "))
        return " · ".join(bits)

    @staticmethod
    def _tooltip(row: dict[str, Any]) -> str:
        lines = [str(row.get("filename") or ""), str(row.get("path") or "")]
        if row.get("pattern"):
            lines.append(f"pattern: {row['pattern']}")
        if row.get("guide") or row.get("chapter"):
            lines.append(f"handbook: {row.get('guide') or '—'} · chapter {row.get('chapter') or '—'}")
        if row.get("collection_name") or row.get("batch_label"):
            lines.append(f"folder: {row.get('collection_name') or row.get('batch_label')}")
        if row.get("r2_key"):
            lines.append(f"R2: {row['r2_key']}")
        if row.get("missing"):
            lines.append("⚠ the local file is missing")
        return "\n".join(lines)

    def _sort(self, rows: list[dict[str, Any]]) -> None:
        key = self.sort_combo.currentData() or "filename"
        if key == "newest":
            rows.sort(key=_imported_stamp, reverse=True)
        elif key == "oldest":
            rows.sort(key=_imported_stamp)
        elif key == "pattern":
            rows.sort(key=lambda r: (str(r.get("pattern") or "~"), str(r.get("filename") or "")))
        elif key == "chapter":
            rows.sort(key=lambda r: (_chapter_number(str(r.get("chapter") or "")),
                                     str(r.get("pattern") or ""), str(r.get("filename") or "")))
        elif key == "duration":
            rows.sort(key=lambda r: float(r.get("duration_s") or 0))
        else:
            rows.sort(key=lambda r: str(r.get("filename") or "").lower())

    # ------------------------------------------------------------------ public API
    def reload(self, *, keep_selection: bool = True) -> list[str]:
        wanted = self.current_id() if keep_selection else ""
        self._total = self._count_total()
        rows = self._rows()
        self._suppress = True
        try:
            self.model.set_rows(rows)
            ids = [str(row["id"]) for row in rows]
            if wanted and wanted in ids:
                self.view.setCurrentIndex(self.model.index(ids.index(wanted), 0))
                self.view.scrollTo(self.model.index(ids.index(wanted), 0), QAbstractItemView.EnsureVisible)
            elif ids:
                self.view.setCurrentIndex(self.model.index(0, 0))
            self._update_count(len(rows))
        finally:
            self._suppress = False
        self.count_changed.emit(len(rows), self._total)
        return [str(row["id"]) for row in rows]

    def _count_total(self) -> int:
        if not self.state.project_id:
            return 0
        try:
            return library.count(self.state.conn, library.AssetFilter(project_id=self.state.project_id, limit=None))
        except Exception:  # noqa: BLE001
            return len(self.model.rows)

    def _update_count(self, shown: int) -> None:
        if not self.state.project_id:
            self.count_label.setText("Open a project to browse videos.")
            return
        filtered = bool(self.search.text().strip() or self.file_filter.currentData() or self.status_filter.currentData())
        scope = "matching filters" if filtered else "in this project"
        self.count_label.setText(f"{shown} of {self._total} video(s) {scope}")

    def clear_filters(self) -> None:
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.file_filter.setCurrentIndex(0)
        self.status_filter.setCurrentIndex(0)
        self.sort_combo.setCurrentIndex(0)
        self.reload()

    def asset_ids(self) -> list[str]:
        return [str(row["id"]) for row in self.model.rows]

    def current_id(self) -> str:
        index = self.view.currentIndex()
        if not index.isValid():
            return ""
        row = self.model.rows[index.row()] if 0 <= index.row() < len(self.model.rows) else None
        return str(row["id"]) if row else ""

    def set_current_id(self, asset_id: str, *, select: bool = True) -> bool:
        index = self.model.index_of(asset_id)
        if index < 0:
            return False
        if select:
            self._suppress = True
            try:
                self.view.setCurrentIndex(self.model.index(index, 0))
                self.view.scrollTo(self.model.index(index, 0), QAbstractItemView.EnsureVisible)
            finally:
                self._suppress = False
        return True

    def select_index(self, index: int) -> str:
        if not self.model.rows:
            return ""
        index = max(0, min(len(self.model.rows) - 1, int(index)))
        self._suppress = True
        try:
            self.view.setCurrentIndex(self.model.index(index, 0))
            self.view.scrollTo(self.model.index(index, 0), QAbstractItemView.EnsureVisible)
        finally:
            self._suppress = False
        return self.current_id()

    def focus_search(self) -> None:
        self.search.setFocus()
        self.search.selectAll()

    # ------------------------------------------------------------------ events
    def _current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if self._suppress or not current.isValid():
            return
        asset_id = self.current_id()
        if asset_id:
            self.selection_changed.emit(asset_id)

    def _activate_current(self) -> None:
        asset_id = self.current_id()
        if asset_id:
            self.activated.emit(asset_id)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._activate_current()
            return
        super().keyPressEvent(event)


__all__ = ["ViewerBrowser", "ViewerFileModel", "ViewerRowDelegate"]
