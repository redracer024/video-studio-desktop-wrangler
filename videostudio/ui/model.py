"""Model, background thumbnail loader and delegate for the clip grid."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, QPoint, QRect, QSize, Qt, QRunnable, QThreadPool, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from .. import library, media
from ..paths import thumbnail_dir
from . import theme

ASSET_ROLE = Qt.UserRole + 1
CARD_SIZE = QSize(212, 300)


def _cache_path(path: str, mtime_ns: int) -> Path:
    digest = hashlib.sha1(f"{path}:{mtime_ns}".encode()).hexdigest()[:20]
    return thumbnail_dir() / f"{digest}.jpg"


class ThumbnailLoader(QObject):
    """Generates JPEG posters off the UI thread and caches them by path+mtime."""

    ready = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self._pending: set[str] = set()
        self._memory: dict[str, QPixmap] = {}
        thumbnail_dir().mkdir(parents=True, exist_ok=True)

    def cached(self, path: str, mtime_ns: int) -> QPixmap | None:
        key = f"{path}:{mtime_ns}"
        if key in self._memory:
            return self._memory[key]
        cache_file = _cache_path(path, mtime_ns)
        if cache_file.exists() and cache_file.stat().st_size > 0:
            pixmap = QPixmap(str(cache_file))
            if not pixmap.isNull():
                self._memory[key] = pixmap
                return pixmap
        return None

    def request(self, path: str, mtime_ns: int) -> QPixmap | None:
        pixmap = self.cached(path, mtime_ns)
        if pixmap is not None:
            return pixmap
        key = f"{path}:{mtime_ns}"
        if key in self._pending:
            return None
        self._pending.add(key)
        pool = self._pool

        class Task(QRunnable):
            def __init__(self, owner: "ThumbnailLoader", source: str, stamp: int, cache: Path) -> None:
                super().__init__()
                self.owner = owner
                self.source = source
                self.stamp = stamp
                self.cache = cache

            def run(self) -> None:
                cache_file = ""
                try:
                    if not self.cache.exists():
                        media.thumbnail(self.source, self.cache, at_s=0.5, width=360)
                    cache_file = str(self.cache)
                except Exception:
                    cache_file = ""
                try:
                    self.owner.ready.emit(self.source, cache_file)
                except RuntimeError:
                    pass  # the window closed while the poster was being generated
                finally:
                    self.owner._pending.discard(f"{self.source}:{self.stamp}")

        pool.start(Task(self, path, mtime_ns, _cache_path(path, mtime_ns)))
        return None

    def remember(self, path: str, mtime_ns: int, cache_file: str) -> None:
        if not cache_file:
            return
        pixmap = QPixmap(cache_file)
        if not pixmap.isNull():
            self._memory[f"{path}:{mtime_ns}"] = pixmap


class AssetListModel(QAbstractListModel):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._rows: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ Qt API
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        row = self._rows[index.row()]
        if role == ASSET_ROLE:
            return row
        if role == Qt.DisplayRole:
            return row.get("label") or row.get("filename")
        if role == Qt.ToolTipRole:
            return f"{row.get('label') or row.get('filename')}\n{row.get('batch_label') or ''}"
        if role == Qt.UserRole + 2:
            return row.get("id")
        return None

    # ------------------------------------------------------------------ helpers
    def set_rows(self, rows: Iterable[Any]) -> None:
        self.beginResetModel()
        self._rows = [dict(row) for row in rows]
        for row in self._rows:
            row["label"] = library.title_fallback(_AttrDict(row))
        self.endResetModel()

    def rows(self) -> list[dict[str, Any]]:
        return self._rows

    def row_at(self, index: QModelIndex) -> dict[str, Any] | None:
        if index.isValid() and 0 <= index.row() < len(self._rows):
            return self._rows[index.row()]
        return None

    def index_of(self, asset_id: str) -> int:
        for position, row in enumerate(self._rows):
            if row.get("id") == asset_id:
                return position
        return -1

    def replace_row(self, asset_id: str, row: Any) -> None:
        for position, existing in enumerate(self._rows):
            if existing.get("id") == asset_id:
                updated = dict(row)
                updated["label"] = library.title_fallback(_AttrDict(updated))
                self._rows[position] = updated
                idx = self.index(position)
                self.dataChanged.emit(idx, idx)
                return


class _AttrDict(dict):
    """dict with attribute access, letting library.title_fallback work on plain dicts."""

    def __getattr__(self, item: str) -> Any:
        try:
            return self[item]
        except KeyError as exc:  # pragma: no cover - mirrors sqlite3.Row behaviour
            raise AttributeError(item) from exc


class ClipDelegate(QStyledItemDelegate):
    """Card grid, or a dense single-line list when ``compact`` is on."""

    MIN_CARD_WIDTH = 120
    MAX_CARD_WIDTH = 340

    def __init__(
        self,
        loader: ThumbnailLoader,
        parent: QObject | None = None,
        *,
        compact: bool = False,
        card_width: int = CARD_SIZE.width(),
    ) -> None:
        super().__init__(parent)
        self.loader = loader
        self.compact = compact
        self.card_width = max(self.MIN_CARD_WIDTH, min(self.MAX_CARD_WIDTH, card_width))
        self._font_title = QFont()
        self._font_title.setPointSize(10)
        self._font_title.setWeight(QFont.DemiBold)
        self._font_meta = QFont()
        self._font_meta.setPointSize(8)

    def set_card_width(self, width: int) -> None:
        self.card_width = max(self.MIN_CARD_WIDTH, min(self.MAX_CARD_WIDTH, int(width)))

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        if self.compact:
            view = self.parent()
            width = view.viewport().width() if hasattr(view, "viewport") else 420
            return QSize(max(240, width - 4), 66)
        return QSize(self.card_width, int(self.card_width * CARD_SIZE.height() / CARD_SIZE.width()))

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if self.compact:
            self._paint_row(painter, option, index)
            return
        row = index.data(ASSET_ROLE) or {}
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = option.rect.adjusted(4, 4, -4, -4)
        card = QPainterPath()
        card.addRoundedRect(rect, 10, 10)
        selected = bool(option.state & QStyle.State_Selected)
        painter.fillPath(card, QColor(theme.BG_CARD if not selected else "#2a2d40"))
        painter.setPen(QPen(QColor(theme.ACCENT if selected else "#2f3346"), 2 if selected else 1))
        painter.drawPath(card)

        thumb_rect = QRect(rect.left() + 6, rect.top() + 6, rect.width() - 12, rect.height() - 66)
        clip = QPainterPath()
        clip.addRoundedRect(thumb_rect, 7, 7)
        painter.setClipPath(clip)
        painter.fillRect(thumb_rect, QColor("#0d0e13"))
        pixmap = self.loader.cached(row.get("path", ""), int(row.get("mtime_ns") or 0))
        if pixmap is None:
            pixmap = self.loader.request(row.get("path", ""), int(row.get("mtime_ns") or 0))
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.scaled(thumb_rect.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            source = QRect(
                max(0, (scaled.width() - thumb_rect.width()) // 2),
                max(0, (scaled.height() - thumb_rect.height()) // 2),
                thumb_rect.width(),
                thumb_rect.height(),
            )
            painter.drawPixmap(thumb_rect, scaled, source)
        else:
            painter.setPen(QColor(theme.TEXT_DIM))
            painter.setFont(self._font_meta)
            painter.drawText(thumb_rect, Qt.AlignCenter, "no preview")
        painter.setClipping(False)

        # status stripe + badges
        status = row.get("review_status", "imported")
        painter.fillRect(QRect(thumb_rect.left(), thumb_rect.top(), 4, thumb_rect.height()), QColor(theme.STATUS_COLORS.get(status, theme.TEXT_DIM)))
        if row.get("favorite"):
            painter.setPen(QColor(theme.WARN))
            painter.setFont(self._font_title)
            painter.drawText(thumb_rect.adjusted(0, 4, -8, 0), Qt.AlignRight | Qt.AlignTop, "★")
        if not row.get("prompt_record_id"):
            painter.setPen(QColor(theme.ERROR))
            painter.setFont(self._font_meta)
            painter.drawText(thumb_rect.adjusted(8, 4, 0, 0), Qt.AlignLeft | Qt.AlignTop, "UNMATCHED")
        duration = row.get("duration_s")
        if duration:
            text = f"{float(duration):.1f}s"
            metrics = QFontMetrics(self._font_meta)
            width = metrics.horizontalAdvance(text) + 12
            badge = QRect(thumb_rect.right() - width - 6, thumb_rect.bottom() - 22, width, 17)
            painter.setBrush(QColor(0, 0, 0, 170))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(badge, 5, 5)
            painter.setPen(QColor(theme.TEXT))
            painter.drawText(badge, Qt.AlignCenter, text)

        # text block
        text_left = rect.left() + 10
        text_width = rect.width() - 20
        painter.setFont(self._font_title)
        painter.setPen(QColor(theme.TEXT))
        title = row.get("label") or row.get("filename", "")
        elided = QFontMetrics(self._font_title).elidedText(title, Qt.ElideRight, text_width)
        painter.drawText(QRect(text_left, thumb_rect.bottom() + 6, text_width, 18), Qt.AlignLeft | Qt.AlignVCenter, elided)
        painter.setFont(self._font_meta)
        painter.setPen(QColor(theme.TEXT_DIM))
        bits = []
        if row.get("pattern"):
            bits.append(str(row["pattern"]))
        if row.get("width") and row.get("height"):
            bits.append(f"{row['width']}×{row['height']}")
        bits.append(status.replace("_", " "))
        meta = " · ".join(bits)
        painter.drawText(
            QRect(text_left, thumb_rect.bottom() + 26, text_width, 16),
            Qt.AlignLeft | Qt.AlignVCenter,
            QFontMetrics(self._font_meta).elidedText(meta, Qt.ElideRight, text_width),
        )
        painter.restore()

    # ------------------------------------------------------------------ list mode
    def _paint_row(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        row = index.data(ASSET_ROLE) or {}
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = option.rect.adjusted(4, 3, -4, -3)
        selected = bool(option.state & QStyle.State_Selected)
        painter.fillRect(rect, QColor(theme.BG_CARD if not selected else "#2a2d40"))
        if selected:
            painter.setPen(QPen(QColor(theme.ACCENT), 1))
            painter.drawRect(rect)

        thumb = QRect(rect.left() + 8, rect.top() + 5, 56, rect.height() - 10)
        painter.fillRect(thumb, QColor("#0d0e13"))
        pixmap = self.loader.cached(row.get("path", ""), int(row.get("mtime_ns") or 0))
        if pixmap is None:
            pixmap = self.loader.request(row.get("path", ""), int(row.get("mtime_ns") or 0))
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.scaled(thumb.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            painter.drawPixmap(thumb, scaled)
        status = row.get("review_status", "imported")
        painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), QColor(theme.STATUS_COLORS.get(status, theme.TEXT_DIM)))

        text_left = thumb.right() + 12
        text_width = max(80, rect.right() - text_left - 150)
        painter.setFont(self._font_title)
        painter.setPen(QColor(theme.TEXT))
        title = row.get("label") or row.get("filename", "")
        painter.drawText(
            QRect(text_left, rect.top() + 8, text_width, 20),
            Qt.AlignLeft | Qt.AlignVCenter,
            QFontMetrics(self._font_title).elidedText(title, Qt.ElideRight, text_width),
        )
        bits = [status.replace("_", " ")]
        if row.get("pattern"):
            bits.append(str(row["pattern"]))
        if row.get("duration_s"):
            bits.append(f"{float(row['duration_s']):.1f}s")
        if row.get("width") and row.get("height"):
            bits.append(f"{row['width']}×{row['height']}")
        painter.setFont(self._font_meta)
        painter.setPen(QColor(theme.TEXT_DIM))
        painter.drawText(
            QRect(text_left, rect.bottom() - 26, text_width, 18),
            Qt.AlignLeft | Qt.AlignVCenter,
            QFontMetrics(self._font_meta).elidedText(" · ".join(bits), Qt.ElideRight, text_width),
        )
        right = rect.right() - 8
        if row.get("favorite"):
            painter.setPen(QColor(theme.WARN))
            painter.setFont(self._font_title)
            painter.drawText(QRect(right - 60, rect.top() + 8, 60, 18), Qt.AlignRight | Qt.AlignVCenter, "★")
        if not row.get("prompt_record_id"):
            painter.setPen(QColor(theme.ERROR))
            painter.setFont(self._font_meta)
            painter.drawText(QRect(right - 130, rect.top() + 8, 66, 18), Qt.AlignRight | Qt.AlignVCenter, "UNMATCHED")
        painter.restore()
