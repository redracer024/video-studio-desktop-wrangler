"""Library page: filterable clip grid plus an inline metadata/review editor."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import library
from ..publish import store as publish_store
from . import theme
from .fields import CharCounter
from .model import ASSET_ROLE, ClipDelegate, ThumbnailLoader, AssetListModel
from .layout import SplitterWorkspace
from .state import AppState


class ManualLinkDialog(QDialog):
    """Pick a prompt record to associate with a clip manually."""

    def __init__(self, state: AppState, asset_row: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Link clip to prompt")
        self.state = state
        self.chosen: str | None = None
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Clip: {asset_row.get('filename')}"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search prompt text, bracketed id or task id…")
        layout.addWidget(self.search)
        self.results = QListWidget()
        layout.addWidget(self.results, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.search.textChanged.connect(self.refresh)
        self.refresh(self.search.text())

    def refresh(self, text: str) -> None:
        self.results.clear()
        rows = library.search_prompts(self.state.conn, text or "", limit=200) if text else []
        if not text and self.state.project_id:
            batch_id = None
            for row in self.state.conn.execute(
                "SELECT id FROM source_batch ORDER BY label LIMIT 1"
            ):
                batch_id = row["id"]
            if batch_id:
                rows = library.prompts_for_batch(self.state.conn, batch_id)
        for row in rows:
            label = f"#{row['prompt_number']}  {row['bracketed_id'] or '-'}  {(row['title'] or row['prompt_text'])[:70]}"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, row["id"])
            self.results.addItem(item)
        if self.results.count():
            self.results.setCurrentRow(0)

    def accept(self) -> None:  # noqa: D102
        item = self.results.currentItem()
        self.chosen = item.data(Qt.UserRole) if item else None
        super().accept()


class LibraryPage(QWidget):
    open_viewer = Signal(str)
    add_to_assembly = Signal(str)
    publish_requested = Signal(str)
    r2_requested = Signal(str)

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.loader = ThumbnailLoader(self)
        self.model = AssetListModel(self)
        self.current_id: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 12)
        layout.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Library")
        title.setObjectName("Title")
        header.addWidget(title)
        self.summary = QLabel("")
        self.summary.setObjectName("Subtitle")
        header.addWidget(self.summary)
        header.addStretch(1)
        self.conflict_label = QLabel("")
        self.conflict_label.setObjectName("Badge")
        header.addWidget(self.conflict_label)
        layout.addLayout(header)

        layout.addLayout(self._build_filters())
        layout.addLayout(self._build_view_toolbar())

        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("LibrarySplitter")
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_grid())
        splitter.addWidget(self._build_details())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([880, 430])
        splitter.widget(0).setMinimumWidth(320)
        splitter.widget(1).setMinimumWidth(300)
        layout.addWidget(splitter, 1)
        self.splitter = splitter
        self.layout_group = SplitterWorkspace(
            self, state, "library", {"main": splitter}, defaults={"main": [880, 430]}
        )

        self.loader.ready.connect(self._thumbnail_ready)
        self.state.hub.project_changed.connect(lambda _pid: self.reload(reset_view=True))
        self.state.hub.library_changed.connect(self.reload)

        for keys, slot in (
            ("A", lambda: self._set_status("approved")),
            ("R", lambda: self._set_status("rejected")),
            ("N", lambda: self._set_status("needs_review")),
            ("F", self._toggle_favorite),
            ("Ctrl+E", self._add_selected_to_assembly),
            ("Ctrl+Shift+A", self.select_all_visible),
        ):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

    # ------------------------------------------------------------------ widgets
    def _build_filters(self) -> QVBoxLayout:
        # Two rows instead of one: the filter bar then fits a 1366 px window without a horizontal
        # scrollbar, which used to push the metadata panel off the right edge.
        stack = QVBoxLayout()
        stack.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search title, prompt, filename, task id…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._debounced_reload)
        row.addWidget(self.search, 2)

        self.status_combo = QComboBox()
        self.status_combo.addItem("All statuses", None)
        for status in library.REVIEW_STATUSES:
            self.status_combo.addItem(status.replace("_", " "), status)
        self.status_combo.currentIndexChanged.connect(self.reload)
        row.addWidget(self.status_combo)

        self.guide_combo = QComboBox()
        self.guide_combo.currentIndexChanged.connect(self.reload)
        row.addWidget(self.guide_combo)

        self.pattern_combo = QComboBox()
        self.pattern_combo.currentIndexChanged.connect(self.reload)
        row.addWidget(self.pattern_combo)

        self.sort_combo = QComboBox()
        for label, key in (
            ("Newest first", "newest"),
            ("Oldest first", "oldest"),
            ("Title A–Z", "title"),
            ("Longest first", "duration"),
            ("Shortest first", "duration_short"),
            ("Largest file", "size"),
            ("Smallest file", "smallest"),
            ("Status", "status"),
            ("By pattern", "pattern"),
            ("By batch", "batch"),
            ("By prompt", "prompt"),
            ("Shuffle (seeded)", "random_seeded"),
        ):
            self.sort_combo.addItem(label, key)
        self.sort_combo.currentIndexChanged.connect(self.reload)
        row.addWidget(self.sort_combo)
        stack.addLayout(row)

        toggles = QHBoxLayout()
        toggles.setSpacing(8)
        self.batch_combo = QComboBox()
        self.batch_combo.currentIndexChanged.connect(self.reload)
        toggles.addWidget(self.batch_combo)

        self.favorites_only = QCheckBox("★ only")
        self.favorites_only.toggled.connect(self.reload)
        toggles.addWidget(self.favorites_only)

        self.unmatched_only = QCheckBox("Unmatched")
        self.unmatched_only.setToolTip("Clips that could not be tied to an export prompt")
        self.unmatched_only.toggled.connect(self.reload)
        toggles.addWidget(self.unmatched_only)

        self.missing_metadata = QCheckBox("Missing metadata")
        self.missing_metadata.setToolTip("No title, teaser, description or pattern yet")
        self.missing_metadata.toggled.connect(self.reload)
        toggles.addWidget(self.missing_metadata)

        self.recent_only = QCheckBox("Recent")
        self.recent_only.setToolTip("Imported in the last 7 days")
        self.recent_only.toggled.connect(self.reload)
        toggles.addWidget(self.recent_only)
        toggles.addStretch(1)
        stack.addLayout(toggles)
        return stack

    def _build_view_toolbar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)

        self.select_all_button = QPushButton("Select all visible")
        self.select_all_button.setToolTip("Select every clip currently listed (Ctrl+Shift+A)")
        self.select_all_button.clicked.connect(self.select_all_visible)
        row.addWidget(self.select_all_button)

        self.bulk_approve = QPushButton("Approve selected")
        self.bulk_approve.clicked.connect(lambda: self._set_status("approved"))
        row.addWidget(self.bulk_approve)
        self.bulk_reject = QPushButton("Reject selected")
        self.bulk_reject.clicked.connect(lambda: self._set_status("rejected"))
        row.addWidget(self.bulk_reject)
        self.bulk_tag = QPushButton("Tags…")
        self.bulk_tag.setToolTip("Set tags for every selected clip")
        self.bulk_tag.clicked.connect(self._bulk_tags)
        row.addWidget(self.bulk_tag)
        self.bulk_pattern = QPushButton("Pattern…")
        self.bulk_pattern.clicked.connect(self._bulk_pattern)
        row.addWidget(self.bulk_pattern)
        self.bulk_title = QPushButton("Title prefix…")
        self.bulk_title.setToolTip("Prefix the public title of every selected clip")
        self.bulk_title.clicked.connect(self._bulk_title_prefix)
        row.addWidget(self.bulk_title)

        row.addStretch(1)
        self.selection_label = QLabel("")
        self.selection_label.setObjectName("Meta")
        row.addWidget(self.selection_label)

        self.view_mode_combo = QComboBox()
        self.view_mode_combo.addItem("Grid", "grid")
        self.view_mode_combo.addItem("List", "list")
        self.view_mode_combo.setToolTip("Grid cards or a dense list")
        self.view_mode_combo.currentIndexChanged.connect(self._view_mode_changed)
        row.addWidget(self.view_mode_combo)

        row.addWidget(QLabel("Thumbnail"))
        from PySide6.QtWidgets import QSlider  # local import keeps the module header short

        self.thumb_slider = QSlider(Qt.Horizontal)
        self.thumb_slider.setRange(120, 320)
        self.thumb_slider.setValue(212)
        self.thumb_slider.setFixedWidth(140)
        self.thumb_slider.setToolTip("Thumbnail size")
        self.thumb_slider.valueChanged.connect(self._thumb_size_changed)
        row.addWidget(self.thumb_slider)
        return row

    def _build_grid(self) -> QWidget:
        container = QWidget()
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        self.view = QListView()
        self.view.setModel(self.model)
        self.delegate = ClipDelegate(self.loader, self.view)
        self.view.setItemDelegate(self.delegate)
        self.view.setViewMode(QListView.IconMode)
        self.view.setResizeMode(QListView.Adjust)
        self.view.setSpacing(4)
        self.view.setUniformItemSizes(True)
        self.view.setSelectionMode(QListView.ExtendedSelection)
        self.view.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.view.doubleClicked.connect(lambda idx: self._open_viewer(idx.data(Qt.UserRole + 2)))
        self.view.selectionModel().currentChanged.connect(self._selection_changed)
        self.view.selectionModel().selectionChanged.connect(lambda *_a: self._update_selection_label())
        box.addWidget(self.view, 1)

        actions = QHBoxLayout()
        for label, slot in (
            ("Open in viewer", lambda: self._open_viewer(self.current_id)),
            ("→ Assembly", self._add_selected_to_assembly),
            ("Approve", lambda: self._set_status("approved")),
            ("Reject", lambda: self._set_status("rejected")),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            actions.addWidget(button)
        actions.addStretch(1)
        self.reveal_button = QPushButton("Reveal file")
        self.reveal_button.clicked.connect(self._reveal_file)
        actions.addWidget(self.reveal_button)
        box.addLayout(actions)
        return container

    def _build_details(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setObjectName("DetailsPanel")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        panel = QWidget()
        form = QVBoxLayout(panel)
        form.setContentsMargins(12, 4, 4, 4)
        form.setSpacing(8)

        self.detail_title = QLabel("Select a clip")
        self.detail_title.setObjectName("Title")
        self.detail_title.setWordWrap(True)
        form.addWidget(self.detail_title)
        self.detail_meta = QLabel("")
        self.detail_meta.setObjectName("Meta")
        self.detail_meta.setWordWrap(True)
        form.addWidget(self.detail_meta)

        self.preview = QLabel()
        self.preview.setFixedHeight(150)
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("background:#0d0e13; border-radius:8px;")
        form.addWidget(self.preview)

        meta_grid = QGridLayout()
        meta_grid.setHorizontalSpacing(8)
        meta_grid.setVerticalSpacing(6)
        meta_grid.setColumnStretch(1, 1)

        def caption(text: str, tooltip: str = "") -> QLabel:
            label = QLabel(text)
            label.setObjectName("Meta")
            if tooltip:
                label.setToolTip(tooltip)
            return label

        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Internal working title")
        self.title_edit.setToolTip("Internal label for the catalogue; not shown to viewers")
        meta_grid.addWidget(caption("Internal", "Internal working title (not shown to viewers)"), 0, 0)
        meta_grid.addWidget(self.title_edit, 0, 1)

        public_row = QWidget()
        public_layout = QHBoxLayout(public_row)
        public_layout.setContentsMargins(0, 0, 0, 0)
        public_layout.setSpacing(6)
        self.public_title_edit = QLineEdit()
        self.public_title_edit.setPlaceholderText("Viewer-facing title (defaults to the internal title)")
        self.public_title_edit.setToolTip("Published title. Keep it under 100 characters for YouTube.")
        self.public_counter = CharCounter(library.PLATFORM_TEXT_LIMITS["youtube"]["title"])
        self.public_title_edit.textChanged.connect(self.public_counter.set_text)
        public_layout.addWidget(self.public_title_edit, 1)
        public_layout.addWidget(self.public_counter)
        meta_grid.addWidget(caption("Public", "Viewer-facing title; defaults to the internal one"), 1, 0)
        meta_grid.addWidget(public_row, 1, 1)

        self.teaser_edit = QLineEdit()
        self.teaser_edit.setPlaceholderText("Short teaser for the video overlay")
        meta_grid.addWidget(caption("Teaser"), 2, 0)
        meta_grid.addWidget(self.teaser_edit, 2, 1)

        self.desc_edit = QPlainTextEdit()
        self.desc_edit.setPlaceholderText("Full description, scrolls independently when expanded")
        self.desc_edit.setFixedHeight(84)
        self.desc_edit.setToolTip("Long description shown in the viewer and used as the publishing text")
        meta_grid.addWidget(caption("Description"), 3, 0)
        meta_grid.addWidget(self.desc_edit, 3, 1)

        self.pattern_edit = QLineEdit()
        self.pattern_edit.setPlaceholderText("Behavioral pattern (e.g. Boundary Less One)")
        meta_grid.addWidget(caption("Pattern"), 4, 0)
        meta_grid.addWidget(self.pattern_edit, 4, 1)

        self.series_edit = QLineEdit()
        self.series_edit.setPlaceholderText("Series or event this clip belongs to")
        meta_grid.addWidget(caption("Series", "Series or event this clip belongs to"), 5, 0)
        meta_grid.addWidget(self.series_edit, 5, 1)

        self.chapter_edit = QLineEdit()
        self.chapter_edit.setPlaceholderText("Chapter label")
        meta_grid.addWidget(caption("Chapter"), 6, 0)
        meta_grid.addWidget(self.chapter_edit, 6, 1)

        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText("comma, separated, tags")
        self.tags_edit.setToolTip("Free-form tags stored in the catalogue and offered when publishing")
        meta_grid.addWidget(caption("Tags"), 7, 0)
        meta_grid.addWidget(self.tags_edit, 7, 1)

        caption_row = QWidget()
        caption_layout = QHBoxLayout(caption_row)
        caption_layout.setContentsMargins(0, 0, 0, 0)
        caption_layout.setSpacing(6)
        self.caption_edit = QPlainTextEdit()
        self.caption_edit.setPlaceholderText("Publishing caption / blurb used as the default description")
        self.caption_edit.setFixedHeight(64)
        self.caption_counter = CharCounter(library.PLATFORM_TEXT_LIMITS["tiktok"]["description"])
        self.caption_edit.textChanged.connect(lambda: self.caption_counter.set_text(self.caption_edit.toPlainText()))
        caption_layout.addWidget(self.caption_edit, 1)
        caption_layout.addWidget(self.caption_counter)
        meta_grid.addWidget(caption("Caption"), 8, 0)
        meta_grid.addWidget(caption_row, 8, 1)

        self.notes_edit = QLineEdit()
        self.notes_edit.setPlaceholderText("Private review notes")
        meta_grid.addWidget(caption("Notes"), 9, 0)
        meta_grid.addWidget(self.notes_edit, 9, 1)
        form.addLayout(meta_grid)

        row = QHBoxLayout()
        self.favorite_box = QCheckBox("Favorite")
        self.publishable_box = QCheckBox("Publishable")
        row.addWidget(self.favorite_box)
        row.addWidget(self.publishable_box)
        row.addStretch(1)
        form.addLayout(row)

        # Two short rows instead of one long one: a single row forced the whole details panel to
        # be wider than its pane, which put the metadata fields behind a horizontal scrollbar.
        buttons = QHBoxLayout()
        save = QPushButton("Save")
        save.setObjectName("Primary")
        save.setToolTip("Save these fields for the selected clip or for every selected clip")
        save.clicked.connect(self._save_details)
        buttons.addWidget(save)
        for label, status in (("Approve", "approved"), ("Reject", "rejected")):
            button = QPushButton(label)
            button.clicked.connect(lambda _=False, s=status: self._set_status(s))
            buttons.addWidget(button)
        buttons.addStretch(1)
        form.addLayout(buttons)
        review = QHBoxLayout()
        needs_review = QPushButton("Needs review")
        needs_review.clicked.connect(lambda _=False: self._set_status("needs_review"))
        review.addWidget(needs_review)
        review.addStretch(1)
        form.addLayout(review)

        link_row = QHBoxLayout()
        link = QPushButton("Link to prompt…")
        link.clicked.connect(self._manual_link)
        link_row.addWidget(link)
        reveal = QPushButton("Reveal source")
        reveal.clicked.connect(self._reveal_file)
        link_row.addWidget(reveal)
        form.addLayout(link_row)

        self.provenance = QLabel("")
        self.provenance.setObjectName("Meta")
        self.provenance.setWordWrap(True)
        self.provenance.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addWidget(self.provenance)

        self.prompt_view = QPlainTextEdit()
        self.prompt_view.setReadOnly(True)
        self.prompt_view.setFixedHeight(120)
        self.prompt_view.setPlaceholderText("Original prompt text appears here")
        form.addWidget(self.prompt_view)

        self.platform_group = QGroupBox("Platform text")
        platform_layout = QGridLayout(self.platform_group)
        platform_layout.setHorizontalSpacing(8)
        platform_layout.setVerticalSpacing(6)
        platform_layout.setColumnStretch(1, 1)
        platform_layout.addWidget(QLabel("Platform"), 0, 0)
        self.platform_combo = QComboBox()
        for platform in library.PLATFORMS:
            self.platform_combo.addItem(platform.title(), platform)
        self.platform_combo.setToolTip("Per-platform title and description overrides")
        self.platform_combo.currentIndexChanged.connect(self._load_platform_text)
        platform_layout.addWidget(self.platform_combo, 0, 1)

        platform_layout.addWidget(QLabel("Title"), 1, 0)
        self.platform_title = QLineEdit()
        self.platform_title.setPlaceholderText("Defaults to the public title")
        self.platform_title_counter = CharCounter(library.PLATFORM_TEXT_LIMITS["youtube"]["title"])
        self.platform_title.textChanged.connect(self.platform_title_counter.set_text)
        title_row = QWidget()
        title_layout = QHBoxLayout(title_row)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(6)
        title_layout.addWidget(self.platform_title, 1)
        title_layout.addWidget(self.platform_title_counter)
        platform_layout.addWidget(title_row, 1, 1)

        platform_layout.addWidget(QLabel("Description"), 2, 0)
        self.platform_desc = QPlainTextEdit()
        self.platform_desc.setPlaceholderText("Defaults to the caption and description")
        self.platform_desc.setFixedHeight(74)
        self.platform_desc_counter = CharCounter(library.PLATFORM_TEXT_LIMITS["youtube"]["description"])
        self.platform_desc.textChanged.connect(lambda: self.platform_desc_counter.set_text(self.platform_desc.toPlainText()))
        platform_layout.addWidget(self.platform_desc, 2, 1)
        platform_layout.addWidget(self.platform_desc_counter, 3, 1)
        self.platform_save = QPushButton("Save platform text")
        self.platform_save.clicked.connect(self._save_platform_text)
        platform_layout.addWidget(self.platform_save, 4, 1)
        self.platform_status = QLabel("")
        self.platform_status.setObjectName("Meta")
        self.platform_status.setWordWrap(True)
        platform_layout.addWidget(self.platform_status, 5, 0, 1, 2)
        form.addWidget(self.platform_group)

        self.publish_group = QGroupBox("YouTube")
        publish_layout = QVBoxLayout(self.publish_group)
        publish_layout.setContentsMargins(6, 6, 6, 6)
        self.publish_list = QListWidget()
        self.publish_list.setMaximumHeight(104)
        self.publish_list.setToolTip("Every upload of this clip, including uploads of renders that contain it")
        publish_layout.addWidget(self.publish_list)
        publish_buttons = QHBoxLayout()
        self.open_youtube_button = QPushButton("Open on YouTube")
        self.open_youtube_button.clicked.connect(self.open_youtube)
        publish_buttons.addWidget(self.open_youtube_button)
        self.copy_url_button = QPushButton("Copy URL")
        self.copy_url_button.setToolTip("Copy the YouTube URL of the selected upload")
        self.copy_url_button.clicked.connect(self.copy_youtube_url)
        publish_buttons.addWidget(self.copy_url_button)
        publish_buttons.addStretch(1)
        publish_layout.addLayout(publish_buttons)
        self.publish_button = QPushButton("Publish…")
        self.publish_button.setToolTip("Open the Publish page with this clip selected")
        self.publish_button.clicked.connect(self._request_publish)
        publish_layout.addWidget(self.publish_button)
        self.publish_hint = QLabel("")
        self.publish_hint.setObjectName("Meta")
        self.publish_hint.setWordWrap(True)
        publish_layout.addWidget(self.publish_hint)
        form.addWidget(self.publish_group)
        form.addStretch(1)

        scroll.setWidget(panel)
        # The form needs ~371 px: without a floor the splitter can shrink this pane until the
        # metadata fields get their own horizontal scrollbar and the counters go off-screen.
        scroll.setMinimumWidth(368)
        return scroll

    # ------------------------------------------------------------------ data flow
    def _debounced_reload(self) -> None:
        self.reload()

    def reset_layout(self) -> None:
        """Restore the default catalog/detail split."""
        self.layout_group.reset()

    def reload(self, reset_view: bool = False, keep_id: str | None = None) -> None:
        self._refresh_combos()
        filt = self.state.filter(
            search=self.search.text() or None,
            review_status=[self.status_combo.currentData()] if self.status_combo.currentData() else None,
            batch_id=self.batch_combo.currentData(),
            pattern=self.pattern_combo.currentData(),
            guide=self.guide_combo.currentData(),
            sort=self.sort_combo.currentData() or "newest",
            seed=11,
            favorite=True if self.favorites_only.isChecked() else None,
            unmatched_only=self.unmatched_only.isChecked(),
            missing_metadata=self.missing_metadata.isChecked(),
            imported_since=(
                (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
                if self.recent_only.isChecked()
                else None
            ),
            limit=None,
        )
        self.state.current_filter = filt
        rows = library.query(self.state.conn, filt)
        self.model.set_rows(rows)
        self.summary.setText(f"{len(rows)} clip(s)")
        counts = library.status_counts(self.state.conn, self.state.project_id or None)
        open_conflicts = library.conflicts(self.state.conn)
        self.conflict_label.setText(
            f"{sum(counts.values())} clips · {counts.get('approved', 0)} approved · {len(open_conflicts)} conflicts"
        )
        if reset_view:
            self.detail_title.setText("Select a clip")
        if keep_id:
            position = self.model.index_of(keep_id)
            if position >= 0:
                index = self.model.index(position, 0)
                self.view.setCurrentIndex(index)
                self.view.scrollTo(index)
                return
        if rows and self.view.currentIndex().row() < 0:
            self.view.setCurrentIndex(self.model.index(0, 0))

    def _refresh_combos(self) -> None:
        project_id = self.state.project_id or None
        current_batch = self.batch_combo.currentData()
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        self.batch_combo.addItem("All batches", None)
        for row in library.batches(self.state.conn, project_id):
            self.batch_combo.addItem(f"{row['label'][:38]} ({row['asset_count']})", row["id"])
        index = self.batch_combo.findData(current_batch)
        self.batch_combo.setCurrentIndex(max(0, index))
        self.batch_combo.blockSignals(False)

        current_guide = self.guide_combo.currentData()
        self.guide_combo.blockSignals(True)
        self.guide_combo.clear()
        self.guide_combo.addItem("All guides", None)
        for name, count in library.guides(self.state.conn, project_id):
            self.guide_combo.addItem(f"{name} ({count})", name)
        index = self.guide_combo.findData(current_guide)
        self.guide_combo.setCurrentIndex(max(0, index))
        self.guide_combo.blockSignals(False)

        current_pattern = self.pattern_combo.currentData()
        self.pattern_combo.blockSignals(True)
        self.pattern_combo.clear()
        self.pattern_combo.addItem("All patterns", None)
        for name, count in library.patterns(self.state.conn, project_id):
            self.pattern_combo.addItem(f"{name} ({count})", name)
        index = self.pattern_combo.findData(current_pattern)
        self.pattern_combo.setCurrentIndex(max(0, index))
        self.pattern_combo.blockSignals(False)

    def _thumbnail_ready(self, path: str, cache_file: str) -> None:
        for row in self.model.rows():
            if row.get("path") == path:
                self.loader.remember(path, int(row.get("mtime_ns") or 0), cache_file)
        self.view.viewport().update()

    def _selection_changed(self, current, _previous) -> None:
        row = self.model.row_at(current)
        if not row:
            return
        self.current_id = row.get("id")
        self._fill_details(row)

    def _fill_details(self, row: dict) -> None:
        self.detail_title.setText(row.get("label") or row.get("filename", ""))
        bits = [
            f"{row.get('width')}×{row.get('height')}" if row.get("width") else "unknown size",
            f"{float(row['duration_s']):.2f}s" if row.get("duration_s") else "duration unknown",
            f"{int(row.get('size_bytes') or 0) / (1024 * 1024):.1f} MB",
            row.get("review_status", ""),
        ]
        self.detail_meta.setText(" · ".join(str(b) for b in bits))
        self.title_edit.setText(row.get("title") or "")
        self.teaser_edit.setText(row.get("teaser") or "")
        self.desc_edit.setPlainText(row.get("description") or "")
        self.pattern_edit.setText(row.get("pattern") or "")
        self.notes_edit.setText(row.get("notes") or "")
        self.public_title_edit.setText(row.get("public_title") or "")
        self.series_edit.setText(row.get("series") or "")
        self.chapter_edit.setText(row.get("chapter") or "")
        asset_id = str(row.get("id") or "")
        self.tags_edit.setText(", ".join(library.tags_for(self.state.conn, asset_id)) if asset_id else "")
        self.caption_edit.setPlainText(row.get("caption") or "")
        self.caption_counter.set_text(self.caption_edit.toPlainText())
        self._load_platform_text()
        self.favorite_box.setChecked(bool(row.get("favorite")))
        self.publishable_box.setChecked(bool(row.get("publishable")))
        prompt_number = row.get("prompt_number")
        provenance = [
            f"batch: {row.get('batch_label') or '—'}",
            f"collection: {row.get('collection_name') or '—'}",
            f"pattern: {row.get('pattern') or '—'}   guide: {row.get('guide') or '—'}",
            f"chapter: {row.get('chapter') or '—'}",
            f"prompt: #{prompt_number if prompt_number is not None else '—'}",
            f"bracketed id: {row.get('bracketed_id') or '—'}",
            f"task id: {row.get('task_id') or '—'}",
            f"match: {row.get('match_method') or 'unmatched'}",
            f"r2: {(row.get('r2_key') or 'local only')} · {row.get('r2_status') or 'local-only'}",
            f"website: {row.get('website_status') or 'unlinked'}",
            f"file: {row.get('rel_path') or row.get('path')}",
        ]
        self.provenance.setText("\n".join(provenance))
        self.prompt_view.setPlainText(row.get("prompt_text") or "")
        self._refresh_publish_history(str(row.get("id") or ""))
        pixmap = self.loader.cached(row.get("path", ""), int(row.get("mtime_ns") or 0))
        if pixmap is None:
            self.loader.request(row.get("path", ""), int(row.get("mtime_ns") or 0))
            self.preview.clear()
            self.preview.setText("…")
        else:
            self.preview.setPixmap(pixmap.scaled(self.preview.width(), 150, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    # ------------------------------------------------------------------ publishing history
    def _refresh_publish_history(self, asset_id: str) -> None:
        self.publish_list.clear()
        if not asset_id:
            self.publish_hint.setText("")
            self.publish_group.setEnabled(False)
            return
        self.publish_group.setEnabled(True)
        rows = publish_store.history_for_asset(self.state.conn, asset_id, limit=12)
        for row in rows:
            label = (
                f"{row['status'].replace('_', ' ')} · {row['channel_title'] or row['channel_id'] or '?'}"
                f" · {row['visibility']} · {str(row['created_at'])[:16].replace('T', ' ')}"
            )
            if row["remote_url"]:
                label += f"  ·  {row['remote_url']}"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, row["id"])
            item.setData(Qt.UserRole + 1, row["remote_url"] or "")
            if row["error_message"]:
                item.setToolTip(row["error_message"])
            self.publish_list.addItem(item)
        if rows:
            self.publish_list.setCurrentRow(0)
            warning = publish_store.duplicate_warning(self.state.conn, asset_id)
            self.publish_hint.setText(warning or "")
        else:
            self.publish_hint.setText("Not uploaded to YouTube yet.")
        published = publish_store.published_for_asset(self.state.conn, asset_id)
        self.open_youtube_button.setEnabled(bool(published))
        self.copy_url_button.setEnabled(bool(published))

    def _selected_publish_row(self):
        item = self.publish_list.currentItem()
        if item is None:
            return None
        job_id = str(item.data(Qt.UserRole))
        for row in publish_store.history_for_asset(self.state.conn, str(self.current_id or ""), limit=50):
            if row["id"] == job_id:
                return row
        return None

    def open_youtube(self) -> None:
        row = self._selected_publish_row()
        if row is None or not row["remote_url"]:
            return
        QDesktopServices.openUrl(QUrl(row["remote_url"]))
        self.state.message(f"Opened {row['remote_url']}")

    def copy_youtube_url(self) -> None:
        row = self._selected_publish_row()
        if row is None or not row["remote_url"]:
            return
        QGuiApplication.clipboard().setText(row["remote_url"])
        self.state.message("YouTube URL copied")

    def _request_publish(self) -> None:
        if self.current_id:
            self.publish_requested.emit(self.current_id)

    # ------------------------------------------------------------------ actions
    # ------------------------------------------------------------------ platform text
    def _platform_limits(self) -> dict[str, int]:
        platform = self.platform_combo.currentData() or "youtube"
        return library.PLATFORM_TEXT_LIMITS.get(platform, library.PLATFORM_TEXT_LIMITS["youtube"])

    def _load_platform_text(self, *_args) -> None:
        limits = self._platform_limits()
        self.platform_title_counter.set_limit(limits["title"])
        self.platform_desc_counter.set_limit(limits["description"])
        platform = self.platform_combo.currentData() or "youtube"
        data: dict[str, str] = {}
        if self.current_id:
            data = library.platform_text(self.state.conn, self.current_id).get(platform, {})
        for widget in (self.platform_title, self.platform_desc):
            widget.blockSignals(True)
        self.platform_title.setText(data.get("title", ""))
        self.platform_desc.setPlainText(data.get("description", ""))
        for widget in (self.platform_title, self.platform_desc):
            widget.blockSignals(False)
        self.platform_title_counter.set_text(self.platform_title.text())
        self.platform_desc_counter.set_text(self.platform_desc.toPlainText())
        self.platform_status.setText("" if data else "No override yet — the clip defaults are used.")

    def _save_platform_text(self) -> None:
        if not self.current_id:
            self.platform_status.setText("Select a clip first.")
            return
        platform = self.platform_combo.currentData()
        try:
            library.set_platform_text(
                self.state.conn,
                self.current_id,
                platform,
                title=self.platform_title.text().strip(),
                description=self.platform_desc.toPlainText().strip(),
            )
        except ValueError as exc:
            self.platform_status.setText(str(exc))
            return
        self.platform_status.setText(f"Saved {platform} text for this clip.")
        self.state.message(f"Saved {platform} text")

    def _save_details(self) -> None:
        if not self.current_id:
            return
        asset_id = self.current_id
        library.update_asset(
            self.state.conn,
            asset_id,
            title=self.title_edit.text().strip(),
            public_title=self.public_title_edit.text().strip(),
            teaser=self.teaser_edit.text().strip(),
            description=self.desc_edit.toPlainText().strip(),
            pattern=self.pattern_edit.text().strip(),
            series=self.series_edit.text().strip(),
            chapter=self.chapter_edit.text().strip(),
            caption=self.caption_edit.toPlainText().strip(),
            notes=self.notes_edit.text().strip(),
            favorite=1 if self.favorite_box.isChecked() else 0,
            publishable=1 if self.publishable_box.isChecked() else 0,
        )
        library.set_tags(self.state.conn, asset_id, self.tags_edit.text().split(","))
        self.state.message("Saved clip metadata")
        # Keep the same clip selected (and its poster loaded) instead of jumping to the top row.
        self.reload(keep_id=asset_id)

    def _set_status(self, status: str) -> None:
        ids = self.selected_ids() or ([self.current_id] if self.current_id else [])
        if not ids:
            return
        for asset_id in ids:
            library.update_asset(self.state.conn, asset_id, review_status=status)
        self.state.message(f"Marked {len(ids)} clip(s) {status.replace('_', ' ')}")
        self.reload()

    def _toggle_favorite(self) -> None:
        if not self.current_id:
            return
        row = self.state.asset(self.current_id)
        if row is None:
            return
        library.update_asset(self.state.conn, self.current_id, favorite=0 if row["favorite"] else 1)
        self.reload()

    def _add_selected_to_assembly(self) -> None:
        for asset_id in self.selected_ids():
            self.add_to_assembly.emit(asset_id)

    def _open_viewer(self, asset_id: str | None) -> None:
        if asset_id:
            self.open_viewer.emit(asset_id)

    def _manual_link(self) -> None:
        if not self.current_id:
            return
        row = self.state.asset(self.current_id)
        if row is None:
            return
        dialog = ManualLinkDialog(self.state, dict(row), self)
        if dialog.exec() == QDialog.Accepted and dialog.chosen:
            library.manual_link(self.state.conn, self.current_id, dialog.chosen)
            self.state.message("Clip linked to prompt")
            self.reload()

    def _reveal_file(self) -> None:
        if self.current_id:
            self._reveal_asset(self.current_id)

    def _reveal_asset(self, asset_id: str) -> None:
        """Open the containing folder in the desktop file manager, selecting the file when possible."""
        row = self.state.asset(asset_id)
        if row is None:
            return
        path = Path(row["path"])
        try:
            subprocess.Popen(  # noqa: S603 - fixed, non-shell command
                ["xdg-open", str(path.parent)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            self.state.message(f"Opened {path.parent}")
        except OSError as exc:
            QMessageBox.warning(self, "Reveal failed", str(exc))

    # ------------------------------------------------------------------ selection, view, bulk
    def selected_ids(self) -> list[str]:
        ids: list[str] = []
        for index in self.view.selectionModel().selectedIndexes():
            row = self.model.row_at(index)
            if row and row.get("id"):
                ids.append(str(row["id"]))
        return ids or ([self.current_id] if self.current_id else [])

    def select_all_visible(self) -> None:
        self.view.selectAll()
        self._update_selection_label()
        self.view.setFocus(Qt.ShortcutFocusReason)

    def _update_selection_label(self) -> None:
        count = len(self.view.selectionModel().selectedIndexes())
        self.selection_label.setText(f"{count} selected" if count > 1 else "")

    def _view_mode_changed(self, *_args) -> None:
        list_mode = self.view_mode_combo.currentData() == "list"
        self.delegate.compact = list_mode
        self.view.setViewMode(QListView.ListMode if list_mode else QListView.IconMode)
        self.view.setSpacing(2 if list_mode else 4)
        self.view.doItemsLayout()

    def _thumb_size_changed(self, value: int) -> None:
        self.delegate.set_card_width(int(value))
        self.view.doItemsLayout()

    def _bulk_pattern(self) -> None:
        ids = self.selected_ids()
        if not ids:
            return
        text, ok = QInputDialog.getText(self, "Set pattern", f"Behavioral pattern for {len(ids)} clip(s):")
        if not ok:
            return
        for asset_id in ids:
            library.update_asset(self.state.conn, asset_id, pattern=text.strip())
        self.state.message(f"Pattern set on {len(ids)} clip(s)")
        self.reload()

    def _bulk_tags(self) -> None:
        ids = self.selected_ids()
        if not ids:
            return
        existing = library.tags_for(self.state.conn, ids[0]) if len(ids) == 1 else []
        text, ok = QInputDialog.getText(
            self, "Set tags", "Comma-separated tags (replaces the current tags):", text=", ".join(existing)
        )
        if not ok:
            return
        tags = [tag.strip() for tag in text.split(",") if tag.strip()]
        for asset_id in ids:
            library.set_tags(self.state.conn, asset_id, tags)
        self.state.message(f"Tags updated on {len(ids)} clip(s)")
        self.reload()

    def _bulk_title_prefix(self) -> None:
        ids = self.selected_ids()
        if not ids:
            return
        prefix, ok = QInputDialog.getText(self, "Title prefix", "Prefix to add to each title:")
        if not ok or not prefix.strip():
            return
        for asset_id in ids:
            row = self.state.asset(asset_id)
            if row is None:
                continue
            base = row["title"] or library.title_fallback(row)
            library.update_asset(self.state.conn, asset_id, title=f"{prefix.strip()} {base}".strip()[:200])
        self.state.message(f"Titles prefixed on {len(ids)} clip(s)")
        self.reload()

    def _context_menu(self, position) -> None:
        index = self.view.indexAt(position)
        if not index.isValid():
            return
        if not self.view.selectionModel().isSelected(index):
            self.view.setCurrentIndex(index)
        row = self.model.row_at(index) or {}
        asset_id = str(row.get("id") or "")
        if not asset_id:
            return
        menu = QMenu(self)
        menu.addAction("Open in viewer", lambda: self._open_viewer(asset_id))
        menu.addAction("Add to editor", lambda: self.add_to_assembly.emit(asset_id))
        menu.addSeparator()
        menu.addAction("Approve", lambda: self._set_status("approved"))
        menu.addAction("Reject", lambda: self._set_status("rejected"))
        menu.addAction("Needs review", lambda: self._set_status("needs_review"))
        menu.addAction("Toggle favorite", self._toggle_favorite)
        menu.addSeparator()
        menu.addAction("Publish…", lambda: self.publish_requested.emit(asset_id))
        menu.addAction("Open in R2…", lambda: self.r2_requested.emit(asset_id))
        menu.addAction("Reveal in file manager", lambda: self._reveal_asset(asset_id))
        menu.addAction(
            "Copy file path", lambda: QGuiApplication.clipboard().setText(str(row.get("path") or ""))
        )
        menu.exec(self.view.viewport().mapToGlobal(position))

    def focus_search(self) -> None:
        self.search.setFocus(Qt.ShortcutFocusReason)
