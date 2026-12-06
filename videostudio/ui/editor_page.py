"""Assembly editor: a non-destructive EDL timeline with FFmpeg rendering.

The editor never writes to source media. It keeps an :class:`edl.EditPlan` (paths, in/out points,
transitions, brand assets) that serialises to JSON, so saving a project stores a recipe, not a copy.

The page is split into three working areas so a 1366px-wide window still fits everything:

* **Preview** — a real video player for the selected clip, the assembled preview, or the outro.
* **Timeline** — rows with poster thumbnails, drag-to-reorder, in/out and transitions.
* **Output** — preset, fit, fps, brand ending, fades and plan actions, in its own scroll area.

Every mutation goes through :meth:`EditorPage._snapshot`, which makes Ctrl+Z / Ctrl+Shift+Z work and
keeps the plan idempotent: undo restores a previous plan, it never touches a file on disk.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

from PySide6.QtCore import QRect, QSize, QThread, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from .. import db, edl, media, outro_library, render, transitions
from ..paths import cache_dir, default_render_dir, require_toolchain, toolchain
from .model import ThumbnailLoader
from .outro_compare import OutroCompareDialog
from .outro_library import OutroLibraryDialog
from .player import VideoPlayer
from .scrolling import PageScroll
from .layout import SplitterWorkspace
from .state import AppState
from .transition_browser import TransitionBrowser

THUMB_ICON = QSize(64, 64)
ROW_HEIGHT = 78
PREVIEW_PRESET = "vertical_720"
#: Marks the branded-ending row in the timeline. It is a real segment of the finished video
#: but not a source clip, so every row-based edit guards against it.
OUTRO_ROLE = Qt.UserRole + 2


class TransitionBandDelegate(QStyledItemDelegate):
    """Draw the transition that runs into each clip as a band under the row.

    The timeline stays a plain list of clips; the band is the visual cue that two rows overlap in
    the render, and it carries the transition's name and length.
    """

    def __init__(self, lookup, parent=None) -> None:
        super().__init__(parent)
        self.lookup = lookup
        self._font = QFont()
        self._font.setPointSize(8)
        self._font.setBold(True)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: D102 - Qt API
        super().paint(painter, option, index)
        boundary = self.lookup(index.row())
        if boundary is None or boundary.is_cut:
            return
        rect = option.rect.adjusted(6, 0, -6, -4)
        band = QRect(rect.left(), rect.bottom() - 16, rect.width(), 14)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#2c6f8f" if boundary.entry.category != "three_d" else "#7a5324"))
        painter.drawRoundedRect(band, 4, 4)
        painter.setPen(QColor("#dff0ff"))
        painter.setFont(self._font)
        text = (
            f"⇢ {transitions.short_label(boundary.key, boundary.direction)}"
            f" · {boundary.duration:.2f}s"
        )
        painter.drawText(band.adjusted(8, 0, -8, 0), Qt.AlignRight | Qt.AlignVCenter, text)
        painter.restore()


class RenderWorker(QThread):
    progress = Signal(float, str)
    finished_with = Signal(dict)

    def __init__(
        self,
        plan: edl.EditPlan,
        db_path: Path,
        project_id: str | None,
        plan_id: str | None,
        out_dir: Path,
        *,
        preview: bool = False,
    ) -> None:
        super().__init__()
        self.plan = plan
        self.db_path = db_path
        self.project_id = project_id
        self.plan_id = plan_id
        self.out_dir = out_dir
        self.preview = preview
        self._cancel = False

    def cancel(self) -> None:
        """Ask the running ffmpeg process to stop; the worker then reports 'canceled'."""
        self._cancel = True

    def run(self) -> None:  # noqa: D102
        result: dict[str, object]
        conn = None
        try:
            if self.preview:
                renderer = render.Renderer(
                    conn=None,
                    tools=require_toolchain(),
                    options=render.RenderOptions(
                        output_dir=self.out_dir,
                        validate=False,
                        keep_log=False,
                        extra_ffmpeg_args=["-preset", "veryfast"],
                    ),
                )
            else:
                conn = db.open_database(self.db_path)
                renderer = render.Renderer(conn=conn, tools=require_toolchain(), options=render.RenderOptions())
            outcome = renderer.render(
                self.plan,
                output_dir=self.out_dir,
                progress=lambda fraction, message: self.progress.emit(fraction, message),
                plan_id=None if self.preview else self.plan_id,
                project_id=None if self.preview else self.project_id,
                cancel=lambda: self._cancel,
            )
            result = {
                "status": outcome.status,
                "path": str(outcome.path or ""),
                "render_id": outcome.render_id,
                "error": outcome.error,
                "duration": outcome.duration_s,
                "expected": outcome.expected_duration_s,
                "validation": outcome.validation,
                "log": str(outcome.log_path or ""),
            }
        except Exception as exc:  # pragma: no cover - defensive
            result = {"status": "failed", "error": str(exc)}
        finally:
            if conn is not None:
                conn.close()
        result["preview"] = self.preview
        self.finished_with.emit(result)


class PlanDialog(QDialog):
    """Pick a saved editing project for this catalogue."""

    def __init__(self, plans: list, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open editing project")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Saved plans are recipes: clips, trim points and brand settings."))
        self.list = QListWidget()
        for row in plans:
            count = len(edl.EditPlan.from_json(row["edl"]).segments) if row["edl"] else 0
            item = QListWidgetItem(f"{row['name']}  ·  {count} clip(s)  ·  {row['updated_at'][:16]}")
            item.setData(Qt.UserRole, row["id"])
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)
        self.list.itemDoubleClicked.connect(lambda _item: self.accept())
        layout.addWidget(self.list, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Open | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected_id(self) -> str:
        item = self.list.currentItem()
        return str(item.data(Qt.UserRole)) if item is not None else ""


class EditorPage(QWidget):
    open_library_requested = Signal()
    #: Carries the rendered MP4's render id so Publishing can select exactly that file.
    publish_requested = Signal(str)

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.plan = edl.EditPlan(name="Assembly")
        self.plan_id: str | None = None
        self.worker: RenderWorker | None = None
        self.preview_worker: RenderWorker | None = None
        self._durations: dict[str, float | None] = {}
        self._undo: list[str] = []
        self._redo: list[str] = []
        self._last_snapshot = ("", 0.0)
        self._preview_path = ""
        self._rendered_path = ""
        self._rendered_id = ""
        self._thumbs = ThumbnailLoader(self)
        self._thumbs.ready.connect(self._thumb_ready)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Editor")
        title.setObjectName("Title")
        header.addWidget(title)
        self.name_edit = QLineEdit("Assembly")
        self.name_edit.setFixedWidth(240)
        self.name_edit.setToolTip("Project name, used for the saved plan and the rendered file")
        self.name_edit.editingFinished.connect(self._name_changed)
        header.addWidget(self.name_edit)

        self.undo_button = QPushButton("↶ Undo")
        self.undo_button.setToolTip("Undo the last timeline change (Ctrl+Z)")
        self.undo_button.setEnabled(False)
        self.undo_button.clicked.connect(self.undo)
        header.addWidget(self.undo_button)
        self.redo_button = QPushButton("↷ Redo")
        self.redo_button.setToolTip("Redo the last undone change (Ctrl+Shift+Z)")
        self.redo_button.setEnabled(False)
        self.redo_button.clicked.connect(self.redo)
        header.addWidget(self.redo_button)
        header.addStretch(1)
        self.duration_label = QLabel("0.0s")
        self.duration_label.setObjectName("Badge")
        header.addWidget(self.duration_label)
        root.addLayout(header)

        body = QSplitter(Qt.Horizontal)
        body.setObjectName("EditorSplitter")
        body.setChildrenCollapsible(False)
        left = QSplitter(Qt.Vertical)
        left.setObjectName("EditorPreviewSplitter")
        left.setChildrenCollapsible(False)
        left.addWidget(self._build_preview())
        left.addWidget(self._build_timeline())
        left.widget(0).setMinimumHeight(190)
        left.widget(1).setMinimumHeight(150)
        left.setStretchFactor(0, 3)
        left.setStretchFactor(1, 2)
        body.addWidget(left)

        settings_scroll = QScrollArea()
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setFrameShape(QFrame.NoFrame)
        settings_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        settings = self._build_settings()
        settings.setMinimumWidth(300)
        settings_scroll.setWidget(settings)
        body.addWidget(settings_scroll)
        body.setStretchFactor(0, 3)
        body.setStretchFactor(1, 2)
        body.setSizes([760, 380])
        self.body = body
        self.preview_splitter = left
        self.layout_group = SplitterWorkspace(
            self,
            state,
            "editor",
            {"body": body, "preview": left},
            defaults={"body": [760, 380], "preview": [420, 260]},
        )
        # The timeline and preview panel need a lot of room; scroll them inside the page while the
        # render footer stays pinned to the bottom, so Render MP4 is visible even at 1366x768.
        self.body_scroll = PageScroll(body)
        self.body_scroll.setObjectName("EditorBodyScroll")
        root.addWidget(self.body_scroll, 1)

        footer = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        footer.addWidget(self.progress, 1)
        self.preview_button = QPushButton("Preview assembly")
        self.preview_button.setToolTip("Render a fast, low-resolution preview of the whole timeline and play it")
        self.preview_button.clicked.connect(self.start_preview)
        footer.addWidget(self.preview_button)
        self.render_button = QPushButton("Render MP4")
        self.render_button.setObjectName("Primary")
        self.render_button.setToolTip("Render the timeline to a new MP4. Sources are never modified.")
        self.render_button.clicked.connect(self.start_render)
        footer.addWidget(self.render_button)
        self.cancel_button = QPushButton("Cancel render")
        self.cancel_button.setToolTip("Stop the running render; the partial file is deleted")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_render)
        footer.addWidget(self.cancel_button)
        self.open_button = QPushButton("Open renders folder")
        self.open_button.clicked.connect(self._open_renders)
        footer.addWidget(self.open_button)
        root.addLayout(footer)

        # ---------------------------------------------------------------- render result
        # Shown only once a render succeeds: what was produced, and what to do with it next.
        self.result_box = QFrame()
        self.result_box.setObjectName("RenderResult")
        self.result_box.setVisible(False)
        result_layout = QHBoxLayout(self.result_box)
        result_layout.setContentsMargins(10, 6, 10, 6)
        result_layout.setSpacing(8)
        self.result_status = QLabel("")
        self.result_status.setObjectName("RenderResultStatus")
        self.result_status.setWordWrap(True)
        result_layout.addWidget(self.result_status, 1)
        self.play_result_button = QPushButton("▶ Play rendered video")
        self.play_result_button.setToolTip("Play the finished MP4 in the preview player")
        self.play_result_button.clicked.connect(self.play_rendered)
        result_layout.addWidget(self.play_result_button)
        self.reveal_result_button = QPushButton("Reveal file")
        self.reveal_result_button.setToolTip("Show the finished MP4 in the file manager")
        self.reveal_result_button.clicked.connect(self.reveal_rendered)
        result_layout.addWidget(self.reveal_result_button)
        self.publish_result_button = QPushButton("Publish…")
        self.publish_result_button.setToolTip("Open Publishing with this rendered MP4 selected")
        self.publish_result_button.clicked.connect(self.publish_rendered)
        result_layout.addWidget(self.publish_result_button)
        root.addWidget(self.result_box)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFixedHeight(96)
        self.log.setPlaceholderText("Render log")
        root.addWidget(self.log)

        self.state.hub.add_to_assembly.connect(self.add_asset)
        self.state.hub.project_changed.connect(lambda _pid: self.reset())
        self.state.hub.project_changed.connect(lambda _pid: self.reload_outro_presets())
        for keys, slot in (
            ("Ctrl+Z", self.undo),
            ("Ctrl+Shift+Z", self.redo),
            ("Ctrl+Y", self.redo),
        ):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)
        self._refresh_summary()
        self.reload_outro_presets()

    # ------------------------------------------------------------------ widgets
    def _build_preview(self) -> QWidget:
        box = QGroupBox("Preview")
        layout = QVBoxLayout(box)
        layout.setSpacing(6)
        self.preview = VideoPlayer()
        self.preview.navigation_enabled = False
        self.preview.setMinimumHeight(250)
        self.preview.setToolTip(
            "Space plays and pauses, J/L skip, M mutes. Click the picture to pause; the slider scrubs."
        )
        layout.addWidget(self.preview, 1)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.play_clip_button = QPushButton("▶ Play selected clip")
        self.play_clip_button.setToolTip("Play the selected timeline clip from its in point")
        self.play_clip_button.clicked.connect(self.play_selected)
        row.addWidget(self.play_clip_button)
        self.play_outro_button = QPushButton("Play outro")
        self.play_outro_button.setToolTip("Preview the outro file configured below")
        self.play_outro_button.clicked.connect(self.play_outro)
        row.addWidget(self.play_outro_button)
        self.preview_ending_button = QPushButton("Preview ending")
        self.preview_ending_button.setToolTip(
            "Render just the last clip → transition → outro, so the join can be judged quickly"
        )
        self.preview_ending_button.clicked.connect(self.preview_ending)
        row.addWidget(self.preview_ending_button)
        row.addStretch(1)
        self.preview_status = QLabel("Select a clip to preview it.")
        self.preview_status.setObjectName("Meta")
        self.preview_status.setWordWrap(True)
        row.addWidget(self.preview_status, 2)
        layout.addLayout(row)
        return box

    def _build_timeline(self) -> QWidget:
        box = QGroupBox("Timeline")
        layout = QVBoxLayout(box)
        layout.setSpacing(6)
        # Trim, transition and order controls sit under the list; without a floor the splitter
        # squeezes them out of sight on a 768px-tall screen instead of letting the page scroll.
        box.setMinimumHeight(430)

        tools = QHBoxLayout()
        add_library = QPushButton("Add from Library…")
        add_library.setToolTip("Switch to the Library and add clips to this timeline (Ctrl+E there)")
        add_library.clicked.connect(self.open_library_requested.emit)
        tools.addWidget(add_library)
        split = QPushButton("Split at playhead")
        split.setToolTip("Split the selected clip where the preview is paused")
        split.clicked.connect(self.split_selected)
        tools.addWidget(split)
        tools.addStretch(1)
        layout.addLayout(tools)

        self.timeline = QListWidget()
        self.timeline.setDragDropMode(QListWidget.InternalMove)
        self.timeline.setDefaultDropAction(Qt.MoveAction)
        self.timeline.setIconSize(THUMB_ICON)
        self.timeline.setUniformItemSizes(True)
        self.timeline.setToolTip(
            "Drag rows to reorder. A band under a row is the transition into it; "
            "right-click for transition actions."
        )
        self.timeline.setItemDelegate(TransitionBandDelegate(self._boundary_for_row, self.timeline))
        self.timeline.setContextMenuPolicy(Qt.CustomContextMenu)
        self.timeline.customContextMenuRequested.connect(self._timeline_menu)
        self.timeline.model().rowsMoved.connect(self._timeline_reordered)
        self.timeline.currentRowChanged.connect(self._load_segment_controls)
        self.timeline.setMinimumHeight(150)
        layout.addWidget(self.timeline, 1)

        trim = QGridLayout()
        trim.addWidget(QLabel("In point"), 0, 0)
        self.in_spin = QDoubleSpinBox()
        self.in_spin.setDecimals(2)
        self.in_spin.setSingleStep(0.1)
        self.in_spin.setSuffix(" s")
        self.in_spin.setToolTip("Where this clip starts inside its source file")
        self.in_spin.valueChanged.connect(self._trim_changed)
        trim.addWidget(self.in_spin, 0, 1)
        trim.addWidget(QLabel("Out point"), 0, 2)
        self.out_spin = QDoubleSpinBox()
        self.out_spin.setDecimals(2)
        self.out_spin.setSingleStep(0.1)
        self.out_spin.setSuffix(" s")
        self.out_spin.setSpecialValueText("end")
        self.out_spin.setToolTip("Where this clip stops; the maximum means “play to the end”")
        self.out_spin.valueChanged.connect(self._trim_changed)
        trim.addWidget(self.out_spin, 0, 3)
        trim.addWidget(QLabel("Transition"), 1, 0)
        self.transition_combo = QComboBox()
        for entry in transitions.items():
            self.transition_combo.addItem(entry.label, entry.key)
        self.transition_combo.setToolTip(
            "Transition from the previous clip into this one. The library button previews every "
            "effect with the exact filter graph the renderer uses."
        )
        # The list is alphabetical, so index 0 is not automatically the hard cut.
        self.transition_combo.setCurrentIndex(max(0, self.transition_combo.findData("none")))
        self.transition_combo.currentIndexChanged.connect(self._transition_changed)
        trim.addWidget(self.transition_combo, 1, 1)
        trim.addWidget(QLabel("Length"), 1, 2)
        self.transition_spin = QDoubleSpinBox()
        self.transition_spin.setRange(transitions.MIN_DURATION, transitions.MAX_DURATION)
        self.transition_spin.setSingleStep(0.05)
        self.transition_spin.setDecimals(2)
        self.transition_spin.setValue(0.5)
        self.transition_spin.setSuffix(" s")
        self.transition_spin.setToolTip("Transition length; it overlaps both clips and shortens the cut by this much")
        self.transition_spin.valueChanged.connect(self._transition_changed)
        trim.addWidget(self.transition_spin, 1, 3)
        transition_row = QHBoxLayout()
        self.browser_button = QPushButton("Transition library…")
        self.browser_button.setToolTip("Browse every transition with an animated preview, favourites and presets")
        self.browser_button.clicked.connect(lambda: self.open_transition_browser(False))
        transition_row.addWidget(self.browser_button)
        self.apply_all_button = QPushButton("Apply to all cuts")
        self.apply_all_button.setToolTip("Open the library and use the chosen transition on every cut")
        self.apply_all_button.clicked.connect(lambda: self.open_transition_browser(True))
        transition_row.addWidget(self.apply_all_button)
        transition_row.addStretch(1)
        trim.addLayout(transition_row, 2, 0, 1, 4)
        layout.addLayout(trim)

        row = QHBoxLayout()
        for label, slot in (
            ("Remove", self._remove_selected),
            ("Move up", lambda: self._move(-1)),
            ("Move down", lambda: self._move(1)),
            ("Clear", self.reset),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            row.addWidget(button)
        row.addStretch(1)
        layout.addLayout(row)
        self.timeline_hint = QLabel("Add clips from the Library with “→ Assembly” (Ctrl+E).")
        self.timeline_hint.setObjectName("Meta")
        self.timeline_hint.setWordWrap(True)
        layout.addWidget(self.timeline_hint)
        return box

    def _build_settings(self) -> QWidget:
        box = QGroupBox("Output")
        layout = QVBoxLayout(box)

        grid = QGridLayout()
        grid.addWidget(QLabel("Preset"), 0, 0)
        self.preset_combo = QComboBox()
        for key, preset in edl.PRESETS.items():
            self.preset_combo.addItem(preset.label, key)
        self.preset_combo.setToolTip("Output size for the render; sources are letterboxed, never squashed")
        self.preset_combo.currentIndexChanged.connect(self._settings_changed)
        grid.addWidget(self.preset_combo, 0, 1)
        grid.addWidget(QLabel("Fit"), 1, 0)
        self.fit_combo = QComboBox()
        self.fit_combo.addItem("Letterbox (no cropping)", "letterbox")
        self.fit_combo.addItem("Crop to fill", "crop")
        self.fit_combo.currentIndexChanged.connect(self._settings_changed)
        grid.addWidget(self.fit_combo, 1, 1)
        grid.addWidget(QLabel("FPS"), 2, 0)
        self.fps_spin = QSpinBox()
        self.fps_spin.setRange(12, 60)
        self.fps_spin.setValue(30)
        self.fps_spin.valueChanged.connect(self._settings_changed)
        grid.addWidget(self.fps_spin, 2, 1)
        layout.addLayout(grid)

        outro_box = QGroupBox("Branded ending")
        outro_layout = QGridLayout(outro_box)
        outro_layout.addWidget(QLabel("Mode"), 0, 0)
        self.outro_mode = QComboBox()
        for label, value in (
            ("None", "none"),
            ("Append outro video exactly", "append"),
            ("Logo card", "logo_card"),
            ("Overlay logo in last seconds", "overlay"),
        ):
            self.outro_mode.addItem(label, value)
        self.outro_mode.currentIndexChanged.connect(self._outro_mode_changed)
        outro_layout.addWidget(self.outro_mode, 0, 1)
        self.outro_path = QLineEdit()
        self.outro_path.setPlaceholderText("outro.mp4 or logo.png")
        outro_layout.addWidget(self.outro_path, 1, 0, 1, 2)
        browse = QPushButton("Choose file…")
        browse.clicked.connect(lambda: self._browse_into(self.outro_path))
        outro_layout.addWidget(browse, 2, 0)
        outro_layout.addWidget(QLabel("Seconds"), 2, 1)
        self.outro_duration = QDoubleSpinBox()
        self.outro_duration.setRange(0.5, 30.0)
        self.outro_duration.setValue(4.0)
        self.outro_duration.setSingleStep(0.5)
        self.outro_duration.setToolTip("How long the logo card or overlay stays on screen")
        self.outro_duration.valueChanged.connect(self._settings_changed)
        outro_layout.addWidget(self.outro_duration, 2, 2)
        # Text that renders on a logo card even when no image is chosen: the card is never blank.
        self.brand_name = QLineEdit()
        self.brand_name.setPlaceholderText("Brand name shown on the card")
        self.brand_name.setToolTip("Headline on the end card. Without a logo this is what renders.")
        self.brand_name.textChanged.connect(self._settings_changed)
        outro_layout.addWidget(self.brand_name, 3, 0, 1, 3)
        self.brand_cta = QLineEdit()
        self.brand_cta.setPlaceholderText("Call to action (optional)")
        self.brand_cta.textChanged.connect(self._settings_changed)
        outro_layout.addWidget(self.brand_cta, 4, 0, 1, 3)
        self.brand_disclosure = QLineEdit()
        self.brand_disclosure.setPlaceholderText("Small print, e.g. fictional scenes (optional)")
        self.brand_disclosure.textChanged.connect(self._settings_changed)
        outro_layout.addWidget(self.brand_disclosure, 5, 0, 1, 3)
        self.card_hint = QLabel(
            "A logo card renders: background colour, accent rule, optional logo image, then the "
            "brand name, call to action and small print."
        )
        self.card_hint.setObjectName("Meta")
        self.card_hint.setWordWrap(True)
        outro_layout.addWidget(self.card_hint, 6, 0, 1, 3)
        # The cut into the branded ending is its own edit point and gets its own control.
        outro_layout.addWidget(QLabel("Transition"), 7, 0)
        self.outro_transition = QComboBox()
        self.outro_transition.setToolTip(
            "How the last clip becomes the branded ending. Shown on the timeline's outro row."
        )
        self.outro_transition.addItem("Cut (hard)", "none")
        for entry in transitions.items():
            if entry.engine == "cut":
                continue
            self.outro_transition.addItem(entry.label, entry.key)
        self.outro_transition.currentIndexChanged.connect(self._outro_transition_changed)
        outro_layout.addWidget(self.outro_transition, 7, 1)
        self.outro_transition_spin = QDoubleSpinBox()
        self.outro_transition_spin.setRange(transitions.MIN_DURATION, transitions.MAX_DURATION)
        self.outro_transition_spin.setSingleStep(0.05)
        self.outro_transition_spin.setDecimals(2)
        self.outro_transition_spin.setValue(0.6)
        self.outro_transition_spin.setSuffix(" s")
        self.outro_transition_spin.setToolTip(
            "Overlap between the last clip and the outro; it shortens the total by this much"
        )
        self.outro_transition_spin.valueChanged.connect(self._settings_changed)
        outro_layout.addWidget(self.outro_transition_spin, 7, 2)
        # Named endings are shared by every project, so the same outro (and its transition) can
        # be reused instead of re-entered per project.
        outro_layout.addWidget(QLabel("Preset"), 8, 0)
        self.outro_preset = QComboBox()
        self.outro_preset.setToolTip(
            "Saved endings, shared across projects. Pick one to load it into this assembly."
        )
        self.outro_preset.currentIndexChanged.connect(self._outro_preset_chosen)
        outro_layout.addWidget(self.outro_preset, 8, 1)
        preset_row = QHBoxLayout()
        save_preset = QPushButton("Save preset…")
        save_preset.setToolTip("Store this ending (file, transition and text) for every project")
        save_preset.clicked.connect(self.save_outro_preset)
        preset_row.addWidget(save_preset)
        batch = QPushButton("Apply to all assemblies…")
        batch.setToolTip(
            "Use this ending, transition included, in every saved assembly of this project"
        )
        batch.clicked.connect(self.apply_outro_to_all_plans)
        preset_row.addWidget(batch)
        outro_layout.addLayout(preset_row, 9, 0, 1, 3)

        # The library is the project's own shelf of outro videos; a plan only references one of
        # them, so the same ending can be compared and swapped without duplicating files.
        outro_layout.addWidget(QLabel("Library"), 10, 0)
        library_row = QHBoxLayout()
        self.outro_library_label = QLabel("No library ending selected")
        self.outro_library_label.setObjectName("Meta")
        self.outro_library_label.setWordWrap(True)
        library_row.addWidget(self.outro_library_label, 1)
        browse_library = QPushButton("Browse library…")
        browse_library.setToolTip("Pick, preview and manage the project's outro videos")
        browse_library.clicked.connect(self.open_outro_library)
        library_row.addWidget(browse_library)
        compare = QPushButton("Compare A/B…")
        compare.setToolTip("Render short previews of several outros and cuts, then keep the winner")
        compare.clicked.connect(self.open_outro_compare)
        library_row.addWidget(compare)
        outro_layout.addLayout(library_row, 10, 1, 1, 2)

        outro_layout.addWidget(QLabel("Platform"), 11, 0)
        platform_row = QHBoxLayout()
        self.platform_combo = QComboBox()
        for slug, label in outro_library.PLATFORMS:
            self.platform_combo.addItem(label, slug)
        self.platform_combo.setToolTip(
            "Which project default ending this assembly is cut for; saved with the plan"
        )
        self.platform_combo.currentIndexChanged.connect(self._platform_changed)
        platform_row.addWidget(self.platform_combo, 1)
        platform_default = QPushButton("Use platform default")
        platform_default.setToolTip("Load this project's default ending for the chosen platform")
        platform_default.clicked.connect(self.apply_platform_default)
        platform_row.addWidget(platform_default)
        no_outro = QPushButton("No Outro")
        no_outro.setToolTip("End after the final clip, explicitly without an outro")
        no_outro.clicked.connect(self.choose_no_outro)
        platform_row.addWidget(no_outro)
        outro_layout.addLayout(platform_row, 11, 1, 1, 2)
        layout.addWidget(outro_box)

        logo_row = QHBoxLayout()
        logo_row.addWidget(QLabel("Logo overlay"))
        self.logo_path = QLineEdit()
        self.logo_path.setPlaceholderText("optional logo.png")
        logo_row.addWidget(self.logo_path, 1)
        logo_browse = QPushButton("…")
        logo_browse.setFixedWidth(32)
        logo_browse.setToolTip("Choose a logo image to burn into the video")
        logo_browse.clicked.connect(lambda: self._browse_into(self.logo_path))
        logo_row.addWidget(logo_browse)
        layout.addLayout(logo_row)

        self.normalize_box = QPushButton("Loudness normalisation: on")
        self.normalize_box.setCheckable(True)
        self.normalize_box.setChecked(True)
        self.normalize_box.setToolTip("Even out volume to −16 LUFS across the whole timeline")
        self.normalize_box.toggled.connect(self._toggle_normalize)
        layout.addWidget(self.normalize_box)

        fades = QGridLayout()
        fades.addWidget(QLabel("Fade in"), 0, 0)
        self.fade_in_spin = QDoubleSpinBox()
        self.fade_in_spin.setRange(0.0, 30.0)
        self.fade_in_spin.setSingleStep(0.25)
        self.fade_in_spin.setDecimals(2)
        self.fade_in_spin.setSuffix(" s")
        self.fade_in_spin.setToolTip("Fade the picture and sound up from black at the start")
        self.fade_in_spin.valueChanged.connect(self._settings_changed)
        fades.addWidget(self.fade_in_spin, 0, 1)
        fades.addWidget(QLabel("Fade out"), 0, 2)
        self.fade_out_spin = QDoubleSpinBox()
        self.fade_out_spin.setRange(0.0, 30.0)
        self.fade_out_spin.setSingleStep(0.25)
        self.fade_out_spin.setDecimals(2)
        self.fade_out_spin.setSuffix(" s")
        self.fade_out_spin.setToolTip("Fade the picture and sound down to black at the end")
        self.fade_out_spin.valueChanged.connect(self._settings_changed)
        fades.addWidget(self.fade_out_spin, 0, 3)
        layout.addLayout(fades)

        row = QHBoxLayout()
        save = QPushButton("Save plan")
        save.setToolTip("Store this recipe in the catalogue (Ctrl+S in the window)")
        save.clicked.connect(self.save_plan)
        row.addWidget(save)
        open_plan = QPushButton("Open plan…")
        open_plan.setToolTip("Load a saved editing project")
        open_plan.clicked.connect(self.open_plan)
        row.addWidget(open_plan)
        layout.addLayout(row)

        row2 = QHBoxLayout()
        validate = QPushButton("Check plan")
        validate.clicked.connect(self._validate_plan)
        row2.addWidget(validate)
        export = QPushButton("Export JSON…")
        export.clicked.connect(self._export_plan)
        row2.addWidget(export)
        layout.addLayout(row2)
        layout.addStretch(1)

        self.settings_hint = QLabel("")
        self.settings_hint.setObjectName("Meta")
        self.settings_hint.setWordWrap(True)
        layout.addWidget(self.settings_hint)
        return box

    # ------------------------------------------------------------------ undo / redo
    def _snapshot(self, key: str = "") -> None:
        now = time.monotonic()
        if key and key == self._last_snapshot[0] and now - self._last_snapshot[1] < 1.0:
            return
        self._undo.append(self.plan.to_json())
        del self._undo[:-60]
        self._redo.clear()
        self._last_snapshot = (key, now)
        self._update_history_buttons()

    def _update_history_buttons(self) -> None:
        self.undo_button.setEnabled(bool(self._undo))
        self.redo_button.setEnabled(bool(self._redo))

    def undo(self) -> None:
        if not self._undo:
            return
        self._redo.append(self.plan.to_json())
        self._restore(self._undo.pop())
        self._last_snapshot = ("", 0.0)
        self.state.message("Undid the last timeline change")

    def redo(self) -> None:
        if not self._redo:
            return
        self._undo.append(self.plan.to_json())
        self._restore(self._redo.pop())
        self._last_snapshot = ("", 0.0)
        self.state.message("Redid the timeline change")

    def _restore(self, payload: str) -> None:
        self.plan = edl.EditPlan.from_json(payload)
        self.name_edit.setText(self.plan.name)
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()
        self._update_history_buttons()

    def _sync_controls(self) -> None:
        widgets = (
            self.preset_combo,
            self.fit_combo,
            self.fps_spin,
            self.outro_mode,
            self.outro_duration,
            self.outro_transition,
            self.outro_transition_spin,
            self.fade_in_spin,
            self.fade_out_spin,
            self.normalize_box,
            self.brand_name,
            self.brand_cta,
            self.brand_disclosure,
            self.platform_combo,
            self.outro_library_label,
        )
        for widget in widgets:
            widget.blockSignals(True)
        try:
            index = self.preset_combo.findData(self.plan.preset)
            if index >= 0:
                self.preset_combo.setCurrentIndex(index)
            index = self.fit_combo.findData(self.plan.fit)
            if index >= 0:
                self.fit_combo.setCurrentIndex(index)
            self.fps_spin.setValue(int(self.plan.fps))
            index = self.outro_mode.findData(self.plan.outro.mode)
            if index >= 0:
                self.outro_mode.setCurrentIndex(index)
            self.outro_duration.setValue(float(self.plan.outro.duration_s))
            index = self.outro_transition.findData(self.plan.outro.transition)
            if index < 0:
                index = self.outro_transition.findData("none")
            self.outro_transition.setCurrentIndex(max(0, index))
            self.outro_transition_spin.setValue(float(self.plan.outro.transition_duration_s or 0.6))
            self.outro_transition_spin.setEnabled(
                transitions.get(self.plan.outro.transition).engine != "cut"
            )
            self.outro_path.setText(self.plan.outro.path)
            platform_index = self.platform_combo.findData(
                outro_library.platform_key(self.plan.platform or "youtube")
            )
            self.platform_combo.setCurrentIndex(max(0, platform_index))
            self._refresh_outro_library_label()
            self.brand_name.setText(self.plan.outro.brand_name)
            self.brand_cta.setText(self.plan.outro.cta_text)
            self.brand_disclosure.setText(self.plan.outro.disclosure_text)
            self.logo_path.setText(self.plan.logo.path)
            self.normalize_box.setChecked(bool(self.plan.normalize_audio))
            self.normalize_box.setText(
                f"Loudness normalisation: {'on' if self.plan.normalize_audio else 'off'}"
            )
            self.fade_in_spin.setValue(float(self.plan.fade_in_s))
            self.fade_out_spin.setValue(float(self.plan.fade_out_s))
        finally:
            for widget in widgets:
                widget.blockSignals(False)

    # ------------------------------------------------------------------ plan edits
    def load_brand_defaults(self) -> None:
        """Prefill an empty assembly from the brand kit, then the platform's default ending."""
        if not self.state.project_id or self.plan.segments:
            return
        row = self.state.conn.execute(
            "SELECT * FROM brand_kit WHERE project_id = ? ORDER BY updated_at DESC LIMIT 1", (self.state.project_id,)
        ).fetchone()
        platform = outro_library.platform_key(self.plan.platform or "youtube")
        index = self.platform_combo.findData(platform)
        if index >= 0 and index != self.platform_combo.currentIndex():
            self.platform_combo.setCurrentIndex(index)
        if row is not None:
            self._apply_brand_kit_row(row)
        # A project can define a different default ending per platform. An explicitly saved
        # platform default wins over the brand kit's generic outro; an empty assembly is the
        # only thing prefilled, so opening a saved plan never replaces its ending.
        self._load_platform_default_end()

    def _apply_brand_kit_row(self, row) -> None:
        """Copy a brand-kit row into the ending controls of an empty plan."""
        self.outro_path.setText(row["outro_path"])
        self.logo_path.setText(row["logo_path"])
        index = self.outro_mode.findData(row["outro_mode"])
        if index >= 0:
            self.outro_mode.setCurrentIndex(index)
        self.outro_duration.setValue(float(row["outro_duration_s"]))
        keys = set(row.keys())
        # The project's preferred cut into its branded ending travels with the brand kit.
        if "outro_transition" in keys:
            picked = self.outro_transition.findData(row["outro_transition"])
            self.outro_transition.setCurrentIndex(max(0, picked))
            self.outro_transition_spin.setValue(
                float(row["outro_transition_duration_s"] or 0.6)
            )
            self.plan.outro.transition = self.outro_transition.currentData() or "none"
            self.plan.outro.transition_duration_s = float(
                row["outro_transition_duration_s"] or 0.0
            )
            self.plan.outro.transition_direction = str(row["outro_transition_direction"] or "")
        self.brand_name.setText(str(row["name"] if "name" in keys else ""))
        self.brand_cta.setText(str(row["cta_text"] if "cta_text" in keys else ""))
        self.brand_disclosure.setText(str(row["disclosure_text"] if "disclosure_text" in keys else ""))
        self._settings_changed()

    def _load_platform_default_end(self) -> None:
        """Apply the project's remembered ending for the selected platform, if any."""
        if not self.state.project_id:
            return
        platform = outro_library.platform_key(self.plan.platform or "youtube")
        defaults = db.outro_defaults(self.state.conn, self.state.project_id)
        if platform not in defaults:
            return  # nothing was ever saved for this platform; leave the brand kit alone
        row = outro_library.default_outro(self.state.conn, self.state.project_id, platform)
        if row is None:
            outro_library.no_outro(self.plan)
        else:
            outro_library.apply_clip(self.plan, row)
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()

    def _name_changed(self) -> None:
        name = self.name_edit.text().strip() or "Assembly"
        if name != self.plan.name:
            self._snapshot()
            self.plan.name = name
            self._refresh_summary()

    def add_asset(self, asset_id: str) -> None:
        row = self.state.asset(asset_id)
        if row is None:
            return
        duration = float(row["duration_s"]) if row["duration_s"] else None
        self._snapshot()
        segment = self.plan.add_segment(asset_id, row["path"], duration, label=row["filename"])
        if duration:
            self._durations[asset_id] = duration
        self._append_item(segment, len(self.plan.segments) - 1)
        self.timeline.setCurrentRow(self.timeline.count() - 1)
        self._refresh_summary()
        self.state.message(f"Added {Path(row['path']).name} to the assembly")

    def _append_item(self, segment: edl.Segment, index: int) -> None:
        item = QListWidgetItem(self._segment_label(segment, index + 1))
        item.setData(Qt.UserRole, index)
        item.setData(Qt.UserRole + 1, segment.path)
        item.setSizeHint(QSize(0, ROW_HEIGHT))
        self.timeline.addItem(item)
        self._load_icon(item, segment.path)

    def _load_icon(self, item: QListWidgetItem, path: str) -> None:
        try:
            stamp = Path(path).stat().st_mtime_ns
        except OSError:
            return
        pixmap = self._thumbs.request(path, stamp)
        if isinstance(pixmap, QPixmap) and not pixmap.isNull():
            item.setIcon(QIcon(pixmap))

    def _thumb_ready(self, path: str, cache_file: str) -> None:
        if not cache_file:
            return
        pixmap = QPixmap(cache_file)
        if pixmap.isNull():
            return
        icon = QIcon(pixmap)
        for position in range(self.timeline.count()):
            item = self.timeline.item(position)
            if item is not None and item.data(Qt.UserRole + 1) == path:
                item.setIcon(icon)

    def _segment_label(self, segment: edl.Segment, index: int) -> str:
        end = f"{segment.out_s:.2f}s" if segment.out_s is not None else "end"
        name = Path(segment.path).name
        entry = transitions.get(segment.transition)
        suffix = ""
        if index > 1 and entry.engine != "cut":
            suffix = f" · {transitions.short_label(segment.transition, segment.transition_direction)}"
        elif index == 1 and entry.engine != "cut":
            suffix = f" · {transitions.short_label(segment.transition, segment.transition_direction)}"
        return f"{index}. {name}\n{segment.in_s:.2f}s → {end}{suffix}"

    def _remove_selected(self) -> None:
        row = self.timeline.currentRow()
        if row < 0 or self._is_outro_row(row):
            return
        self._snapshot()
        self.plan.remove(row)
        self.timeline.takeItem(row)
        self._renumber()
        self._refresh_summary()

    def _move(self, delta: int) -> None:
        row = self.timeline.currentRow()
        if row < 0 or self._is_outro_row(row):
            return
        target = row + delta
        if not self.plan.move(row, delta):
            return
        self._snapshot()
        item = self.timeline.takeItem(row)
        self.timeline.insertItem(target, item)
        self.timeline.setCurrentRow(target)
        self._renumber()
        self._refresh_summary()

    def _timeline_reordered(self, *_args) -> None:
        order = []
        for position in range(self.timeline.count()):
            item = self.timeline.item(position)
            index = item.data(Qt.UserRole)
            if isinstance(index, int) and 0 <= index < len(self.plan.segments):
                order.append(self.plan.segments[index])
        if len(order) == len(self.plan.segments):
            if [id(s) for s in order] != [id(s) for s in self.plan.segments]:
                self._snapshot()
            self.plan.segments = order
            self._renumber()
            self._refresh_summary()
        # The branded ending always sits last; a drag that moved it (or dropped a clip below
        # it) is undone by rebuilding the list from the plan.
        if self._outro_row() not in (-1, self.timeline.count() - 1):
            self._rebuild_timeline()

    def _boundary_for_row(self, row: int) -> transitions.Boundary | None:
        """Transition that runs into timeline ``row`` (``None`` for the first clip)."""
        if row <= 0 or row >= len(self.plan.segments):
            return None
        return self.plan.boundary_at(row)

    def _timeline_menu(self, position) -> None:
        row = self.timeline.indexAt(position).row()
        if row >= 0:
            self.timeline.setCurrentRow(row)
        menu = QMenu(self)
        menu.addAction("Transition library…", lambda: self.open_transition_browser(False))
        menu.addAction("Apply a transition to all cuts…", lambda: self.open_transition_browser(True))
        remove = menu.addAction("Remove transition", lambda: self.remove_transition(row if row >= 0 else None))
        boundary = self._boundary_for_row(row)
        remove.setEnabled(bool(boundary) and not boundary.is_cut)
        menu.exec(self.timeline.viewport().mapToGlobal(position))

    def _renumber(self) -> None:
        for position in range(self.timeline.count()):
            item = self.timeline.item(position)
            if item.data(OUTRO_ROLE):
                item.setText(self._outro_label())
                continue
            item.setData(Qt.UserRole, position)
            if position < len(self.plan.segments):
                segment = self.plan.segments[position]
                item.setData(Qt.UserRole + 1, segment.path)
                item.setText(self._segment_label(segment, position + 1))
        self.timeline.viewport().update()

    def _rebuild_timeline(self) -> None:
        self.timeline.blockSignals(True)
        self.timeline.clear()
        for index, segment in enumerate(self.plan.segments):
            self._append_item(segment, index)
        appended = self._append_outro_item()
        self.timeline.blockSignals(False)
        if self.plan.segments:
            self.timeline.setCurrentRow(0)
        elif not appended:
            self._load_segment_controls(-1)

    # ------------------------------------------------------------------ outro row
    def _outro_row(self) -> int:
        """Index of the branded-ending row, or -1 when no outro is appended."""
        for position in range(self.timeline.count()):
            item = self.timeline.item(position)
            if item is not None and item.data(OUTRO_ROLE):
                return position
        return -1

    def _is_outro_row(self, row: int) -> bool:
        item = self.timeline.item(row) if row >= 0 else None
        return bool(item is not None and item.data(OUTRO_ROLE))

    def _outro_label(self) -> str:
        outro = self.plan.outro
        seconds = self.plan.outro_seconds()
        overlap = self.plan.outro_overlap()
        entry = self._library_entry()
        if entry is not None:
            name = str(entry["name"])
            if entry["variant"]:
                name += f" · {entry['variant']}"
        else:
            name = Path(outro.path).name if outro.path else "brand card"
        if outro.mode == "logo_card":
            name = "Branded end card"
        join = "cut" if overlap <= 0 else (
            f"{transitions.short_label(outro.transition, outro.transition_direction)} "
            f"{overlap:.2f}s"
        )
        return f"▶ OUTRO · {name}\n{seconds:.2f}s · {join} · included in the render"

    def _append_outro_item(self) -> bool:
        """Show the branded ending as the last timeline segment.

        The outro really is part of the finished video, so it belongs on the timeline rather
        than only in a total. It is not draggable and not a source clip: edits skip it.
        """
        if not self.plan.outro.appends:
            return False
        if self.plan.outro.mode == "append" and not self.plan.outro.path:
            return False
        item = QListWidgetItem(self._outro_label())
        item.setData(OUTRO_ROLE, True)
        item.setData(Qt.UserRole + 1, self.plan.outro.path)
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        item.setSizeHint(QSize(0, ROW_HEIGHT))
        item.setForeground(QColor("#8fb8ff"))
        item.setToolTip(
            "Branded ending: appended after the last clip."
            " Pick its transition in Branded ending → Transition."
        )
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self.timeline.addItem(item)
        if self.plan.outro.path:
            self._load_icon(item, self.plan.outro.path)
        else:
            self._load_icon(item, "")
        return True

    def split_selected(self) -> None:
        row = self.timeline.currentRow()
        if not (0 <= row < len(self.plan.segments)) or self._is_outro_row(row):
            self.state.message("Select a clip in the timeline to split it")
            return
        segment = self.plan.segments[row]
        total = self._durations.get(segment.asset_id)
        if total is None:
            try:
                total = media.probe(segment.path).duration_s
            except Exception:
                total = None
        start = float(segment.in_s)
        end = float(segment.out_s) if segment.out_s is not None else (total or start + 1.0)
        at = None
        if self.preview.path == segment.path and self.preview.player.duration():
            at = self.preview.player.position() / 1000.0
        if at is None or not (start + 0.05 < at < end - 0.05):
            at = start + (end - start) / 2.0
        if not (start + 0.05 < at < end - 0.05):
            self.state.message("This clip is too short to split")
            return
        self._snapshot()
        first = edl.Segment(
            asset_id=segment.asset_id,
            path=segment.path,
            in_s=start,
            out_s=at,
            label=segment.label,
            gain_db=segment.gain_db,
        )
        second = edl.Segment(
            asset_id=segment.asset_id,
            path=segment.path,
            in_s=at,
            out_s=segment.out_s,
            label=segment.label,
            transition=segment.transition,
            transition_duration_s=segment.transition_duration_s,
            gain_db=segment.gain_db,
        )
        self.plan.segments[row : row + 1] = [first, second]
        self._rebuild_timeline()
        self.timeline.setCurrentRow(row + 1)
        self._refresh_summary()
        self.state.message(f"Split {Path(segment.path).name} at {at:.2f}s — sources untouched")

    def _load_segment_controls(self, row: int) -> None:
        if self._is_outro_row(row):
            # The branded ending has no trims; point the user at its own transition controls.
            for widget in (self.in_spin, self.out_spin, self.transition_combo, self.transition_spin):
                widget.setEnabled(False)
            self._preview_outro()
            return
        for widget in (self.in_spin, self.out_spin, self.transition_combo, self.transition_spin):
            widget.setEnabled(True)
        if not (0 <= row < len(self.plan.segments)):
            return
        segment = self.plan.segments[row]
        source = self._durations.get(segment.asset_id)
        if source is None:
            try:
                source = media.probe(segment.path).duration_s
            except Exception:
                source = None
            self._durations[segment.asset_id] = source
        for widget in (self.in_spin, self.out_spin, self.transition_combo, self.transition_spin):
            widget.blockSignals(True)
        self.in_spin.setRange(0.0, max(0.1, (source or 60.0) - 0.1))
        self.out_spin.setRange(0.0, source or 3600.0)
        self.in_spin.setValue(segment.in_s)
        self.out_spin.setValue(segment.out_s if segment.out_s is not None else (source or 0.0))
        index = self.transition_combo.findData(segment.transition)
        self.transition_combo.setCurrentIndex(max(0, index))
        self.transition_spin.setValue(float(segment.transition_duration_s or 0.5))
        for widget in (self.in_spin, self.out_spin, self.transition_combo, self.transition_spin):
            widget.blockSignals(False)
        self.out_spin.setSpecialValueText("end")
        entry = transitions.get(segment.transition)
        self.transition_spin.setEnabled(entry.engine != "cut")
        self.transition_spin.setToolTip(
            f"{entry.label}: the two clips overlap by this much"
            if entry.engine != "cut"
            else "Cut (hard): the next clip starts on a new frame"
        )
        self._preview_segment(segment)

    def _preview_segment(self, segment: edl.Segment) -> None:
        if not Path(segment.path).is_file():
            self.preview.show_error(f"File not found: {segment.path}")
            self.preview_status.setText("Source file is missing.")
            return
        if self.preview.path != segment.path:
            self.preview.set_source(segment.path, autoplay=False)
        end = f"{segment.out_s:.2f}s" if segment.out_s is not None else "end"
        self.preview_status.setText(f"{Path(segment.path).name} · {segment.in_s:.2f}s → {end}")

    def play_selected(self) -> None:
        row = self.timeline.currentRow()
        if not (0 <= row < len(self.plan.segments)):
            self.state.message("Select a clip to play")
            return
        segment = self.plan.segments[row]
        if not Path(segment.path).is_file():
            self.preview.show_error(f"File not found: {segment.path}")
            return
        self.preview.set_source(segment.path, autoplay=True)
        position = int(max(0.0, segment.in_s) * 1000)

        def seek_when_ready() -> None:
            if self.preview.player.duration():
                self.preview.player.setPosition(position)

        QTimer.singleShot(250, seek_when_ready)
        self.preview_status.setText(f"Playing {Path(segment.path).name} from {segment.in_s:.2f}s")

    def play_outro(self) -> None:
        path = self.outro_path.text().strip()
        if not path or not Path(path).is_file():
            self.state.message("Choose an outro file first")
            return
        self.preview.set_source(path, autoplay=True)
        self.preview_status.setText(f"Outro: {Path(path).name}")

    def _trim_changed(self) -> None:
        row = self.timeline.currentRow()
        if not (0 <= row < len(self.plan.segments)):
            return
        self._snapshot("trim")
        segment = self.plan.segments[row]
        segment.in_s = self.in_spin.value()
        source = self._durations.get(segment.asset_id)
        if source is not None and self.out_spin.value() >= source - 0.01:
            segment.out_s = None
        else:
            segment.out_s = self.out_spin.value()
        item = self.timeline.item(row)
        if item:
            item.setText(self._segment_label(segment, row + 1))
        self._refresh_summary()

    def _transition_changed(self) -> None:
        row = self.timeline.currentRow()
        if not (0 <= row < len(self.plan.segments)):
            return
        self._snapshot("transition")
        segment = self.plan.segments[row]
        previous = transitions.get(segment.transition)
        segment.transition = self.transition_combo.currentData()
        entry = transitions.get(segment.transition)
        if previous.directional and not entry.directional:
            segment.transition_direction = ""
        elif entry.directional and not segment.transition_direction:
            segment.transition_direction = entry.default_direction
        segment.transition_duration_s = self.transition_spin.value()
        self.transition_spin.setEnabled(entry.engine != "cut")
        item = self.timeline.item(row)
        if item:
            item.setText(self._segment_label(segment, row + 1))
        self.timeline.viewport().update()
        self._refresh_summary()

    # ------------------------------------------------------------------ transition library
    def open_transition_browser(self, apply_all: bool = False) -> bool:
        """Open the visual library for the selected cut (or every cut)."""
        row = max(0, self.timeline.currentRow())
        current = self.plan.boundary_at(row)
        dialog = TransitionBrowser(
            self,
            current=current if not apply_all else None,
            cut_count=max(0, len(self.plan.segments) - 1),
        )
        if dialog.exec() != QDialog.Accepted or dialog.boundary() is None:
            return False
        chosen = dialog.boundary()
        self.apply_transition(chosen, row, apply_all=dialog.apply_to_all() or apply_all)
        return True

    def apply_transition(
        self, boundary: transitions.Boundary, row: int, *, apply_all: bool = False
    ) -> None:
        """Store a transition on one cut (or all of them) as a single undoable step."""
        if not self.plan.segments:
            return
        self._snapshot()
        targets = range(len(self.plan.segments)) if apply_all else [row]
        applied = 0
        for index in targets:
            if not (0 <= index < len(self.plan.segments)):
                continue
            segment = self.plan.segments[index]
            if index == 0:
                # The first clip has nothing before it: only "apply to all" is meaningful here.
                if not apply_all:
                    continue
            segment.transition = boundary.key
            segment.transition_direction = boundary.direction
            segment.transition_duration_s = boundary.duration
            applied += 1
        self._rebuild_timeline()
        self._load_segment_controls(self.timeline.currentRow())
        self._refresh_summary()
        name = boundary.label() if boundary.key != "none" else "Cut (hard)"
        where = f"all {applied} cut(s)" if apply_all else f"cut {max(1, row)}"
        self.state.message(f"{name} on {where}")

    def remove_transition(self, row: int | None = None) -> None:
        index = self.timeline.currentRow() if row is None else row
        if not (0 <= index < len(self.plan.segments)):
            return
        segment = self.plan.segments[index]
        if transitions.get(segment.transition).engine == "cut":
            return
        self._snapshot()
        segment.transition = "none"
        segment.transition_direction = ""
        self._rebuild_timeline()
        self._refresh_summary()
        self.state.message("Transition removed")

    def _outro_mode_changed(self) -> None:
        self.plan.outro.mode = self.outro_mode.currentData()
        self._settings_changed()
        self._rebuild_timeline()

    # ------------------------------------------------------------------ outro presets
    def reset_layout(self) -> None:
        """Restore the default preview/timeline and timeline/settings splits."""
        self.layout_group.reset()

    def reload_outro_presets(self) -> None:
        """Fill the preset picker from the shared preset table."""
        current = self.outro_preset.currentData()
        self.outro_preset.blockSignals(True)
        self.outro_preset.clear()
        self.outro_preset.addItem("Custom ending", None)
        try:
            for row in db.list_outro_presets(self.state.conn):
                self.outro_preset.addItem(str(row["name"]), row["id"])
        except Exception:  # noqa: BLE001 - the picker is a convenience
            pass
        index = self.outro_preset.findData(current)
        self.outro_preset.setCurrentIndex(max(0, index))
        self.outro_preset.blockSignals(False)

    def _outro_preset_chosen(self) -> None:
        preset_id = self.outro_preset.currentData()
        if not preset_id:
            return
        row = db.get_outro_preset(self.state.conn, str(preset_id))
        if row is None:
            return
        self.apply_outro_preset(dict(row))

    def apply_outro_preset(self, values: dict) -> None:
        """Load a saved ending into the plan without touching the clips."""
        self.plan.outro.path = str(values.get("outro_path") or "")
        self.plan.outro.library_id = ""
        self.plan.outro.mode = str(values.get("outro_mode") or "append")
        self.plan.outro.duration_s = float(values.get("outro_duration_s") or 4.0)
        self.plan.outro.transition = transitions.get(str(values.get("transition") or "none")).key
        self.plan.outro.transition_duration_s = float(values.get("transition_duration_s") or 0.0)
        self.plan.outro.transition_direction = str(values.get("transition_direction") or "")
        if values.get("brand_name"):
            self.plan.outro.brand_name = str(values["brand_name"])
        if values.get("cta_text"):
            self.plan.outro.cta_text = str(values["cta_text"])
        if values.get("disclosure_text"):
            self.plan.outro.disclosure_text = str(values["disclosure_text"])
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()
        self.state.message(f"Loaded ending '{values.get('name', 'preset')}'")

    def save_outro_preset(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        name, accepted = QInputDialog.getText(
            self, "Save ending", "Name for this ending (shared by every project):"
        )
        if not accepted or not name.strip():
            return
        if not self.plan.outro.path and self.plan.outro.mode == "append":
            QMessageBox.warning(self, "Save ending", "Choose an outro file first.")
            return
        try:
            db.save_outro_preset(
                self.state.conn,
                name.strip(),
                outro_path=self.plan.outro.path,
                outro_mode=self.plan.outro.mode,
                outro_duration_s=float(self.plan.outro.duration_s),
                transition=self.plan.outro.transition,
                transition_duration_s=float(self.plan.outro.transition_duration_s),
                transition_direction=self.plan.outro.transition_direction,
                brand_name=self.plan.outro.brand_name,
                cta_text=self.plan.outro.cta_text,
                disclosure_text=self.plan.outro.disclosure_text,
            )
        except Exception as exc:  # noqa: BLE001 - surface the reason to the user
            QMessageBox.warning(self, "Save ending", str(exc))
            return
        self.reload_outro_presets()
        self.state.message(f"Saved ending '{name.strip()}'")
        self.log.appendPlainText(f"Saved outro preset {name.strip()}")

    def apply_outro_to_all_plans(self) -> None:
        """Apply this ending, transition included, to every saved assembly of the project.

        This is the batch half of the workflow: render several approved clips with the same
        brand without editing each plan by hand.
        """
        if not self.state.project_id:
            return
        plans = [row for row in edl.list_plans(self.state.conn, self.state.project_id) if row["id"] != self.plan_id]
        if not plans:
            QMessageBox.information(
                self, "No other assemblies", "Save another assembly first, then apply this ending to it."
            )
            return
        answer = QMessageBox.question(
            self, "Apply ending",
            f"Use this ending in {len(plans)} saved assembly(ies)? Their clips are unchanged.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        changed = 0
        for row in plans:
            plan = edl.load_plan(self.state.conn, row["id"])
            if plan is None:
                continue
            plan.outro.path = self.plan.outro.path
            plan.outro.mode = self.plan.outro.mode
            plan.outro.duration_s = self.plan.outro.duration_s
            plan.outro.transition = self.plan.outro.transition
            plan.outro.transition_duration_s = self.plan.outro.transition_duration_s
            plan.outro.transition_direction = self.plan.outro.transition_direction
            plan.outro.library_id = self.plan.outro.library_id
            plan.outro.trim_s = 0.0
            plan.outro.brand_name = self.plan.outro.brand_name
            plan.outro.cta_text = self.plan.outro.cta_text
            plan.outro.disclosure_text = self.plan.outro.disclosure_text
            edl.save_plan(self.state.conn, self.state.project_id, plan, row["id"])
            changed += 1
        self.state.message(f"Applied the ending to {changed} assembly(ies)")
        self.log.appendPlainText(f"Applied outro to {changed} saved plan(s)")

    # ------------------------------------------------------------------ outro library
    def _library_entry(self):
        """The project library row this plan's ending came from, if it still exists."""
        if not self.plan.outro.library_id or not self.state.project_id:
            return None
        row = db.get_outro_clip(self.state.conn, self.plan.outro.library_id)
        if row is None or str(row["project_id"]) != str(self.state.project_id):
            return None
        return row

    def _refresh_outro_library_label(self) -> None:
        entry = self._library_entry()
        if entry is None:
            self.outro_library_label.setText(
                "No library ending selected" if not self.plan.outro.path else "Manual file (not from the library)"
            )
            return
        cut = transitions.short_label(
            self.plan.outro.transition, self.plan.outro.transition_direction
        )
        detail = f"{entry['name']} · {float(entry['duration_s'] or 0):.2f}s · {cut}"
        if entry["variant"]:
            detail += f" · {entry['variant']}"
        self.outro_library_label.setText(detail)

    def open_outro_library(self) -> None:
        """Browse the project's outro videos and use one as this assembly's ending."""
        if not self.state.project_id:
            self.state.message("Open a project first")
            return
        dialog = OutroLibraryDialog(
            self,
            self.state,
            platform=self.plan.platform or "youtube",
            current_library_id=self.plan.outro.library_id,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        self._snapshot()
        if dialog.explicit_no_outro:
            outro_library.no_outro(self.plan)
        else:
            row = dialog.selected_row
            if row is None:
                return
            outro_library.apply_clip(
                self.plan,
                row,
                transition=str(row["transition"] or "none"),
                transition_duration_s=float(row["transition_duration_s"] or 0.0),
                transition_direction=str(row["transition_direction"] or ""),
            )
            self.state.message(f"Using “{row['name']}” as the ending")
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()

    def open_outro_compare(self) -> None:
        """Render short A/B previews of several outros and cuts."""
        if not self.state.project_id:
            self.state.message("Open a project first")
            return
        if not self.plan.segments:
            self.state.message("Add at least one clip before comparing endings")
            return
        dialog = OutroCompareDialog(
            self,
            self.state,
            self.plan,
            plan_id=self.plan_id,
            apply_current=self._apply_comparison_ending,
            platform=self.plan.platform or "youtube",
        )
        dialog.exec()

    def _apply_comparison_ending(self, combo) -> None:
        """Store the winning A/B combination on this assembly (clips untouched)."""
        self._snapshot()
        row = db.get_outro_clip(self.state.conn, combo.outro_id) if combo.outro_id else None
        if row is not None:
            outro_library.apply_clip(
                self.plan,
                row,
                transition=combo.transition,
                transition_duration_s=combo.transition_duration_s,
                transition_direction=combo.transition_direction,
            )
        else:
            outro_library.apply_shape(
                self.plan,
                path=combo.path,
                transition=combo.transition,
                transition_duration_s=combo.transition_duration_s,
                transition_direction=combo.transition_direction,
            )
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()
        self.log.appendPlainText(f"Applied A/B winner: {combo.label}")

    def apply_platform_default(self) -> None:
        """Load this project's remembered ending for the selected platform."""
        if not self.state.project_id:
            return
        platform = self.platform_combo.currentData() or "youtube"
        row = outro_library.default_outro(self.state.conn, self.state.project_id, platform)
        self._snapshot()
        if row is None:
            if db.get_outro_default(self.state.conn, self.state.project_id, platform) == "":
                self.state.message(
                    f"No {outro_library.platform_label(platform)} default ending saved yet"
                )
                return
            outro_library.no_outro(self.plan)
            self.state.message(f"Applied the {outro_library.platform_label(platform)} default: No Outro")
        else:
            outro_library.apply_clip(self.plan, row)
            self.state.message(f"Applied {outro_library.platform_label(platform)} default “{row['name']}”")
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()

    def choose_no_outro(self) -> None:
        self._snapshot()
        outro_library.no_outro(self.plan)
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()
        self.state.message("No Outro: the video ends after the final clip")

    def _platform_changed(self) -> None:
        self.plan.platform = self.platform_combo.currentData() or ""
        self._refresh_summary()

    def preview_ending(self) -> None:
        """Render only the last clip → transition → outro, through the real renderer."""
        if self.worker is not None or self.preview_worker is not None:
            return
        if not self.plan.segments:
            self.state.message("Add a clip first")
            return
        if not self.plan.outro.appends or not self.plan.outro.path:
            self.state.message("This assembly has no outro to preview")
            return
        if not Path(self.plan.outro.path).is_file():
            self.state.message("The outro file is missing")
            return
        if not toolchain().available:
            QMessageBox.critical(self, "FFmpeg missing", "ffmpeg/ffprobe were not found on PATH.")
            return
        self._settings_changed()
        combo = outro_library.Combination(
            label="Ending",
            outro_id=self.plan.outro.library_id,
            path=self.plan.outro.path,
            transition=self.plan.outro.transition,
            transition_duration_s=self.plan.outro.transition_duration_s,
            transition_direction=self.plan.outro.transition_direction,
        )
        # outro_s=0 keeps the whole outro file; only the source clip is shortened.
        short = outro_library.comparison_plan(self.plan, combo, lead_s=3.0, outro_s=0.0)
        short.name = "Ending preview"
        short.preset = PREVIEW_PRESET
        out_dir = cache_dir() / "ending-previews"
        out_dir.mkdir(parents=True, exist_ok=True)
        for stale in out_dir.glob("*.mp4"):
            stale.unlink(missing_ok=True)
        worker = RenderWorker(short, self.state.db_path, None, None, out_dir, preview=True)
        self.preview_worker = worker
        worker.progress.connect(
            lambda fraction, message: self._render_progress(fraction, message, preview=True)
        )
        worker.finished_with.connect(self._preview_finished)
        self.progress.setValue(0)
        self.progress.setFormat("Ending %p%")
        self.cancel_button.setEnabled(True)
        self.preview_status.setText("Rendering the ending sequence…")
        self._refresh_summary()
        self._watch_worker(worker)
        worker.start()

    def _outro_transition_changed(self) -> None:
        """Pick the cut into the outro, keeping the direction valid for the effect."""
        key = self.outro_transition.currentData() or "none"
        entry = transitions.get(key)
        direction = ""
        if entry.directional:
            current = self.plan.outro.transition_direction
            direction = current if current in entry.directions else entry.default_direction
        self.plan.outro.transition = entry.key
        self.plan.outro.transition_direction = direction
        if entry.engine == "cut":
            self.plan.outro.transition_duration_s = 0.0
        elif self.plan.outro.transition_duration_s <= 0:
            self.plan.outro.transition_duration_s = float(self.outro_transition_spin.value())
        self.outro_transition_spin.setEnabled(entry.engine != "cut")
        self._settings_changed()
        self._rebuild_timeline()

    def _toggle_normalize(self, enabled: bool) -> None:
        self.normalize_box.setText(f"Loudness normalisation: {'on' if enabled else 'off'}")
        self._settings_changed()

    def _settings_changed(self) -> None:
        self.plan.preset = self.preset_combo.currentData()
        self.plan.fit = self.fit_combo.currentData()
        self.plan.fps = self.fps_spin.value()
        self.plan.normalize_audio = self.normalize_box.isChecked()
        path_text = self.outro_path.text().strip()
        if path_text != self.plan.outro.path:
            # Typing a different file is a manual ending, not a library pick.
            self.plan.outro.library_id = ""
        self.plan.outro.path = path_text
        if path_text and not self.plan.outro.library_id and self.state.project_id:
            # A preset or brand kit that points at a library file should link back to it.
            match = self.state.conn.execute(
                "SELECT id FROM outro_clip WHERE project_id = ? AND path = ?",
                (self.state.project_id, str(Path(path_text).expanduser().resolve())),
            ).fetchone()
            if match is not None:
                self.plan.outro.library_id = str(match["id"])
        self.plan.platform = self.platform_combo.currentData() or ""
        self.plan.outro.duration_s = self.outro_duration.value()
        self.plan.outro.mode = self.outro_mode.currentData()
        self.plan.outro.transition = self.outro_transition.currentData() or "none"
        entry = transitions.get(self.plan.outro.transition)
        if entry.directional and self.plan.outro.transition_direction not in entry.directions:
            self.plan.outro.transition_direction = entry.default_direction
        if entry.engine == "cut":
            self.plan.outro.transition_duration_s = 0.0
        else:
            self.plan.outro.transition_duration_s = float(self.outro_transition_spin.value())
        self.plan.outro.brand_name = self.brand_name.text().strip()
        self.plan.outro.cta_text = self.brand_cta.text().strip()
        self.plan.outro.disclosure_text = self.brand_disclosure.text().strip()
        self.plan.logo.path = self.logo_path.text().strip()
        self._refresh_outro_library_label()
        self.plan.fade_in_s = self.fade_in_spin.value()
        self.plan.fade_out_s = self.fade_out_spin.value()
        self._refresh_outro_row()
        self._refresh_summary()

    def _browse_into(self, target: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose media", str(Path.home()), "Media (*.mp4 *.mov *.png *.jpg *.jpeg *.webp)"
        )
        if path:
            target.setText(path)
            self._settings_changed()

    def _refresh_outro_row(self) -> None:
        """Keep the timeline's outro row in step without rebuilding the whole list."""
        shown = self._outro_row()
        needed = self.plan.outro.appends and not (
            self.plan.outro.mode == "append" and not self.plan.outro.path
        )
        if needed and shown < 0:
            self.timeline.blockSignals(True)
            self._append_outro_item()
            self.timeline.blockSignals(False)
        elif not needed and shown >= 0:
            self.timeline.blockSignals(True)
            self.timeline.takeItem(shown)
            self.timeline.blockSignals(False)
        elif needed:
            item = self.timeline.item(shown)
            if item is not None:
                item.setText(self._outro_label())
                item.setData(Qt.UserRole + 1, self.plan.outro.path)
                if self.plan.outro.path:
                    self._load_icon(item, self.plan.outro.path)

    def _refresh_summary(self) -> None:
        total = self.plan.total_duration()
        self.duration_label.setText(self._duration_text())
        self.duration_label.setToolTip(
            "Total runtime of the finished video, including the branded ending."
        )
        problems = self.plan.validate()
        self.settings_hint.setText("Ready to render" if not problems else "\n".join(f"• {p}" for p in problems[:4]))
        busy = self.worker is not None or self.preview_worker is not None
        self.render_button.setEnabled(not problems and not busy)
        self.preview_button.setEnabled(not problems and not busy)

    def _duration_text(self) -> str:
        """Total runtime, with the branded ending spelled out when one is appended.

        A bare total hides why it changed; showing the parts makes an appended outro (and the
        overlap it costs) visible at a glance.
        """
        total = self.plan.total_duration()
        clips = self.plan.clips_duration()
        outro = self.plan.outro_seconds()
        if outro <= 0:
            return f"{len(self.plan.segments)} clip(s) · {total:.2f}s"
        overlap = self.plan.outro_overlap()
        parts = f"{len(self.plan.segments)} clip(s) · {clips:.2f}s + outro {outro:.2f}s"
        if overlap > 0:
            parts += f" − {overlap:.2f}s overlap"
        return f"{parts} = {total:.2f}s"

    def _preview_outro(self) -> None:
        """Show the branded ending in the preview when its timeline row is selected."""
        path = self.plan.outro.path
        if self.plan.outro.mode == "logo_card" or not path:
            self.preview_status.setText(
                "Branded end card is rendered by FFmpeg; its transition is set above."
            )
            return
        if not Path(path).is_file():
            self.preview_status.setText(f"Outro file is missing: {path}")
            return
        self.preview.set_source(path, autoplay=False)
        self.preview_status.setText(
            f"Outro · {Path(path).name} · {self.plan.outro_seconds():.2f}s"
        )

    def _validate_plan(self) -> None:
        problems = self.plan.validate()
        if problems:
            QMessageBox.warning(self, "Plan needs attention", "\n".join(problems))
        else:
            QMessageBox.information(
                self, "Plan ready", f"{len(self.plan.segments)} clip(s), {self.plan.total_duration():.1f}s expected"
            )

    # ------------------------------------------------------------------ preview render
    def start_preview(self) -> None:
        if self.worker is not None or self.preview_worker is not None:
            return
        problems = self.plan.validate()
        if problems:
            QMessageBox.warning(self, "Cannot preview", "\n".join(problems))
            return
        if not toolchain().available:
            QMessageBox.critical(self, "FFmpeg missing", "ffmpeg/ffprobe were not found on PATH.")
            return
        self._settings_changed()
        source = edl.EditPlan.from_json(self.plan.to_json())
        source.preset = PREVIEW_PRESET
        out_dir = cache_dir() / "previews"
        out_dir.mkdir(parents=True, exist_ok=True)
        for stale in out_dir.glob("*.mp4"):
            stale.unlink(missing_ok=True)
        worker = RenderWorker(source, self.state.db_path, None, None, out_dir, preview=True)
        self.preview_worker = worker
        worker.progress.connect(lambda fraction, message: self._render_progress(fraction, message, preview=True))
        worker.finished_with.connect(self._preview_finished)
        self.progress.setValue(0)
        self.progress.setFormat("Preview %p%")
        self.cancel_button.setEnabled(True)
        self.log.appendPlainText("Building a low-resolution preview of the timeline…")
        self.preview_status.setText("Rendering preview…")
        self._refresh_summary()
        self._watch_worker(worker)
        worker.start()

    def _watch_worker(self, worker: RenderWorker) -> None:
        """Drop the reference only once QThread has actually finished.

        ``finished_with`` is emitted from inside ``run()``; clearing ``self.worker`` in that slot
        can garbage-collect a still-running QThread and abort the process. The ``finished`` signal
        is the safe point.
        """
        worker.finished.connect(lambda w=worker: self._worker_finished(w))

    def _worker_finished(self, worker: RenderWorker) -> None:
        if self.worker is worker:
            self.worker = None
        if self.preview_worker is worker:
            self.preview_worker = None
        worker.deleteLater()
        self.cancel_button.setEnabled(False)
        self._refresh_summary()

    def _preview_finished(self, result: dict) -> None:
        self.cancel_button.setEnabled(False)
        self.progress.setFormat("%p%")
        if result.get("status") == "ok" and result.get("path"):
            self._preview_path = str(result["path"])
            self.progress.setValue(100)
            self.preview.set_source(self._preview_path, autoplay=True)
            self.preview_status.setText(f"Assembled preview · {Path(self._preview_path).name}")
            self.log.appendPlainText(
                f"Preview ready: {result['path']} · {float(result.get('duration') or 0):.2f}s"
            )
            self.state.message("Preview ready")
        elif result.get("status") == "canceled":
            self.progress.setValue(0)
            self.preview_status.setText("Preview canceled.")
            self.state.message("Preview canceled")
        else:
            self.progress.setValue(0)
            self.preview_status.setText(f"Preview failed: {result.get('error')}")
            self.log.appendPlainText(f"Preview failed: {result.get('error')}")
            self.state.message("Preview failed")
        self._refresh_summary()

    # ------------------------------------------------------------------ render
    def start_render(self) -> None:
        if self.worker is not None or self.preview_worker is not None:
            return
        problems = self.plan.validate()
        if problems:
            QMessageBox.warning(self, "Cannot render", "\n".join(problems))
            return
        tools = toolchain()
        if not tools.available:
            QMessageBox.critical(self, "FFmpeg missing", "ffmpeg/ffprobe were not found on PATH.")
            return
        if not self.state.project_id:
            QMessageBox.warning(self, "No project", "Create or select a project first.")
            return
        self._settings_changed()
        out_dir = default_render_dir()
        self.worker = RenderWorker(self.plan, self.state.db_path, self.state.project_id, self.plan_id, out_dir)
        self.worker.progress.connect(lambda fraction, message: self._render_progress(fraction, message))
        self.worker.finished_with.connect(self._render_finished)
        self._clear_result()
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.log.appendPlainText(f"Rendering {len(self.plan.segments)} clip(s) → {out_dir}")
        self.render_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self._watch_worker(self.worker)
        self.worker.start()
        self._refresh_summary()

    def _render_progress(self, fraction: float, message: str, preview: bool = False) -> None:
        self.progress.setValue(int(fraction * 100))
        self.log.appendPlainText(message)

    def _cancel_render(self) -> None:
        worker = self.worker or self.preview_worker
        if worker is None:
            return
        worker.cancel()
        self.cancel_button.setEnabled(False)
        self.log.appendPlainText("Cancel requested — stopping ffmpeg…")
        self.state.message("Canceling render")

    def _render_finished(self, result: dict) -> None:
        self.render_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        if result.get("status") == "ok":
            self.progress.setValue(100)
            self.log.appendPlainText(
                f"Done: {result.get('path')} · {float(result.get('duration') or 0):.2f}s "
                f"(expected {float(result.get('expected') or 0):.2f}s)"
            )
            validation = result.get("validation") or {}
            if validation.get("ok"):
                self.log.appendPlainText("Validation: streams, duration and edge frames OK")
            self.state.message("Render complete")
            if result.get("path"):
                self.preview.set_source(str(result["path"]), autoplay=False)
                self.preview_status.setText(f"Rendered result · {Path(str(result['path'])).name}")
                self._show_result(result)
        elif result.get("status") == "canceled":
            self.progress.setValue(0)
            self.log.appendPlainText("Render canceled; the partial file was removed and sources are untouched.")
            self.state.message("Render canceled")
        else:
            self.progress.setValue(0)
            self.log.appendPlainText(f"Render failed: {result.get('error')}")
            self.state.message("Render failed")
        self._refresh_summary()

    def _show_result(self, result: dict) -> None:
        """Surface the finished file with the three things a user does next."""
        path = Path(str(result.get("path") or ""))
        self._rendered_path = str(path) if str(path) else ""
        self._rendered_id = str(result.get("render_id") or "")
        duration = float(result.get("duration") or 0.0)
        expected = float(result.get("expected") or 0.0)
        validation = result.get("validation") or {}
        checks = "validated" if validation.get("ok") else "not validated"
        self.result_status.setText(
            f"✓ Render complete — {path.name} · {duration:.2f}s "
            f"(expected {expected:.2f}s) · {checks}"
        )
        self.result_box.setVisible(True)
        self.play_result_button.setEnabled(path.is_file())
        self.reveal_result_button.setEnabled(path.is_file())
        # Publishing the original clip instead of the finished file is the failure this
        # button exists to prevent, so it stays off until a real render exists.
        self.publish_result_button.setEnabled(bool(self._rendered_id) and path.is_file())
        self.publish_result_button.setToolTip(
            "Open Publishing with this rendered MP4 selected"
            if self._rendered_id
            else "Render to the catalogue first: an unsaved render cannot be published"
        )

    def _clear_result(self) -> None:
        self._rendered_path = ""
        self._rendered_id = ""
        self.result_box.setVisible(False)
        self.result_status.setText("")

    def play_rendered(self) -> None:
        """Play the finished MP4, including the appended outro."""
        if not self._rendered_path or not Path(self._rendered_path).is_file():
            self.state.message("The rendered file is no longer on disk")
            return
        self.preview.set_source(self._rendered_path, autoplay=True)
        self.preview_status.setText(f"Rendered result · {Path(self._rendered_path).name}")
        self.state.message("Playing the rendered video")

    def reveal_rendered(self) -> None:
        if not self._rendered_path:
            return
        target = Path(self._rendered_path)
        try:
            # Prefer selecting the file itself; fall back to its folder on desktops whose
            # file manager ignores --select.
            opener = shutil.which("xdg-open")
            if opener:
                subprocess.Popen(  # noqa: S603
                    [opener, str(target.parent)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except OSError as exc:
            QMessageBox.warning(self, "Could not open folder", str(exc))
            return
        self.state.message(f"Revealed {target.name}")

    def publish_rendered(self) -> None:
        """Hand the finished render to Publishing — never the original source clip."""
        if not self._rendered_id:
            return
        self.publish_requested.emit(self._rendered_id)

    def _open_renders(self) -> None:
        target = default_render_dir()
        target.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
        except OSError as exc:
            QMessageBox.warning(self, "Could not open folder", str(exc))

    def save_plan(self) -> None:
        if not self.state.project_id:
            QMessageBox.warning(self, "No project", "Create or select a project first.")
            return
        self.plan.name = self.name_edit.text().strip() or "Assembly"
        self.plan_id = edl.save_plan(self.state.conn, self.state.project_id, self.plan, self.plan_id)
        self._remember_project_outro()
        self.state.message(f"Saved plan {self.plan.name}")
        self.log.appendPlainText(f"Saved edit plan {self.plan_id}")

    def _remember_project_outro(self) -> None:
        """Store this project's preferred cut into its branded ending.

        Saving an assembly is the moment a user commits to a look, so the outro transition is
        remembered there and offered again the next time the project is opened.
        """
        if not self.state.project_id:
            return
        now = db.utc_now()
        try:
            with db.transaction(self.state.conn):
                row = self.state.conn.execute(
                    "SELECT id FROM brand_kit WHERE project_id = ? ORDER BY updated_at DESC LIMIT 1",
                    (self.state.project_id,),
                ).fetchone()
                if row is not None:
                    self.state.conn.execute(
                        "UPDATE brand_kit SET outro_transition = ?, outro_transition_duration_s = ?,"
                        " outro_transition_direction = ?, updated_at = ? WHERE id = ?",
                        (
                            self.plan.outro.transition,
                            float(self.plan.outro.transition_duration_s),
                            self.plan.outro.transition_direction,
                            now,
                            row["id"],
                        ),
                    )
        except Exception:  # noqa: BLE001 - remembering a preference must never fail a save
            pass

    def open_plan(self) -> bool:
        if not self.state.project_id:
            QMessageBox.warning(self, "No project", "Create or select a project first.")
            return False
        plans = edl.list_plans(self.state.conn, self.state.project_id)
        if not plans:
            QMessageBox.information(self, "No saved plans", "Save a plan first, then reopen it here.")
            return False
        dialog = PlanDialog(plans, self)
        if dialog.exec() != QDialog.Accepted:
            return False
        plan_id = dialog.selected_id()
        plan = edl.load_plan(self.state.conn, plan_id)
        if plan is None:
            QMessageBox.warning(self, "Missing plan", "That plan is no longer in the catalogue.")
            return False
        self._snapshot()
        self.plan = plan
        self.plan_id = plan_id
        self.name_edit.setText(plan.name)
        self._sync_controls()
        self._rebuild_timeline()
        self._refresh_summary()
        self.log.appendPlainText(f"Loaded plan {plan.name} ({len(plan.segments)} clip(s))")
        self.state.message(f"Loaded plan {plan.name}")
        return True

    def export_plan(self, path: Path) -> None:
        path.write_text(self.plan.to_json(), encoding="utf-8")

    def _export_plan(self) -> None:
        name = db.slugify(self.plan.name, "assembly")
        path, _ = QFileDialog.getSaveFileName(self, "Export plan", str(Path.home() / f"{name}.json"), "JSON (*.json)")
        if path:
            self.export_plan(Path(path))
            self.state.message(f"Exported plan to {path}")

    def reset(self) -> None:
        if self.plan.segments:
            self._snapshot()
        self.plan = edl.EditPlan(name=self.name_edit.text().strip() or "Assembly")
        self.plan_id = None
        self.timeline.clear()
        self._durations.clear()
        self._sync_controls()
        self._refresh_summary()
        self.preview.clear()
        self.preview_status.setText("Select a clip to preview it.")
        self._clear_result()


__all__ = ["EditorPage", "PlanDialog", "RenderWorker", "PREVIEW_PRESET"]
