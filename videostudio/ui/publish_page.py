"""Publish page: pick approved clips, edit YouTube metadata, queue or upload.

Privacy defaults to private on every path; going public asks for an explicit confirmation.
The exact file to upload (original clip or a finished render) is always shown before submission
and is validated with ffprobe when the job is created.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QDateTime, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import db, library, media
from ..paths import cache_dir
from ..publish import settings as publish_settings
from ..publish import store, youtube
from ..publish.queue import PublishQueue, QueueOptions
from ..publish.types import (
    CATEGORIES,
    DEFAULT_CATEGORY,
    UploadMetadata,
    UploadProgress,
    dedupe_tags,
    format_bytes,
)
from .fields import CharCounter
from .layout import SplitterWorkspace
from .state import AppState

QUEUE_COLUMNS = ("Title", "Channel", "File", "Privacy", "Status", "Progress")


def choose_thumbnail_file(parent: QWidget | None = None) -> str:
    """Ask for a cover image and refuse one YouTube would not accept."""
    path, _selected = QFileDialog.getOpenFileName(
        parent, "Choose a custom thumbnail", "", "Images (*.jpg *.jpeg *.png)"
    )
    if not path:
        return ""
    try:
        return str(store.validate_thumbnail(path))
    except Exception as exc:  # noqa: BLE001 - shown to the user
        QMessageBox.warning(parent, "Thumbnail not usable", str(exc))
        return ""


class JobEditDialog(QDialog):
    """Per-video metadata, so a bulk batch does not force one shared title."""

    def __init__(self, row: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        metadata = store.job_metadata(row)
        self.setWindowTitle("Edit queued upload")
        self.setMinimumWidth(560)
        form = QFormLayout(self)

        header = QLabel(f"{Path(row['source_path']).name} → {row['channel_title'] or row['channel_id']}")
        header.setObjectName("Subtitle")
        header.setWordWrap(True)
        form.addRow(header)

        self.title_edit = QLineEdit(metadata.title)
        self.title_edit.setMaxLength(100)
        form.addRow("Title", self.title_edit)
        self.desc_edit = QPlainTextEdit(metadata.description)
        self.desc_edit.setFixedHeight(120)
        form.addRow("Description", self.desc_edit)
        self.tags_edit = QLineEdit(", ".join(metadata.tags))
        form.addRow("Tags", self.tags_edit)
        self.visibility_combo = QComboBox()
        for label, value in (("Private", "private"), ("Unlisted", "unlisted"), ("Public", "public")):
            self.visibility_combo.addItem(label, value)
        self.visibility_combo.setCurrentIndex(max(0, self.visibility_combo.findData(metadata.visibility)))
        form.addRow("Visibility", self.visibility_combo)
        self.category_combo = QComboBox()
        for value, label in CATEGORIES.items():
            self.category_combo.addItem(label, value)
        self.category_combo.setCurrentIndex(max(0, self.category_combo.findData(metadata.category_id)))
        form.addRow("Category", self.category_combo)
        self.kids_combo = QComboBox()
        self.kids_combo.addItem("No — not made for kids", 0)
        self.kids_combo.addItem("Yes — made for kids", 1)
        self.kids_combo.setCurrentIndex(1 if metadata.made_for_kids else 0)
        form.addRow("Made for kids", self.kids_combo)
        self.disclosure_check = QCheckBox("Disclose synthetic / altered content")
        self.disclosure_check.setChecked(metadata.synthetic_disclosure)
        form.addRow("", self.disclosure_check)

        thumbnail_row = QWidget()
        thumbnail_layout = QHBoxLayout(thumbnail_row)
        thumbnail_layout.setContentsMargins(0, 0, 0, 0)
        self.thumbnail_edit = QLineEdit(metadata.thumbnail_path)
        self.thumbnail_edit.setPlaceholderText("Optional JPEG/PNG, max 2 MB")
        thumbnail_layout.addWidget(self.thumbnail_edit, 1)
        thumbnail_choose = QPushButton("Choose…")
        thumbnail_choose.clicked.connect(self._choose_thumbnail)
        thumbnail_layout.addWidget(thumbnail_choose)
        thumbnail_clear = QPushButton("Clear")
        thumbnail_clear.clicked.connect(self.thumbnail_edit.clear)
        thumbnail_layout.addWidget(thumbnail_clear)
        form.addRow("Thumbnail", thumbnail_row)

        self.problem = QLabel("")
        self.problem.setObjectName("Meta")
        self.problem.setWordWrap(True)
        form.addRow(self.problem)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def metadata(self) -> UploadMetadata:
        return UploadMetadata(
            title=self.title_edit.text().strip(),
            description=self.desc_edit.toPlainText().strip(),
            tags=dedupe_tags([tag.strip() for tag in self.tags_edit.text().split(",")]),
            category_id=str(self.category_combo.currentData() or DEFAULT_CATEGORY),
            visibility=str(self.visibility_combo.currentData() or "private"),
            made_for_kids=bool(self.kids_combo.currentData()),
            synthetic_disclosure=self.disclosure_check.isChecked(),
            thumbnail_path=self.thumbnail_edit.text().strip(),
        )

    def _choose_thumbnail(self) -> None:
        path = choose_thumbnail_file(self)
        if path:
            self.thumbnail_edit.setText(path)

    def _accept(self) -> None:
        problems = self.metadata().validate()
        if problems:
            self.problem.setText(" ".join(problems))
            return
        self.accept()


class UploadPreviewDialog(QDialog):
    """Read-only summary of exactly what an upload will contain.

    Nothing is sent from here: this exists so the channel, file, privacy and metadata can be
    checked before a job is queued or an upload starts.
    """

    def __init__(
        self,
        *,
        files: list[Path],
        channel: str,
        metadata: UploadMetadata,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Upload preview — nothing is sent yet")
        self.setMinimumSize(640, 560)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        heading = QLabel(f"{len(files)} file(s) → {channel or 'no channel selected'}")
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        layout.addWidget(heading)

        facts = QFormLayout()
        privacy = metadata.visibility.upper() + (" · scheduled" if metadata.publish_at else "")
        facts.addRow("Privacy", QLabel(privacy))
        if metadata.publish_at:
            facts.addRow("Publish at (UTC)", QLabel(metadata.publish_at))
        facts.addRow("Category", QLabel(CATEGORIES.get(str(metadata.category_id), str(metadata.category_id))))
        facts.addRow("Made for kids", QLabel("yes" if metadata.made_for_kids else "no"))
        facts.addRow("Synthetic disclosure", QLabel("on" if metadata.synthetic_disclosure else "off"))
        layout.addLayout(facts)

        files_box = QGroupBox("Files to upload")
        files_layout = QVBoxLayout(files_box)
        self.files_list = QListWidget()
        for path in files:
            size = path.stat().st_size if path.is_file() else 0
            self.files_list.addItem(f"{path.name}  ·  {format_bytes(size)}\n{path}")
        self.files_list.setMaximumHeight(110)
        files_layout.addWidget(self.files_list)
        layout.addWidget(files_box)

        thumbnail = str(metadata.thumbnail_path or "")
        thumb_box = QGroupBox("Thumbnail")
        thumb_layout = QHBoxLayout(thumb_box)
        self.thumbnail_label = QLabel("No custom thumbnail")
        self.thumbnail_label.setObjectName("Meta")
        self.thumbnail_label.setWordWrap(True)
        self.thumbnail_label.setText(thumbnail or "No custom thumbnail (YouTube picks a frame)")
        thumb_layout.addWidget(self.thumbnail_label, 1)
        self.thumbnail_preview = QLabel()
        self.thumbnail_preview.setFixedSize(160, 90)
        self.thumbnail_preview.setStyleSheet("background:#0d0e13; border-radius:6px;")
        self.thumbnail_preview.setAlignment(Qt.AlignCenter)
        if thumbnail and Path(thumbnail).is_file():
            pixmap = QPixmap(thumbnail)
            if not pixmap.isNull():
                self.thumbnail_preview.setPixmap(
                    pixmap.scaled(160, 90, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
        thumb_layout.addWidget(self.thumbnail_preview)
        layout.addWidget(thumb_box)

        layout.addWidget(QLabel("Title"))
        self.title_view = QLineEdit(metadata.title)
        self.title_view.setReadOnly(True)
        self.title_counter = CharCounter(100)
        self.title_counter.set_text(metadata.title)
        title_row = QHBoxLayout()
        title_row.addWidget(self.title_view, 1)
        title_row.addWidget(self.title_counter)
        layout.addLayout(title_row)

        layout.addWidget(QLabel("Description"))
        self.description_view = QPlainTextEdit(metadata.description)
        self.description_view.setReadOnly(True)
        self.description_view.setMinimumHeight(120)
        self.description_counter = CharCounter(5000)
        self.description_counter.set_text(metadata.description)
        layout.addWidget(self.description_view, 1)
        counter_row = QHBoxLayout()
        counter_row.addStretch(1)
        counter_row.addWidget(self.description_counter)
        layout.addLayout(counter_row)

        layout.addWidget(QLabel("Tags"))
        self.tags_label = QLabel(", ".join(metadata.tags) or "—")
        self.tags_label.setObjectName("Meta")
        self.tags_label.setWordWrap(True)
        layout.addWidget(self.tags_label)

        note = QLabel("Nothing has been uploaded. Use “Add to queue” or “Upload now” when this looks right.")
        note.setObjectName("Meta")
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class QueueBridge(QWidget):
    """Turns queue-thread callbacks into Qt signals delivered on the GUI thread."""

    job_changed = Signal(str)
    progress = Signal(str, object)
    log = Signal(str)


class PublishPage(QWidget):
    library_changed = Signal()
    open_settings = Signal()

    def __init__(
        self,
        state: AppState,
        parent: QWidget | None = None,
        *,
        queue_factory: Callable[[], PublishQueue] | None = None,
        provider_factory: Callable[[sqlite3.Connection], Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self.state = state
        self.settings = publish_settings.load()
        self._provider_factory = provider_factory or (lambda conn: youtube.YouTubeProvider(conn))
        self._current_render: dict[str, Any] | None = None
        self._clip_cache: dict[str, dict[str, Any]] = {}
        self._suspend_form = False

        self.bridge = QueueBridge(self)
        self.bridge.job_changed.connect(self._job_changed)
        self.bridge.progress.connect(self._progress_changed)
        self.bridge.log.connect(self._log_line)

        self.queue = (
            queue_factory()
            if queue_factory is not None
            else PublishQueue(
                state.conn,
                db_path=state.db_path,
                project_id=state.project_id or None,
                options=QueueOptions(
                    chunk_size=self.settings.chunk_size,
                    daily_quota_units=self.settings.daily_quota_units,
                    daily_upload_limit=self.settings.daily_upload_limit,
                    poll_processing=self.settings.poll_processing,
                ),
            )
        )
        # Whatever queue we were handed, its callbacks land on the GUI thread through the bridge.
        self.queue.on_job = self.queue.on_job or self.bridge.job_changed.emit
        self.queue.on_progress = self.queue.on_progress or self.bridge.progress.emit
        self.queue.on_log = self.queue.on_log or self.bridge.log.emit

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Publish → YouTube")
        title.setObjectName("Title")
        header.addWidget(title)
        self.summary = QLabel("")
        self.summary.setObjectName("Subtitle")
        header.addWidget(self.summary)
        header.addStretch(1)
        self.channel_badge = QLabel("No YouTube account connected")
        self.channel_badge.setObjectName("Badge")
        header.addWidget(self.channel_badge)
        self.zernio_button = QPushButton("Other platforms…")
        self.zernio_button.setToolTip("Send the selected clip or render to Zernio (TikTok, Instagram, Facebook…)")
        self.zernio_button.clicked.connect(self.open_zernio)
        header.addWidget(self.zernio_button)
        connect_button = QPushButton("Manage accounts…")
        connect_button.clicked.connect(self.open_settings.emit)
        header.addWidget(connect_button)
        root.addLayout(header)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("PublishSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_clips())
        splitter.addWidget(self._build_form())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        splitter.setSizes([420, 760])
        splitter.widget(0).setMinimumWidth(280)
        splitter.widget(1).setMinimumWidth(320)

        queue = self._build_queue()
        queue.setMinimumHeight(150)
        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.setObjectName("PublishVertical")
        self.splitter.addWidget(splitter)
        self.splitter.addWidget(queue)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([520, 260])
        root.addWidget(self.splitter, 1)
        self.editor_splitter = splitter
        self.layout_group = SplitterWorkspace(
            self,
            state,
            "publish",
            {"main": self.splitter, "editor": splitter},
            defaults={"main": [520, 260], "editor": [420, 760]},
        )

        self.state.hub.project_changed.connect(lambda _pid: self.reload())
        self.state.hub.library_changed.connect(self.reload)
        self.reload()

    # ------------------------------------------------------------------ widgets
    def _build_clips(self) -> QWidget:
        box = QGroupBox("Approved clips")
        layout = QVBoxLayout(box)
        layout.setSpacing(6)

        self.clip_search = QLineEdit()
        self.clip_search.setPlaceholderText("Filter by title, pattern, filename…")
        self.clip_search.setClearButtonEnabled(True)
        self.clip_search.textChanged.connect(self._filter_clips)
        layout.addWidget(self.clip_search)

        self.clip_list = QListWidget()
        self.clip_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.clip_list.itemChanged.connect(self._clip_selection_changed)
        self.clip_list.currentItemChanged.connect(lambda *_args: self._fill_form_from_clip())
        layout.addWidget(self.clip_list, 1)

        row = QHBoxLayout()
        select_btn = QPushButton("Select all")
        select_btn.clicked.connect(self.select_all)
        row.addWidget(select_btn)
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self.clear_selection)
        row.addWidget(clear_btn)
        row.addStretch(1)
        layout.addLayout(row)

        self.clip_hint = QLabel("")
        self.clip_hint.setObjectName("Meta")
        self.clip_hint.setWordWrap(True)
        layout.addWidget(self.clip_hint)
        return box

    def _build_form(self) -> QWidget:
        box = QGroupBox("YouTube details")
        outer = QVBoxLayout(box)
        outer.setSpacing(8)

        form = QGridLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(6)

        self.channel_combo = QComboBox()
        self.channel_combo.currentIndexChanged.connect(self._channel_changed)
        form.addWidget(QLabel("Channel"), 0, 0)
        form.addWidget(self.channel_combo, 0, 1, 1, 2)
        self.assign_button = QPushButton("Assign…")
        self.assign_button.setToolTip(
            "Assign a connected YouTube channel to this project. Only assigned channels"
            " can receive this project's uploads."
        )
        self.assign_button.clicked.connect(self._assign_channel)
        form.addWidget(self.assign_button, 0, 3)

        self.source_combo = QComboBox()
        self.source_combo.currentIndexChanged.connect(self._source_changed)
        form.addWidget(QLabel("File to upload"), 1, 0)
        form.addWidget(self.source_combo, 1, 1, 1, 3)

        self.title_edit = QLineEdit()
        self.title_edit.setMaxLength(100)
        self.title_edit.setPlaceholderText("YouTube title (100 characters)")
        self.title_counter = CharCounter(100)
        self.title_edit.textChanged.connect(self.title_counter.set_text)
        title_row = QWidget()
        title_layout = QHBoxLayout(title_row)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(6)
        title_layout.addWidget(self.title_edit, 1)
        title_layout.addWidget(self.title_counter)
        form.addWidget(QLabel("Title"), 2, 0)
        form.addWidget(title_row, 2, 1, 1, 3)

        self.desc_edit = QPlainTextEdit()
        self.desc_edit.setPlaceholderText("Description, links, hashtags…")
        self.desc_edit.setFixedHeight(110)
        self.desc_counter = CharCounter(5000)
        self.desc_edit.textChanged.connect(lambda: self.desc_counter.set_text(self.desc_edit.toPlainText()))
        desc_row = QWidget()
        desc_layout = QVBoxLayout(desc_row)
        desc_layout.setContentsMargins(0, 0, 0, 0)
        desc_layout.setSpacing(2)
        desc_layout.addWidget(self.desc_edit)
        counter_row = QHBoxLayout()
        counter_row.setContentsMargins(0, 0, 0, 0)
        counter_row.addStretch(1)
        counter_row.addWidget(self.desc_counter)
        desc_layout.addLayout(counter_row)
        form.addWidget(QLabel("Description"), 3, 0, Qt.AlignTop)
        form.addWidget(desc_row, 3, 1, 1, 3)

        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText("Comma separated tags")
        form.addWidget(QLabel("Tags"), 4, 0)
        form.addWidget(self.tags_edit, 4, 1, 1, 3)

        self.visibility_combo = QComboBox()
        for label, value in (("Private", "private"), ("Unlisted", "unlisted"), ("Public", "public")):
            self.visibility_combo.addItem(label, value)
        self.visibility_combo.currentIndexChanged.connect(self._refresh_target_label)
        form.addWidget(QLabel("Visibility"), 5, 0)
        form.addWidget(self.visibility_combo, 5, 1)

        self.category_combo = QComboBox()
        for value, label in CATEGORIES.items():
            self.category_combo.addItem(f"{label}", value)
        form.addWidget(QLabel("Category"), 5, 2)
        form.addWidget(self.category_combo, 5, 3)

        self.kids_combo = QComboBox()
        self.kids_combo.addItem("No — not made for kids", 0)
        self.kids_combo.addItem("Yes — made for kids", 1)
        form.addWidget(QLabel("Made for kids"), 6, 0)
        form.addWidget(self.kids_combo, 6, 1)

        self.disclosure_check = QCheckBox("Disclose synthetic / altered content")
        self.disclosure_check.setChecked(True)
        self.disclosure_check.setToolTip(
            "Tells YouTube the media is synthetic or meaningfully altered. These clips are AI-generated, "
            "so this stays on unless you deliberately turn it off."
        )
        form.addWidget(self.disclosure_check, 6, 2, 1, 2)

        thumbnail_row = QWidget()
        thumbnail_layout = QHBoxLayout(thumbnail_row)
        thumbnail_layout.setContentsMargins(0, 0, 0, 0)
        thumbnail_layout.setSpacing(6)
        self.thumbnail_edit = QLineEdit()
        self.thumbnail_edit.setPlaceholderText("Optional custom thumbnail — JPEG or PNG, max 2 MB")
        self.thumbnail_edit.setReadOnly(True)
        thumbnail_layout.addWidget(self.thumbnail_edit, 1)
        thumbnail_choose = QPushButton("Choose…")
        thumbnail_choose.clicked.connect(self._choose_thumbnail)
        thumbnail_layout.addWidget(thumbnail_choose)
        self.thumbnail_from_clip = QPushButton("From clip")
        self.thumbnail_from_clip.setToolTip("Extract a 1280 px still from the current clip")
        self.thumbnail_from_clip.clicked.connect(self._thumbnail_from_clip)
        thumbnail_layout.addWidget(self.thumbnail_from_clip)
        thumbnail_clear = QPushButton("Clear")
        thumbnail_clear.clicked.connect(self.thumbnail_edit.clear)
        thumbnail_layout.addWidget(thumbnail_clear)
        form.addWidget(QLabel("Thumbnail"), 7, 0)
        form.addWidget(thumbnail_row, 7, 1, 1, 3)

        self.schedule_check = QCheckBox("Schedule")
        self.schedule_check.toggled.connect(self._schedule_toggled)
        self.schedule_edit = QDateTimeEdit()
        self.schedule_edit.setCalendarPopup(True)
        self.schedule_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        start = datetime.now(timezone.utc) + timedelta(days=1)
        self.schedule_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(start.timestamp())))
        self.schedule_edit.setEnabled(False)
        form.addWidget(self.schedule_check, 8, 0)
        form.addWidget(self.schedule_edit, 8, 1, 1, 2)

        outer.addLayout(form)

        self.target_label = QLabel("")
        self.target_label.setObjectName("Subtitle")
        self.target_label.setWordWrap(True)
        self.target_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        frame = QFrame()
        frame.setObjectName("Overlay")
        frame_layout = QVBoxLayout(frame)
        frame_layout.setContentsMargins(10, 8, 10, 8)
        frame_layout.addWidget(self.target_label)
        outer.addWidget(frame)

        actions = QHBoxLayout()
        self.queue_button = QPushButton("Add to queue")
        self.queue_button.setObjectName("Primary")
        self.queue_button.clicked.connect(lambda: self.submit(start=False))
        actions.addWidget(self.queue_button)
        self.upload_button = QPushButton("Upload now")
        self.upload_button.clicked.connect(lambda: self.submit(start=True))
        actions.addWidget(self.upload_button)
        self.preview_button = QPushButton("Preview…")
        self.preview_button.setToolTip("Show exactly what will be sent to YouTube before anything uploads")
        self.preview_button.clicked.connect(self.preview_upload)
        actions.addWidget(self.preview_button)
        actions.addStretch(1)
        self.status_label = QLabel("")
        self.status_label.setObjectName("Meta")
        self.status_label.setWordWrap(True)
        actions.addWidget(self.status_label)
        outer.addLayout(actions)
        outer.addStretch(1)
        return box

    def _build_queue(self) -> QWidget:
        box = QGroupBox("Publishing queue")
        layout = QVBoxLayout(box)
        layout.setSpacing(6)

        self.queue_table = QTableWidget(0, len(QUEUE_COLUMNS))
        self.queue_table.setHorizontalHeaderLabels(list(QUEUE_COLUMNS))
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.queue_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.queue_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.queue_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, len(QUEUE_COLUMNS)):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        layout.addWidget(self.queue_table, 1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setFormat("idle")
        layout.addWidget(self.progress)

        row = QHBoxLayout()
        for label, slot in (
            ("Pause queue", self.pause_queue),
            ("Resume queue", self.resume_queue),
            ("Edit selected…", self.edit_selected),
            ("Cancel selected", self.cancel_selected),
            ("Retry selected", self.retry_selected),
            ("Remove selected", self.remove_selected),
            ("Refresh", self.reload),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            row.addWidget(button)
        row.addStretch(1)
        layout.addLayout(row)

        self.queue_hint = QLabel("")
        self.queue_hint.setObjectName("Meta")
        self.queue_hint.setWordWrap(True)
        layout.addWidget(self.queue_hint)
        return box

    # ------------------------------------------------------------------ data flow
    def reset_layout(self) -> None:
        """Restore the default clips/form and workspace/queue splits."""
        self.layout_group.reset()

    def reload(self) -> None:
        # The window may have switched projects: rebind the queue before touching the DB.
        self.queue.project_id = self.state.project_id or None
        self._reload_channels()
        self._reload_clips()
        self._reload_sources()
        self._refresh_queue()

    def _project_destination(self):
        return db.get_project_destination(self.state.conn, self.state.project_id, "youtube")

    def _destination_defaults(self) -> dict[str, Any]:
        return db.destination_defaults(self._project_destination())

    def _reload_channels(self) -> None:
        # Only accounts explicitly assigned to this project are ever offered: a channel
        # connected for BodySignal is invisible to the Comedy project until assigned there.
        previous = self.channel_combo.currentData()
        self.channel_combo.blockSignals(True)
        self.channel_combo.clear()
        rows = db.project_accounts(self.state.conn, self.state.project_id, "youtube")
        for row in rows:
            label = f"{row['channel_title'] or row['channel_id']}"
            if row["status"] != "connected":
                label += f"  ({row['status']})"
            self.channel_combo.addItem(label, row["id"])
        self.channel_combo.blockSignals(False)
        if rows:
            index = self.channel_combo.findData(previous)
            current = self._project_destination()
            if current and current["account_id"]:
                preferred = self.channel_combo.findData(current["account_id"])
                if preferred >= 0:
                    index = preferred
            self.channel_combo.setCurrentIndex(max(0, index))
            connected = [row for row in rows if row["status"] == "connected"]
            status = f"{len(rows)} account(s)"
            if connected:
                status = f"Connected: {connected[0]['channel_title'] or connected[0]['channel_id']}"
            self.channel_badge.setText(status)
        else:
            self.channel_badge.setText("No YouTube account assigned to this project")
            self.status_label.setText(
                "Assign a channel to this project (Assign… below) — channels connected for other"
                " projects stay hidden here so uploads cannot go to the wrong place."
            )
        self.channel_combo.setEnabled(bool(rows))
        self.queue_button.setEnabled(bool(rows))
        self.upload_button.setEnabled(bool(rows))

    def _reload_clips(self) -> None:
        self.clip_list.blockSignals(True)
        self.clip_list.clear()
        self._clip_cache.clear()
        filt = self.state.filter(review_status=["approved"], publishable=True, limit=None)
        rows = library.query(self.state.conn, filt)
        for row in rows:
            if row["rights_status"] == "do_not_publish":
                continue
            record = dict(row)
            self._clip_cache[row["id"]] = record
            item = QListWidgetItem(f"{library.title_fallback(row)}   ·   {row['filename']}")
            item.setData(Qt.UserRole, row["id"])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            item.setToolTip(
                f"{row['filename']}\n{(row['pattern'] or 'no pattern')} · "
                f"{float(row['duration_s'] or 0):.1f}s · {row['width']}×{row['height']}"
            )
            self.clip_list.addItem(item)
        self.clip_list.blockSignals(False)
        total = library.status_counts(self.state.conn, self.state.project_id or None)
        self.summary.setText(f"{len(rows)} approved clip(s) · {total.get('approved', 0)} approved in total")
        if rows:
            self.clip_list.setCurrentRow(0)
            self._fill_form_from_clip()
        else:
            self.clip_hint.setText(
                "No approved clips yet. Approve clips in the Library (A) to make them publishable."
            )

    def _reload_sources(self) -> None:
        previous = self.source_combo.currentData()
        self.source_combo.blockSignals(True)
        self.source_combo.clear()
        self.source_combo.addItem("Original clip file", None)
        for row in store.render_targets(self.state.conn, self.state.project_id or None):
            name = row["plan_name"] or Path(row["path"]).stem
            label = f"Render: {name} · {Path(row['path']).name}"
            self.source_combo.addItem(label, row["id"])
        self.source_combo.blockSignals(False)
        index = self.source_combo.findData(previous)
        self.source_combo.setCurrentIndex(max(0, index))

    def select_render_source(self, render_id: str) -> bool:
        """Make a specific finished render the upload source.

        Used when the Editor hands over a completed video: publishing the original clip
        instead of the rendered MP4 (missing its outro) is exactly the mistake this avoids.
        """
        if not render_id:
            return False
        self._reload_sources()
        index = self.source_combo.findData(render_id)
        if index < 0:
            return False
        self.source_combo.setCurrentIndex(index)
        self._source_changed()
        return True

    def _filter_clips(self, text: str) -> None:
        needle = text.strip().lower()
        for row in range(self.clip_list.count()):
            item = self.clip_list.item(row)
            item.setHidden(bool(needle) and needle not in item.text().lower())

    def _clip_selection_changed(self, _item: QListWidgetItem) -> None:
        count = len(self.selected_asset_ids())
        self.clip_hint.setText(f"{count} clip(s) selected" if count else "")
        self._refresh_target_label()

    def selected_asset_ids(self) -> list[str]:
        out: list[str] = []
        for index in range(self.clip_list.count()):
            item = self.clip_list.item(index)
            if item.checkState() == Qt.Checked:
                out.append(str(item.data(Qt.UserRole)))
        return out

    def focus_asset(self, asset_id: str) -> None:
        """Jump to a clip coming from the library's Publish button."""
        for index in range(self.clip_list.count()):
            item = self.clip_list.item(index)
            if item.data(Qt.UserRole) == asset_id:
                item.setCheckState(Qt.Checked)
                self.clip_list.setCurrentItem(item)
                self.clip_list.scrollToItem(item)
                self._clip_selection_changed(item)
                return
        self.status_label.setText(
            "That clip is not in the approved list yet — approve it in the Library first."
        )

    def select_all(self) -> None:
        for index in range(self.clip_list.count()):
            item = self.clip_list.item(index)
            if not item.isHidden():
                item.setCheckState(Qt.Checked)
        self._clip_selection_changed(self.clip_list.currentItem())

    def clear_selection(self) -> None:
        for index in range(self.clip_list.count()):
            self.clip_list.item(index).setCheckState(Qt.Unchecked)
        self._clip_selection_changed(self.clip_list.currentItem())

    def _current_clip(self) -> dict[str, Any] | None:
        item = self.clip_list.currentItem()
        if item is None:
            return None
        return self._clip_cache.get(str(item.data(Qt.UserRole)))

    def _fill_form_from_clip(self) -> None:
        row = self._current_clip()
        if row is None or self._suspend_form:
            return
        self._suspend_form = True
        try:
            # A platform override wins, then the viewer-facing public title, then the internal one.
            override = library.platform_text(self.state.conn, str(row.get("id") or "")).get("youtube", {})
            title = override.get("title") or library.publish_title(_Row(row))
            description = (
                override.get("description")
                or row.get("caption")
                or row.get("description")
                or row.get("prompt_text")
                or row.get("teaser")
                or ""
            )
            self.title_edit.setText(str(title)[:100])
            self.desc_edit.setPlainText(str(description)[:5000])
            # Project publishing defaults win over the machine-global settings; the clip's
            # own pattern/guide/chapter/tags are always added.
            defaults = self._destination_defaults()
            base_tags = defaults.get("tags") or []
            if not base_tags:
                base_tags = self.settings.default_tags
            tags = dedupe_tags(
                [
                    *base_tags,
                    *(
                        tag
                        for tag in (row.get("pattern"), row.get("guide"), row.get("chapter"), row.get("series"))
                        if tag
                    ),
                    *library.tags_for(self.state.conn, str(row.get("id") or "")),
                    "shorts",
                ]
            )
            self.tags_edit.setText(", ".join(tags))
            category = str(defaults.get("category") or "") or self.settings.default_category or DEFAULT_CATEGORY
            index = self.category_combo.findData(category)
            if index < 0:
                index = self.category_combo.findData(DEFAULT_CATEGORY)
            if index >= 0:
                self.category_combo.setCurrentIndex(index)
            visibility = str(defaults.get("visibility") or "") or self.settings.default_visibility or "private"
            vis_index = self.visibility_combo.findData(visibility)
            self.visibility_combo.setCurrentIndex(max(0, vis_index))
            # A thumbnail belongs to one video; never carry it over to the next clip.
            self.thumbnail_edit.clear()
        finally:
            self._suspend_form = False
        self._refresh_target_label()

    def _choose_thumbnail(self) -> None:
        path = choose_thumbnail_file(self)
        if path:
            self.thumbnail_edit.setText(path)

    def _thumbnail_from_clip(self) -> None:
        """Grab a still from the current clip so the upload has a real cover image."""
        row = self._current_clip()
        if row is None or self._current_render is not None:
            self.status_label.setText("Pick a clip first (renders keep their own frame).")
            return
        source = Path(str(row.get("path") or ""))
        if not source.is_file():
            self.status_label.setText("That clip file is missing.")
            return
        target = cache_dir() / "publish-thumbnails" / f"{row['id']}.jpg"
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            media.thumbnail(source, target, at_s=0.5, width=1280)
        except Exception as exc:  # noqa: BLE001 - ffmpeg may be unavailable
            self.status_label.setText(f"Could not extract a thumbnail: {exc}")
            return
        finally:
            QApplication.restoreOverrideCursor()
        self.thumbnail_edit.setText(str(target))
        self.status_label.setText(f"Thumbnail taken from {source.name}.")

    def _channel_changed(self) -> None:
        # Remember the project's chosen channel so every window and restart agrees.
        account_id = self.channel_combo.currentData()
        if account_id and self.state.project_id and not self.channel_combo.signalsBlocked():
            try:
                db.set_project_destination(
                    self.state.conn, self.state.project_id, "youtube", account_id=str(account_id)
                )
            except Exception:  # noqa: BLE001 - preference only; the upload still works
                pass
        self._refresh_target_label()

    def _assign_channel(self) -> None:
        """Assign a connected channel to this project. Explicit opt-in per project."""
        from PySide6.QtWidgets import QInputDialog

        pool = db.unassigned_accounts(self.state.conn, "youtube")
        mine = {str(row["id"]) for row in db.project_accounts(self.state.conn, self.state.project_id, "youtube")}
        choices = [row for row in pool if str(row["id"]) not in mine]
        if not choices:
            QMessageBox.information(
                self, "Assign channel",
                "No unassigned channels. Connect a new channel under Settings → YouTube,"
                " then assign it here. Channels already assigned to another project stay there"
                " until you reassign them from the Project Manager.",
            )
            return
        labels = [
            f"{row['channel_title'] or row['channel_id']} ({row['channel_id']})" for row in choices
        ]
        label, accepted = QInputDialog.getItem(
            self, "Assign channel", f"Channel for {self.state.project_name or 'this project'}:", labels, 0, False
        )
        if not accepted:
            return
        try:
            row = choices[labels.index(label)]
        except ValueError:
            return
        db.assign_account(self.state.conn, self.state.project_id, "youtube", str(row["id"]))
        self.state.message(f"Assigned {row['channel_title'] or row['channel_id']} to {self.state.project_name}")
        self.reload()

    def _source_changed(self) -> None:
        render_id = self.source_combo.currentData()
        self._current_render = None
        if render_id:
            row = self.state.conn.execute("SELECT * FROM render WHERE id = ?", (render_id,)).fetchone()
            if row is not None:
                self._current_render = dict(row)
        self._refresh_target_label()

    def _refresh_target_label(self) -> None:
        files = self._target_files()
        channel = self.channel_combo.currentText() or "no channel"
        visibility = self.visibility_combo.currentData() or "private"
        if not files:
            self.target_label.setText("Select a clip to see exactly which file will be uploaded.")
            return
        first = files[0]
        extra = f"  (+{len(files) - 1} more clip(s))" if len(files) > 1 else ""
        warning = "  ⚠ PUBLIC" if visibility == "public" else ""
        note = "\nA render is uploaded once, even if several clips are checked." if self._current_render is not None and len(files) > 1 else ""
        self.target_label.setText(
            f"Upload {Path(first).name} → {channel}  ·  {visibility.upper()}{warning}{extra}\n{first}{note}"
        )

    def _target_files(self) -> list[Path]:
        if self._current_render is not None:
            return [Path(self._current_render["path"])]
        out: list[Path] = []
        for asset_id in self.selected_asset_ids() or (
            [str(self.clip_list.currentItem().data(Qt.UserRole))] if self.clip_list.currentItem() else []
        ):
            row = self._clip_cache.get(asset_id)
            if row:
                out.append(Path(row["path"]))
        return out

    # ------------------------------------------------------------------ submission
    def build_metadata(self, row: dict[str, Any] | None = None) -> UploadMetadata:
        visibility = self.visibility_combo.currentData() or "private"
        publish_at = ""
        if self.schedule_check.isChecked():
            local = self.schedule_edit.dateTime().toPython()
            if local.tzinfo is None:
                local = local.replace(tzinfo=datetime.now().astimezone().tzinfo)
            publish_at = local.astimezone(timezone.utc).isoformat(timespec="seconds")
        tags = dedupe_tags([tag.strip() for tag in self.tags_edit.text().split(",")])
        return UploadMetadata(
            title=self.title_edit.text().strip(),
            description=self.desc_edit.toPlainText().strip(),
            tags=tags,
            category_id=str(self.category_combo.currentData() or DEFAULT_CATEGORY),
            visibility=str(visibility),
            made_for_kids=bool(self.kids_combo.currentData()),
            synthetic_disclosure=self.disclosure_check.isChecked(),
            publish_at=publish_at,
            thumbnail_path=self.thumbnail_edit.text().strip(),
        )

    def preview_upload(self) -> UploadPreviewDialog | None:
        """Show the exact upload payload without queueing anything."""
        files = self._target_files()
        if not files:
            self.status_label.setText("Select a clip to preview the upload.")
            return None
        metadata = self.build_metadata()
        problems = metadata.validate()
        if problems:
            self.status_label.setText(" ".join(problems))
            return None
        if not self.channel_combo.currentData():
            self.status_label.setText("Connect a YouTube account in Settings first.")
            return None
        dialog = UploadPreviewDialog(
            files=files,
            channel=self.channel_combo.currentText(),
            metadata=metadata,
            parent=self,
        )
        dialog.exec()
        return dialog

    def submit(self, *, start: bool = False) -> list[str]:
        """Create publishing jobs for the checked clips; returns the new job ids."""
        asset_ids = self.selected_asset_ids()
        if not asset_ids:
            self.status_label.setText("Check at least one clip first.")
            return []
        if self._current_render is not None:
            # A render is one finished video, so it is uploaded once even if several clips that
            # feed it are checked.
            asset_ids = asset_ids[:1]
        if not self.channel_combo.currentData():
            self.status_label.setText("Connect a YouTube account in Settings first.")
            return []
        account = store.account(self.state.conn, str(self.channel_combo.currentData()))
        if account is None:
            self.status_label.setText("That account no longer exists; reconnect it.")
            return []
        # Defense in depth: the combo only lists this project's accounts, but a project
        # switch between form fill and submit must never send bytes to the wrong channel.
        assigned = {str(row["id"]) for row in db.project_accounts(
            self.state.conn, self.state.project_id, "youtube")}
        if str(account["id"]) not in assigned:
            self.status_label.setText(
                "That channel is not assigned to this project. Assign it first — uploads stay"
                " inside the project's own destination."
            )
            return []
        metadata = self.build_metadata()
        problems = metadata.validate()
        if problems:
            self.status_label.setText(" ".join(problems))
            return []
        if metadata.visibility == "public" and not self._confirm_public(len(asset_ids)):
            self.status_label.setText("Public upload canceled.")
            return []
        if len(asset_ids) > 1 and not self._confirm_bulk(len(asset_ids), start=start):
            self.status_label.setText("Bulk upload canceled.")
            return []

        duplicates = [
            store.duplicate_warning(self.state.conn, asset_id, account["channel_id"]) for asset_id in asset_ids
        ]
        duplicates = [warning for warning in duplicates if warning]
        if duplicates and not self._confirm_duplicates(duplicates):
            self.status_label.setText("Upload canceled.")
            return []

        created: list[str] = []
        errors: list[str] = []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for asset_id in asset_ids:
                row = self._clip_cache.get(asset_id) or {}
                try:
                    if self._current_render is not None:
                        target = store.validate_target(
                            self._current_render["path"],
                            kind="render",
                            asset_id=asset_id,
                            render_id=self._current_render["id"],
                        )
                    else:
                        target = store.validate_target(
                            row.get("path", ""), kind="original", asset_id=asset_id
                        )
                    job = store.create_job(
                        self.state.conn,
                        provider="youtube",
                        account=account,
                        target=target,
                        metadata=metadata,
                        asset_id=asset_id,
                    )
                    created.append(job["id"])
                except Exception as exc:  # noqa: BLE001 - surfaced in the status line
                    errors.append(f"{row.get('filename', asset_id)}: {exc}")
        finally:
            QApplication.restoreOverrideCursor()

        if created:
            if not start:
                self.queue.enqueue(created)
            else:
                self.queue.ensure_started()
            self.status_label.setText(f"{len(created)} job(s) added to the queue.")
            self._refresh_queue()
            self.library_changed.emit()
        if errors:
            self.status_label.setText(" ".join(errors)[:400])
            QMessageBox.warning(self, "Some clips were skipped", "\n".join(errors)[:2000])
        return created

    def _confirm_public(self, count: int) -> bool:
        answer = QMessageBox.question(
            self,
            "Upload publicly?",
            f"{count} clip(s) will be PUBLIC on YouTube immediately after processing.\n\n"
            "Public uploads are visible to everyone. Upload as private or unlisted instead?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def _confirm_bulk(self, count: int, *, start: bool) -> bool:
        action = "Upload" if start else "Queue"
        answer = QMessageBox.question(
            self,
            f"{action} {count} clips?",
            f"{action} the same title, description and privacy for {count} clips into "
            f"{self.channel_combo.currentText() or 'the selected channel'}?\n\n"
            "Each clip can still be adjusted afterwards with “Edit selected”.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def _confirm_duplicates(self, warnings: list[str]) -> bool:
        answer = QMessageBox.question(
            self,
            "Already uploaded",
            "\n".join(warnings[:4]) + "\n\nUpload them again anyway?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    # ------------------------------------------------------------------ queue view
    def _refresh_queue(self) -> None:
        rows = store.jobs(self.state.conn, limit=200, project_id=self.state.project_id or None)
        self.queue_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            values = (
                row["title"] or Path(row["source_path"]).name,
                row["channel_title"] or row["channel_id"] or "—",
                Path(row["source_path"]).name,
                row["visibility"],
                _status_text(row),
                _progress_text(row),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setData(Qt.UserRole, row["id"])
                if column == 0:
                    tip = f"{row['source_path']}\n{row['error_message'] or ''}"
                    if row["thumbnail_path"]:
                        thumb = f"custom thumbnail: {Path(row['thumbnail_path']).name}"
                        if row["thumbnail_status"] == "failed":
                            thumb += " — rejected by YouTube"
                        elif row["thumbnail_status"] == "set":
                            thumb += " (applied)"
                        tip += "\n" + thumb
                    item.setToolTip(tip)
                self.queue_table.setItem(index, column, item)
            if row["status"] in ("failed", "unverified", "needs_auth", "blocked_quota"):
                for column in range(len(QUEUE_COLUMNS)):
                    cell = self.queue_table.item(index, column)
                    if cell is not None:
                        cell.setForeground(Qt.red)
        summary = store.QueueSummary.from_rows(rows)
        self.queue_hint.setText(summary.describe() + f" · {len(rows)} job(s) in history")
        active = self.queue.current_job_id
        if not active:
            self.progress.setValue(0)
            self.progress.setFormat("idle")

    def _selected_job_id(self) -> str:
        rows = self.queue_table.selectionModel().selectedRows() if self.queue_table.selectionModel() else []
        if rows:
            item = self.queue_table.item(rows[0].row(), 0)
            if item is not None:
                return str(item.data(Qt.UserRole))
        return ""

    EDITABLE_STATUSES = ("pending", "failed", "blocked_quota", "needs_auth", "unverified", "canceled")

    def edit_selected(self) -> bool:
        """Open the per-video metadata editor for the selected queue row."""
        job_id = self._selected_job_id()
        if not job_id:
            self.status_label.setText("Select a queued upload to edit.")
            return False
        row = store.job(self.state.conn, job_id)
        if row is None:
            return False
        if row["status"] not in self.EDITABLE_STATUSES:
            self.status_label.setText(
                f"{str(row['status']).replace('_', ' ')} uploads cannot be edited; cancel or wait for it to finish."
            )
            return False
        dialog = JobEditDialog(row, self)
        if row["status"] != "pending":
            dialog.setWindowTitle(f"Edit upload ({str(row['status']).replace('_', ' ')}) — retry after saving")
        if dialog.exec() != QDialog.Accepted:
            return False
        return self.apply_job_edits(job_id, dialog.metadata())

    def apply_job_edits(self, job_id: str, metadata: UploadMetadata) -> bool:
        """Persist per-job metadata (used by the dialog and by tests)."""
        row = store.job(self.state.conn, job_id)
        if row is None:
            return False
        if row["status"] not in self.EDITABLE_STATUSES:
            self.status_label.setText(f"Cannot edit a {row['status']} upload.")
            return False
        problems = metadata.validate()
        if problems:
            self.status_label.setText(" ".join(problems))
            return False
        if metadata.visibility == "public" and not self._confirm_public(1):
            self.status_label.setText("Keeping the previous visibility.")
            return False
        store.update_job(
            self.state.conn,
            job_id,
            title=metadata.title,
            description=metadata.description,
            tags=metadata.tags,
            category_id=metadata.category_id,
            visibility=metadata.visibility,
            made_for_kids=1 if metadata.made_for_kids else 0,
            synthetic_disclosure=1 if metadata.synthetic_disclosure else 0,
            thumbnail_path=metadata.thumbnail_path,
        )
        store.record_event(self.state.conn, job_id, "job.edited", metadata.title[:120])
        self.status_label.setText(f"Updated details for {Path(row['source_path']).name}.")
        self._refresh_queue()
        self.library_changed.emit()
        return True

    def pause_queue(self) -> None:
        self.queue.pause()
        self.queue_hint.setText("Queue paused — finish or cancel the active upload, then resume.")

    def resume_queue(self) -> None:
        self.queue.resume()
        self._refresh_queue()

    def cancel_selected(self) -> None:
        job_id = self._selected_job_id()
        if job_id:
            self.queue.cancel(job_id)
            self._refresh_queue()

    def retry_selected(self) -> None:
        job_id = self._selected_job_id()
        if not job_id:
            return
        try:
            self.queue.retry(job_id)
        except Exception as exc:  # noqa: BLE001 - permanent failure guard
            QMessageBox.information(self, "Cannot retry", str(exc))
        self._refresh_queue()

    def remove_selected(self) -> None:
        job_id = self._selected_job_id()
        if not job_id:
            return
        row = store.job(self.state.conn, job_id)
        if row is not None and row["status"] == "uploading":
            QMessageBox.information(self, "Still uploading", "Cancel the upload before removing it.")
            return
        self.queue.remove(job_id)
        self._refresh_queue()

    # ------------------------------------------------------------------ queue callbacks
    def _job_changed(self, job_id: str) -> None:
        self._refresh_queue()
        self.library_changed.emit()

    def _progress_changed(self, job_id: str, update: object) -> None:
        if not isinstance(update, UploadProgress):
            return
        self.progress.setValue(int(update.fraction * 1000))
        self.progress.setFormat(update.describe())
        self.status_label.setText(update.describe())
        row = self._find_queue_row(job_id)
        if row is not None:
            self.queue_table.setItem(row, 5, QTableWidgetItem(update.describe()))

    def _log_line(self, message: str) -> None:
        self.queue_hint.setText(message)

    def _find_queue_row(self, job_id: str) -> int | None:
        for row in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row, 0)
            if item is not None and item.data(Qt.UserRole) == job_id:
                return row
        return None

    def _schedule_toggled(self, checked: bool) -> None:
        self.schedule_edit.setEnabled(checked)
        if checked and self.visibility_combo.currentData() != "private":
            # YouTube rejects publishAt unless the video is private until it goes live.
            self.visibility_combo.setCurrentIndex(self.visibility_combo.findData("private"))
            self.status_label.setText("Scheduled uploads must stay private until the scheduled time.")

    def open_zernio(self) -> None:
        """Send the current clip or render to the other platforms through Zernio."""
        from .zernio_dialog import ZernioDialog

        files = self._target_files()
        preset = str(files[0]) if files else ""
        row = self._current_clip()
        asset_id = str(row["id"]) if row else ""
        title = self.title_edit.text().strip() or (library.title_fallback(_Row(row)) if row else "")
        caption = self.desc_edit.toPlainText().strip()
        dialog = ZernioDialog(
            self.state,
            self,
            preset_file=preset,
            preset_asset_id=asset_id,
            preset_title=title,
            preset_caption=caption,
        )
        dialog.exec()

    def shutdown(self) -> None:
        self.queue.stop(wait=False)


class _Row(dict):
    """dict with attribute access so ``library.title_fallback`` works on cached rows."""

    def __getattr__(self, item: str) -> Any:
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc


def _status_text(row: Any) -> str:
    status = str(row["status"]).replace("_", " ")
    detail = str(row["processing_status"] or "")
    if status == "published" and row["thumbnail_status"] == "failed":
        return f"published · thumbnail rejected"
    if status == "published" and detail:
        return f"published · {detail}"
    if status in ("failed", "needs auth", "blocked quota", "unverified") and row["error_message"]:
        return f"{status} · {str(row['error_message'])[:60]}"
    return status


def _progress_text(row: Any) -> str:
    fraction = float(row["progress"] or 0)
    if fraction <= 0:
        return "—"
    sent = int(row["bytes_sent"] or 0)
    total = int(row["bytes_total"] or 0)
    if total:
        return f"{fraction * 100:.0f}% · {format_bytes(sent)} / {format_bytes(total)}"
    return f"{fraction * 100:.0f}%"
