"""Visual transition browser.

The browser exists so a transition can be judged before it lands on the timeline. It shows the same
filter graph the renderer will use: the preview is produced by
:func:`videostudio.transitions.render_preview`, which calls the same ``apply_boundary`` code path as
``Renderer.build``. Nothing is simulated in Qt.

Layout: categories on the left, a searchable list of tiles in the middle, a looping preview and the
controls for length/direction on the right.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .. import transitions
from ..paths import cache_dir
from .player import VideoPlayer

PREVIEW_SIZE = QSize(270, 480)
TOKEN_ROLE = Qt.UserRole + 1


class PreviewWorker(QThread):
    """Render one transition preview (and the sample clips it needs) off the UI thread."""

    ready = Signal(str, str)  # token, path
    failed = Signal(str, str)  # token, message

    def __init__(self, token: str, key: str, direction: str, duration: float, parent=None) -> None:
        super().__init__(parent)
        self.token = token
        self.key = key
        self.direction = direction
        self.duration = duration

    def run(self) -> None:  # noqa: D102 - QThread API
        try:
            cache = cache_dir() / "transition-previews"
            cache.mkdir(parents=True, exist_ok=True)
            width, height = 216, 384
            a, b = transitions.sample_clips(cache_dir() / "transition-samples", width, height, 25, 2.4)
            target = cache / f"{self.token}-{int(width)}x{int(height)}.mp4"
            if not target.is_file() or target.stat().st_size < 2000:
                transitions.render_preview(
                    target,
                    a,
                    b,
                    key=self.key,
                    direction=self.direction,
                    duration=self.duration,
                    width=width,
                    height=height,
                    fps=25,
                    lead=0.45,
                    tail=0.45,
                    crf=28,
                )
        except Exception as exc:  # noqa: BLE001 - the dialog shows the reason
            self.failed.emit(self.token, str(exc)[:300])
            return
        self.ready.emit(self.token, str(target))


class TransitionBrowser(QDialog):
    """Pick, preview and apply a transition."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        current: transitions.Boundary | None = None,
        cut_count: int = 0,
        auto_preview: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Transition library")
        self.setObjectName("TransitionBrowser")
        self.resize(1000, 640)
        self.prefs = transitions.load_prefs()
        self.auto_preview = auto_preview
        self._worker: PreviewWorker | None = None
        self._token = ""
        self._chosen: transitions.Boundary | None = None
        self.cut_count = cut_count

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Transitions")
        title.setObjectName("Title")
        header.addWidget(title)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search by name, effect or direction…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._refresh_list)
        header.addWidget(self.search, 1)
        self.favorites_only = QCheckBox("★ Favourites")
        self.favorites_only.toggled.connect(self._refresh_list)
        header.addWidget(self.favorites_only)
        root.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(10)

        self.categories = QListWidget()
        self.categories.setFixedWidth(170)
        self.categories.setFrameShape(QFrame.NoFrame)
        self.categories.setObjectName("CategoryList")
        self.categories.addItem(QListWidgetItem("All transitions"))
        # Only buckets that actually hold a usable effect are offered: an empty category is a
        # dead end, and on a build with fewer xfade effects some of them can be empty.
        for _key, label in transitions.categories():
            self.categories.addItem(QListWidgetItem(label))
        self.categories.setCurrentRow(0)
        self.categories.currentRowChanged.connect(self._refresh_list)
        body.addWidget(self.categories)

        self.grid = QListWidget()
        self.grid.setObjectName("TransitionList")
        self.grid.setViewMode(QListWidget.IconMode)
        self.grid.setResizeMode(QListWidget.Adjust)
        self.grid.setMovement(QListWidget.Static)
        self.grid.setIconSize(QSize(96, 96))
        self.grid.setGridSize(QSize(180, 116))
        self.grid.setSpacing(4)
        self.grid.setSelectionMode(QAbstractItemView.SingleSelection)
        self.grid.currentItemChanged.connect(self._selection_changed)
        self.grid.itemDoubleClicked.connect(lambda _item: self.accept_current())
        body.addWidget(self.grid, 1)

        side = QVBoxLayout()
        side.setSpacing(8)
        self.preview = VideoPlayer()
        self.preview.navigation_enabled = False
        self.preview.setMinimumSize(PREVIEW_SIZE)
        self.preview.setMaximumHeight(430)
        self.preview.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        side.addWidget(self.preview, 1)

        self.caption = QLabel("Pick a transition to preview it.")
        self.caption.setObjectName("Meta")
        self.caption.setWordWrap(True)
        side.addWidget(self.caption)

        side.addWidget(QLabel("Length"))
        self.duration = QDoubleSpinBox()
        self.duration.setRange(transitions.MIN_DURATION, transitions.MAX_DURATION)
        self.duration.setSingleStep(0.05)
        self.duration.setDecimals(2)
        self.duration.setSuffix(" s")
        self.duration.setValue((current.duration if current and current.duration else 0.5))
        self.duration.valueChanged.connect(self._duration_changed)
        side.addWidget(self.duration)

        self.direction_box = QWidget()
        direction_row = QHBoxLayout(self.direction_box)
        direction_row.setContentsMargins(0, 0, 0, 0)
        direction_row.setSpacing(4)
        self.direction_buttons: dict[str, QPushButton] = {}
        for name in transitions.DIRECTIONS:
            button = QPushButton(name.capitalize())
            button.setCheckable(True)
            button.setToolTip(f"Move towards {name}")
            button.clicked.connect(lambda _checked=False, n=name: self._set_direction(n))
            self.direction_buttons[name] = button
            direction_row.addWidget(button)
        side.addWidget(self.direction_box)

        side.addWidget(QLabel("Saved presets"))
        preset_row = QHBoxLayout()
        self.presets = QComboBox()
        self.presets.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.presets.activated.connect(self._preset_chosen)
        preset_row.addWidget(self.presets, 1)
        self.save_preset_button = QPushButton("Save…")
        self.save_preset_button.setToolTip("Store the current transition and length as a preset")
        self.save_preset_button.clicked.connect(self.save_preset)
        preset_row.addWidget(self.save_preset_button)
        self.delete_preset_button = QPushButton("✕")
        self.delete_preset_button.setFixedWidth(30)
        self.delete_preset_button.setToolTip("Delete the selected preset")
        self.delete_preset_button.clicked.connect(self.delete_preset)
        preset_row.addWidget(self.delete_preset_button)
        side.addLayout(preset_row)

        body.addLayout(side)
        root.addLayout(body, 1)

        footer = QHBoxLayout()
        self.favorite_button = QPushButton("☆ Favourite")
        self.favorite_button.setToolTip("Keep this transition at the top of the list")
        self.favorite_button.clicked.connect(self.toggle_favorite)
        footer.addWidget(self.favorite_button)
        footer.addStretch(1)
        self.apply_all_button = QPushButton("Apply to all cuts")
        self.apply_all_button.setToolTip(f"Use this transition on every cut ({self.cut_count})")
        self.apply_all_button.setEnabled(self.cut_count > 0)
        self.apply_all_button.clicked.connect(lambda: self._accept(apply_all=True))
        footer.addWidget(self.apply_all_button)
        self.random_button = QPushButton("Randomize")
        self.random_button.setToolTip("Pick a random transition from the current list")
        self.random_button.clicked.connect(self.randomize)
        footer.addWidget(self.random_button)
        self.remove_button = QPushButton("Remove")
        self.remove_button.setToolTip("Turn the selected cut back into a hard cut")
        self.remove_button.clicked.connect(self.remove_transition)
        footer.addWidget(self.remove_button)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Apply to selected cut")
        buttons.accepted.connect(lambda: self._accept(apply_all=False))
        buttons.rejected.connect(self.reject)
        footer.addWidget(buttons)
        root.addLayout(footer)

        self._refresh_presets()
        self._refresh_list()
        if current is not None:
            self._select_token(transitions.favorite_token(current.key, current.direction))
        self.setMinimumSize(880, 560)

    # ------------------------------------------------------------------ list handling
    def _category(self) -> str | None:
        row = self.categories.currentRow()
        if row <= 0:
            return None
        order = [key for key, _label in transitions.categories()]
        if row - 1 < len(order):
            return order[row - 1]
        return None

    def select_category(self, key: str) -> bool:
        """Select a category by its id (used by tests and by ">Apply to all cuts")."""
        order = [k for k, _label in transitions.categories()]
        if key in order:
            self.categories.setCurrentRow(order.index(key) + 1)
            return True
        if key in ("", "all"):
            self.categories.setCurrentRow(0)
            return True
        return False

    def _entries(self) -> list[transitions.Transition]:
        entries = transitions.search(self.search.text(), self._category())
        if self.favorites_only.isChecked():
            entries = [
                entry for entry in entries if self.prefs.is_favorite(transitions.favorite_token(entry.key))
            ]
        return entries

    def _rows(self) -> list[tuple[str, transitions.Transition, str]]:
        """One row per usable variant: directional transitions list each direction separately.

        The row token is the same ``favorite_token`` the preference file stores, so a favourite or a
        preset always comes back pointing at the direction that was chosen.
        """
        rows: list[tuple[str, transitions.Transition, str]] = []
        for entry in self._entries():
            for direction in entry.directions if entry.directional else ("",):
                rows.append((transitions.favorite_token(entry.key, direction), entry, direction))
        return rows

    def _refresh_list(self, *_args) -> None:
        current = self._token
        self.grid.blockSignals(True)
        self.grid.clear()
        rows = self._rows()
        favorites = [row for row in rows if self.prefs.is_favorite(row[0])]
        others = [row for row in rows if row not in favorites]
        for token, entry, direction in favorites + others:
            item = QListWidgetItem(self._label(entry, direction, token))
            item.setData(TOKEN_ROLE, token)
            item.setToolTip(
                f"{entry.description}\n{transitions.CATEGORIES[entry.category]}"
                + (f" · {direction}" if direction else "")
            )
            item.setSizeHint(QSize(172, 112))
            item.setIcon(self._thumb(entry))
            self.grid.addItem(item)
        self.grid.blockSignals(False)
        if current:
            self._select_token(current)
        elif self.grid.count():
            self.grid.setCurrentRow(0)

    def _label(self, entry: transitions.Transition, direction: str = "", token: str = "") -> str:
        star = "\u2605 " if self.prefs.is_favorite(token or transitions.favorite_token(entry.key, direction)) else ""
        suffix = f" · {direction}" if direction else ""
        return f"{star}{entry.label}{suffix}"

    def _thumb(self, entry: transitions.Transition) -> QIcon:
        """A tiny colour swatch per engine so the list reads at a glance."""
        colour = {
            "cut": "#3a3d4d",
            "xfade": "#2f6f8f",
            "compose": "#6a4bb5",
        }.get(entry.engine, "#3a3d4d")
        if entry.category == "three_d":
            colour = "#8a5a2b"
        pixmap = QPixmap(96, 96)
        pixmap.fill(Qt.transparent)
        from PySide6.QtGui import QColor, QPainter, QPainterPath

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, 96, 96, 12, 12)
        painter.fillPath(path, QColor(colour))
        painter.setPen(QColor("#0e0f14"))
        painter.drawLine(0, 0, 96, 96)
        painter.drawLine(96, 0, 0, 96)
        painter.end()
        return QIcon(pixmap)

    def _select_token(self, token: str) -> None:
        for row in range(self.grid.count()):
            item = self.grid.item(row)
            if item is not None and item.data(TOKEN_ROLE) == token:
                self.grid.setCurrentRow(row)
                return

    # ------------------------------------------------------------------ selection
    def _current_entry(self) -> transitions.Transition | None:
        item = self.grid.currentItem()
        if item is None:
            return None
        token = str(item.data(TOKEN_ROLE) or "")
        key, _, _direction = token.partition(":")
        return transitions.get(key) if key else None

    def _current_direction(self) -> str:
        entry = self._current_entry()
        if entry is None or not entry.directional:
            return ""
        token = str(self.grid.currentItem().data(TOKEN_ROLE) or "") if self.grid.currentItem() else ""
        _key, _, direction = token.partition(":")
        if direction in entry.directions:
            return direction
        for name, button in self.direction_buttons.items():
            if button.isChecked():
                return name
        return entry.default_direction

    def _selection_changed(self, *_args) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        self._token = transitions.favorite_token(entry.key, self._current_direction())
        for name, button in self.direction_buttons.items():
            button.setEnabled(entry.directional and name in entry.directions)
            button.setChecked(entry.directional and name == self._current_direction())
        self.direction_box.setVisible(entry.directional)
        if not self.duration.value() or entry.engine == "cut":
            self.duration.setValue(entry.default_duration)
        self.favorite_button.setText("★ Favourite" if self.prefs.is_favorite(self._token) else "☆ Favourite")
        self.caption.setText(f"{entry.label} · {entry.description}")
        self._start_preview()

    def _set_direction(self, name: str) -> None:
        entry = self._current_entry()
        if entry is None or not entry.directional:
            return
        token = transitions.favorite_token(entry.key, name)
        self._token = token
        # Every direction has its own row, so the list selection follows the buttons.
        self._select_token(token)
        for key, button in self.direction_buttons.items():
            button.setChecked(key == name)
        self.favorite_button.setText("\u2605 Favourite" if self.prefs.is_favorite(token) else "\u2606 Favourite")
        self._start_preview()

    def _duration_changed(self, *_args) -> None:
        if self._token:
            self._start_preview()

    def toggle_favorite(self) -> None:
        if not self._token:
            return
        added = self.prefs.toggle_favorite(self._token)
        transitions.save_prefs(self.prefs)
        self.favorite_button.setText("★ Favourite" if added else "☆ Favourite")
        self._refresh_list()
        self._select_token(self._token)

    # ------------------------------------------------------------------ preview
    def _start_preview(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        if entry.engine == "cut":
            self.caption.setText("Cut (hard) · no preview needed: the next clip simply starts.")
            self.preview.clear()
            return
        if not self.auto_preview:
            return
        token = f"{self._token}-{self.duration.value():.2f}"
        self._token_for_preview = token
        buffered = cache_dir() / "transition-previews" / f"{token}-216x384.mp4"
        if buffered.is_file() and buffered.stat().st_size > 2000:
            self._show_preview(str(buffered))
            return
        if self._worker is not None and self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.wait(200)
        self.preview.show_loading("Rendering preview…")
        worker = PreviewWorker(token, entry.key, self._current_direction(), self.duration.value(), self)
        worker.ready.connect(self._preview_ready)
        worker.failed.connect(self._preview_failed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _preview_ready(self, token: str, path: str) -> None:
        if token != getattr(self, "_token_for_preview", ""):
            return
        self._show_preview(path)

    def _show_preview(self, path: str) -> None:
        self.preview.set_source(path, autoplay=True, loop=True)

    def _preview_failed(self, _token: str, message: str) -> None:
        self.caption.setText(f"Preview unavailable: {message}")

    # ------------------------------------------------------------------ presets
    def _refresh_presets(self) -> None:
        self.presets.blockSignals(True)
        self.presets.clear()
        for preset in self.prefs.presets:
            self.presets.addItem(preset.label())
        self.presets.blockSignals(False)
        self.delete_preset_button.setEnabled(self.presets.count() > 0)

    def save_preset(self) -> None:
        if not self._token:
            return
        name, ok = QInputDialog.getText(self, "Save preset", "Preset name:", text=transitions.get(
            self._token.partition(":")[0]
        ).label)
        if not ok or not name.strip():
            return
        preset = transitions.preset_from_token(self._token, self.duration.value())
        preset.name = name.strip()
        self.prefs.presets = [p for p in self.prefs.presets if p.name != preset.name] + [preset]
        transitions.save_prefs(self.prefs)
        self._refresh_presets()
        self.presets.setCurrentIndex(self.presets.count() - 1)
        self.caption.setText(f"Saved preset {preset.name}")

    def delete_preset(self) -> None:
        row = self.presets.currentIndex()
        if row < 0 or row >= len(self.prefs.presets):
            return
        removed = self.prefs.presets.pop(row)
        transitions.save_prefs(self.prefs)
        self._refresh_presets()
        self.caption.setText(f"Deleted preset {removed.name}")

    def _preset_chosen(self, row: int) -> None:
        if not (0 <= row < len(self.prefs.presets)):
            return
        preset = self.prefs.presets[row]
        entry = transitions.get(preset.key)
        token = transitions.favorite_token(preset.key, preset.direction)
        self._token = token
        self._select_token(token)
        if entry.directional:
            for name, button in self.direction_buttons.items():
                button.setChecked(name == entry.direction_for(preset.direction))
        self.duration.setValue(preset.duration)

    # ------------------------------------------------------------------ actions
    def randomize(self) -> None:
        entries = [entry for entry in self._entries() if entry.engine != "cut"]
        if not entries:
            return
        chosen = transitions.random_choice(entries)
        self._select_token(transitions.favorite_token(chosen.key))
        if chosen.directional:
            self._set_direction(chosen.default_direction)
        self.caption.setText(f"Randomized: {chosen.label}")

    def remove_transition(self) -> None:
        self._chosen = transitions.Boundary("none", 0.0, "")
        self.accept()

    def boundary(self) -> transitions.Boundary | None:
        return self._chosen

    def apply_to_all(self) -> bool:
        return bool(self._chosen and getattr(self, "_apply_all", False))

    def _accept(self, apply_all: bool) -> None:
        entry = self._current_entry()
        if entry is None:
            self.reject()
            return
        if entry.engine == "cut":
            self._chosen = transitions.Boundary("none", 0.0, "")
        else:
            self._chosen = transitions.boundary_for(
                entry.key, self.duration.value(), self._current_direction()
            )
        self._apply_all = apply_all
        self.accept()

    def accept_current(self) -> None:
        self._accept(apply_all=False)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._worker is not None and self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.wait(200)
        super().closeEvent(event)


__all__ = ["PreviewWorker", "TransitionBrowser"]
