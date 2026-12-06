"""Coverage page: which chapter has which video, and what a human approved.

The layout is deliberate: the left table is the *chapter matrix* (one row per pattern × handbook ×
chapter), the right panel is everything about the selected chapter — candidates, why each was
proposed, playback, and the approval controls. Nothing on this page is inferred: a chapter only
becomes "Approved" when someone presses Approve.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QSizePolicy,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import coverage, identity, manifest, playback, r2 as r2_config
from .layout import SplitterWorkspace
from .player import VideoPlayer
from .remote_preview import RemotePreview
from .state import AppState

COLUMNS = ("Pattern", "Handbook", "Ch", "Candidates", "Status", "Selected")
CANDIDATE_COLUMNS = ("Video", "Source", "V", "Duration", "Size", "Availability", "Match")


def _human_size(size: int) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _duration(seconds: float | None) -> str:
    if not seconds:
        return ""
    total = int(round(float(seconds)))
    return f"{total // 60}:{total % 60:02d}"


class ChapterTotalsDialog(QDialog):
    """Declare how many chapters each handbook really has.

    Observed chapters are only a lower bound — empty chapters leave no trace in the catalogue, so
    without this the denominator would silently flatter the coverage numbers.
    """

    def __init__(self, parent: QWidget, *, brutal: int, recovery: int) -> None:
        super().__init__(parent)
        self.setWindowTitle("Chapter totals")
        layout = QVBoxLayout(self)
        hint = QLabel(
            "Count every chapter in the handbook, not just the ones with a video. "
            "Leave 0 to use the highest chapter observed in this project."
        )
        hint.setWordWrap(True)
        hint.setObjectName("Meta")
        layout.addWidget(hint)
        form = QFormLayout()
        self.brutal = QSpinBox()
        self.brutal.setRange(0, 999)
        self.brutal.setValue(max(0, int(brutal)))
        form.addRow("Satirical / Brutal chapters", self.brutal)
        self.recovery = QSpinBox()
        self.recovery.setRange(0, 999)
        self.recovery.setValue(max(0, int(recovery)))
        form.addRow("Recovery chapters", self.recovery)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


UNRESOLVED_COLUMNS = ("File", "Pattern", "Handbook", "Ch", "Identity", "Proposed", "Why")


class UnresolvedDialog(QDialog):
    """Every clip the chapter matrix cannot place, with the evidence and the proposals.

    Read-only on purpose: this is the view that makes an unresolved clip visible. Confirming an
    alias or deciding a chapter is a deliberate action elsewhere; nothing here approves anything.
    """

    def __init__(self, parent: QWidget, clips: list[identity.ClipIdentity], summary: dict) -> None:
        super().__init__(parent)
        self.setWindowTitle("Unresolved clips")
        self.resize(1120, 620)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        buckets = summary.get("buckets", {})
        header = QLabel(
            f"{len(clips)} clip(s) are not in the chapter matrix. "
            f"{buckets.get('review', 0)} need a review, {buckets.get('unknown', 0)} have no identity yet."
        )
        header.setWordWrap(True)
        layout.addWidget(header)
        note = QLabel(
            "Nothing here is approved or changed. Confirm a pattern alias or give the clip a "
            "handbook before it can be assigned."
        )
        note.setObjectName("Meta")
        note.setWordWrap(True)
        layout.addWidget(note)

        table = QTableWidget(len(clips), len(UNRESOLVED_COLUMNS))
        table.setHorizontalHeaderLabels(list(UNRESOLVED_COLUMNS))
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setStretchLastSection(True)
        for index, clip in enumerate(clips):
            proposed = ", ".join(
                item for proposal in clip.proposals for item in (proposal.candidates or ())
            ) or "—"
            values = (
                clip.filename,
                clip.raw_pattern or "—",
                clip.handbook or "—",
                str(clip.chapter) if clip.chapter else "—",
                clip.status_label,
                proposed,
                clip.reason,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                table.setItem(index, column, item)
        table.resizeColumnsToContents()
        table.setColumnWidth(0, min(340, max(180, table.columnWidth(0))))
        table.setColumnWidth(6, 300)
        layout.addWidget(table, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class CoveragePage(QWidget):
    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self._rows: list[coverage.ChapterRow] = []
        self._current: coverage.ChapterRow | None = None
        self._candidates: list[coverage.Candidate] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Coverage")
        title.setObjectName("Title")
        header.addWidget(title)
        self.summary = QLabel("No chapters yet.")
        self.summary.setObjectName("Subtitle")
        header.addWidget(self.summary)
        header.addStretch(1)
        self.totals_button = QPushButton("Chapter totals…")
        self.totals_button.setToolTip("Declare the real number of chapters per handbook")
        self.totals_button.clicked.connect(self.edit_totals)
        header.addWidget(self.totals_button)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.reload)
        header.addWidget(self.refresh_button)
        self.export_button = QPushButton("Export manifest…")
        self.export_button.setObjectName("Primary")
        self.export_button.setToolTip("Write approved chapter assignments for the web app")
        self.export_button.clicked.connect(self.export_manifest)
        header.addWidget(self.export_button)
        layout.addLayout(header)

        self.stats = QLabel("")
        self.stats.setObjectName("Meta")
        self.stats.setWordWrap(True)
        layout.addWidget(self.stats)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        toolbar.addWidget(QLabel("Pattern"))
        self.pattern_combo = QComboBox()
        self.pattern_combo.setMinimumWidth(180)
        self.pattern_combo.currentIndexChanged.connect(lambda _i: self.reload())
        toolbar.addWidget(self.pattern_combo)
        toolbar.addWidget(QLabel("Handbook"))
        self.handbook_combo = QComboBox()
        self.handbook_combo.addItem("Both handbooks", "")
        for key, label in coverage.HANDBOOK_LABELS.items():
            self.handbook_combo.addItem(label, key)
        self.handbook_combo.currentIndexChanged.connect(lambda _i: self.reload())
        toolbar.addWidget(self.handbook_combo)
        self.attention_only = QCheckBox("Only needs attention")
        self.attention_only.setToolTip("Hide chapters that are already approved")
        self.attention_only.toggled.connect(lambda _c: self.reload())
        toolbar.addWidget(self.attention_only)
        self.unresolved_button = QPushButton("Unresolved clips…")
        self.unresolved_button.setToolTip(
            "Every playable clip the matrix cannot place, with the evidence for each"
        )
        self.unresolved_button.clicked.connect(self.show_unresolved)
        toolbar.addWidget(self.unresolved_button)
        self.review_button = QPushButton("Identity review…")
        self.review_button.setObjectName("Primary")
        self.review_button.setToolTip(
            "Decide unresolved pattern codes, chapter discrepancies and ambiguous handbooks"
        )
        self.review_button.clicked.connect(self.show_identity_review)
        toolbar.addWidget(self.review_button)
        toolbar.addStretch(1)
        self.hint = QLabel("Pick a chapter, then choose and approve one of its videos.")
        self.hint.setObjectName("Meta")
        # The hint must never dictate the page's minimum width: at 1366×768 the toolbar has to
        # shrink, and this label is the only elastic item in it.
        self.hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.hint.setToolTip("Pick a chapter, then choose and approve one of its videos.")
        toolbar.addWidget(self.hint)
        layout.addLayout(toolbar)

        # Three regions: the chapter matrix on top, then the candidate browser beside the player.
        # The vertical divider between chapters and candidates, the horizontal one between
        # candidates and the player, and the one between the candidate list and its metadata are
        # all draggable, and each position is remembered per workspace.
        self._candidate_splitter = QSplitter(Qt.Vertical)
        self.panes = QSplitter(Qt.Vertical)
        self.panes.setObjectName("CoveragePanes")
        self.panes.addWidget(self._build_table())
        self.work = QSplitter(Qt.Horizontal)
        self.work.setObjectName("CoverageWork")
        self.work.addWidget(self._build_candidates())
        self.work.addWidget(self._build_player())
        self.work.setStretchFactor(0, 3)
        self.work.setStretchFactor(1, 4)
        self.work.setSizes([500, 620])
        self.panes.addWidget(self.work)
        self.panes.setStretchFactor(0, 2)
        self.panes.setStretchFactor(1, 5)
        self.panes.setSizes([240, 460])
        layout.addWidget(self.panes, 1)

        self.layout_group = SplitterWorkspace(
            self,
            state,
            "coverage",
            {"panes": self.panes, "work": self.work, "candidates": self._candidate_splitter},
            defaults={"panes": [240, 460], "work": [500, 620], "candidates": [280, 130]},
        )

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(250)
        self._preview_timer.timeout.connect(self._load_selected_preview)
        self.remote = RemotePreview(self.player, state, self._settings, self)
        self.remote.status.connect(self._remote_status)
        self.remote.failed.connect(self._remote_failed)
        self.remote.verified.connect(self._remote_verified)
        self._last_candidate_ref = ""
        self._last_candidate_chapter: tuple[str, str, int] | None = None

        for keys, slot in (("Alt+Down", self.next_candidate), ("Alt+Up", self.previous_candidate)):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

        self.state.hub.project_changed.connect(lambda _pid: self.reload())

    # ------------------------------------------------------------------ widgets
    def _build_table(self) -> QWidget:
        container = QWidget()
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._chapter_selected)
        self.table.setMinimumHeight(96)
        # An explicit width keeps the chapter matrix from dictating the page's minimum width;
        # its own horizontal scrollbar handles narrow windows.
        self.table.setMinimumWidth(300)
        box.addWidget(self.table, 1)
        return container

    def _build_candidates(self) -> QWidget:
        """Region B: every candidate for the chapter, plus its metadata.

        The list is a real scrollable table inside its own splitter, never a fixed-height widget:
        a chapter with five (or fifty) candidates shows them all when there is room and scrolls
        when there is not. The metadata pane below it is separately scrollable and resizable, so a
        long explanation cannot push the list offscreen.
        """
        panel = QWidget()
        panel.setMinimumWidth(280)
        box = QVBoxLayout(panel)
        box.setContentsMargins(0, 0, 4, 0)
        box.setSpacing(4)

        self.chapter_label = QLabel("No chapter selected")
        self.chapter_label.setWordWrap(True)
        box.addWidget(self.chapter_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("Meta")
        self.status_label.setWordWrap(True)
        box.addWidget(self.status_label)

        heading = QHBoxLayout()
        heading.setSpacing(6)
        self.candidate_count = QLabel("0 candidates")
        self.candidate_count.setObjectName("Badge")
        heading.addWidget(self.candidate_count)
        heading.addStretch(1)
        self.previous_button = QPushButton("◀ Prev")
        self.previous_button.setToolTip("Previous candidate (Alt+↑)")
        self.previous_button.clicked.connect(self.previous_candidate)
        heading.addWidget(self.previous_button)
        self.candidate_position = QLabel("—")
        self.candidate_position.setObjectName("Meta")
        self.candidate_position.setMinimumWidth(54)
        self.candidate_position.setAlignment(Qt.AlignCenter)
        heading.addWidget(self.candidate_position)
        self.next_button = QPushButton("Next ▶")
        self.next_button.setToolTip("Next candidate (Alt+↓)")
        self.next_button.clicked.connect(self.next_candidate)
        heading.addWidget(self.next_button)
        box.addLayout(heading)

        self.candidate_table = QTableWidget(0, len(CANDIDATE_COLUMNS))
        self.candidate_table.setHorizontalHeaderLabels(list(CANDIDATE_COLUMNS))
        self.candidate_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.candidate_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.candidate_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.candidate_table.verticalHeader().setVisible(False)
        self.candidate_table.horizontalHeader().setStretchLastSection(True)
        self.candidate_table.setMinimumHeight(120)
        self.candidate_table.setMinimumWidth(260)
        self.candidate_table.setAlternatingRowColors(True)
        self.candidate_table.itemSelectionChanged.connect(self._candidate_selected)
        self.candidate_table.itemDoubleClicked.connect(lambda _item: self.play_selected())
        self.candidate_table.installEventFilter(self)

        # A scrollable read-only field, not a wrapping label: a long explanation must never make
        # the page taller than the window (1366×768) just because a candidate has much to say.
        self.detail = QPlainTextEdit()
        self.detail.setObjectName("Diagnostics")
        self.detail.setReadOnly(True)
        self.detail.setMinimumHeight(54)
        self.detail.setPlainText(
            "Select a candidate to see its exact object key and why it was proposed."
        )

        self._candidate_splitter.addWidget(self.candidate_table)
        self._candidate_splitter.addWidget(self.detail)
        self._candidate_splitter.setStretchFactor(0, 3)
        self._candidate_splitter.setStretchFactor(1, 1)
        self._candidate_splitter.setSizes([280, 130])
        box.addWidget(self._candidate_splitter, 1)
        return panel

    def _build_player(self) -> QWidget:
        """Region C: the preview and every decision control."""
        panel = QWidget()
        panel.setMinimumWidth(320)
        box = QVBoxLayout(panel)
        box.setContentsMargins(4, 0, 0, 0)
        box.setSpacing(6)

        self.player = VideoPlayer(self)
        self.player.setMinimumHeight(220)
        box.addWidget(self.player, 1)

        self.playback_status = QLabel("Select a candidate to preview it.")
        self.playback_status.setObjectName("Meta")
        self.playback_status.setWordWrap(True)
        box.addWidget(self.playback_status)

        play_row = QHBoxLayout()
        for label, slot in (
            ("Play / pause", self.play_selected),
            ("Preview from R2", self.preview_remote),
            ("Copy key", self.copy_key),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            play_row.addWidget(button)
        play_row.addStretch(1)
        box.addLayout(play_row)

        action_row = QHBoxLayout()
        self.use_button = QPushButton("Use this video")
        self.use_button.setToolTip("Select this exact R2 object for the chapter (no approval yet)")
        self.use_button.clicked.connect(self.use_candidate)
        action_row.addWidget(self.use_button)
        self.approve_button = QPushButton("Approve")
        self.approve_button.setObjectName("Primary")
        self.approve_button.setToolTip("Editorial approval of the selected video")
        self.approve_button.clicked.connect(self.approve_chapter)
        action_row.addWidget(self.approve_button)
        self.verified_button = QPushButton("Playback verified")
        self.verified_button.setToolTip("I have watched this video for this chapter")
        self.verified_button.clicked.connect(self.mark_verified)
        action_row.addWidget(self.verified_button)
        box.addLayout(action_row)

        action_row2 = QHBoxLayout()
        self.reject_button = QPushButton("Reject candidate")
        self.reject_button.setToolTip("Hide this candidate for this project (the file is untouched)")
        self.reject_button.clicked.connect(self.reject_candidate)
        action_row2.addWidget(self.reject_button)
        self.restore_button = QPushButton("Restore")
        self.restore_button.clicked.connect(self.restore_candidate)
        action_row2.addWidget(self.restore_button)
        self.clear_button = QPushButton("No video for this chapter")
        self.clear_button.clicked.connect(self.clear_chapter)
        action_row2.addWidget(self.clear_button)
        action_row2.addStretch(1)
        box.addLayout(action_row2)

        history_row = QHBoxLayout()
        history_row.addWidget(QLabel("Decision history"))
        history_row.addStretch(1)
        box.addLayout(history_row)
        self.history = QPlainTextEdit()
        self.history.setReadOnly(True)
        self.history.setMaximumHeight(76)
        self.history.setObjectName("Diagnostics")
        box.addWidget(self.history)
        return panel

    # ------------------------------------------------------------------ data
    def reload(self) -> None:
        if not self.state.project_id:
            self.summary.setText("Open a project first.")
            return
        previous = None
        if self._current is not None:
            previous = (self._current.pattern_slug, self._current.handbook, self._current.chapter)
        self._reload_patterns()
        pattern = self.pattern_combo.currentData() or ""
        handbook = self.handbook_combo.currentData() or ""
        try:
            self._rows = coverage.chapter_rows(
                self.state.conn,
                self.state.project_id,
                pattern=pattern,
                handbook=handbook,
                needs_attention=self.attention_only.isChecked(),
            )
            summary = coverage.coverage_summary(self.state.conn, self.state.project_id)
        except coverage.CoverageError as exc:
            self.summary.setText(str(exc))
            return
        self._fill_stats(summary)
        self._fill_table(previous)

    def unresolved_clips(self) -> list[identity.ClipIdentity]:
        """Clips that are not placed in the matrix, in filename order."""
        if not self.state.project_id:
            return []
        return [
            clip
            for clip in identity.classify_clips(self.state.conn, self.state.project_id)
            if clip.status != "resolved"
        ]

    def show_unresolved(self) -> None:
        if not self.state.project_id:
            QMessageBox.information(self, "Unresolved clips", "Open a project first.")
            return
        clips = self.unresolved_clips()
        summary = self._classification or identity.classification_summary(
            self.state.conn, self.state.project_id
        )
        dialog = UnresolvedDialog(self, clips, summary)
        dialog.exec()

    def show_identity_review(self) -> None:
        """Open the review workspace. Confirming an identity never approves a chapter."""
        if not self.state.project_id:
            QMessageBox.information(self, "Identity review", "Open a project first.")
            return
        from .identity_review import IdentityReviewDialog

        dialog = IdentityReviewDialog(self.state, self)
        try:
            dialog.exec()
        finally:
            dialog.shutdown()
        self.reload()

    def _reload_patterns(self) -> None:
        current = self.pattern_combo.currentData()
        entries = coverage.patterns(self.state.conn, self.state.project_id) if self.state.project_id else []
        self.pattern_combo.blockSignals(True)
        try:
            self.pattern_combo.clear()
            self.pattern_combo.addItem("All patterns", "")
            for entry in entries:
                self.pattern_combo.addItem(entry["name"], entry["slug"])
            index = self.pattern_combo.findData(current)
            self.pattern_combo.setCurrentIndex(max(0, index))
        finally:
            self.pattern_combo.blockSignals(False)

    def _fill_stats(self, summary: dict) -> None:
        per = summary["chapters"]
        self.summary.setText(
            f"{summary['patterns']} patterns · {summary['local_clips']:,} local clips · "
            f"{summary['remote_objects']:,} R2 objects"
        )
        self._classification: dict = {}
        self._classification_error = ""
        if self.state.project_id:
            try:
                self._classification = identity.classification_summary(self.state.conn, self.state.project_id)
            except Exception as exc:  # the matrix must still render; the failure is shown, not hidden
                self._classification_error = str(exc)
        buckets = self._classification.get("buckets") or {}
        unresolved = int(buckets.get("review", 0)) + int(buckets.get("unknown", 0))
        self.unresolved_button.setText(
            f"Unresolved clips… ({unresolved})" if unresolved else "Unresolved clips…"
        )
        if self._classification_error:
            self.unresolved_button.setToolTip(
                f"Identity classification failed: {self._classification_error}"
            )
        self.stats.setText(
            f"Matched {summary['matched_remote']:,} · unmatched remote {summary['unmatched_remote']:,} · "
            f"competing chapters {summary['competing_chapters']:,} · "
            f"approved assignments {summary['approved_assignments']:,} · "
            f"chapters without a video {summary['chapters_without_video']:,} · "
            f"ready to export {summary['ready_for_manifest']:,}\n"
            f"Satirical / Brutal: {per['brutal']['approved']} / {per['brutal']['total']} chapters approved "
            f"({per['brutal']['with_candidate']} have a candidate) · "
            f"Recovery: {per['recovery']['approved']} / {per['recovery']['total']} chapters approved "
            f"({per['recovery']['with_candidate']} have a candidate)"
        )

    def _fill_table(self, previous: tuple[str, str, int] | None) -> None:
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(self._rows))
            select_row = -1
            for index, row in enumerate(self._rows):
                live = [c for c in row.candidates if not c.rejected]
                values = (
                    row.pattern_name,
                    coverage.HANDBOOK_LABELS.get(row.handbook, row.handbook),
                    str(row.chapter),
                    str(len(live)) if live else "—",
                    row.status_label + (" · verified" if row.playback_verified else ""),
                    (f"v{row.version}" if row.version else "") or row.selected_key.split("/")[-1] or "—",
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.UserRole, index)
                    if column == 2:
                        item.setTextAlignment(Qt.AlignCenter)
                    self.table.setItem(index, column, item)
                if previous and (row.pattern_slug, row.handbook, row.chapter) == previous:
                    select_row = index
        finally:
            self.table.blockSignals(False)
        self.table.resizeColumnsToContents()
        if self._rows:
            self.table.selectRow(select_row if select_row >= 0 else 0)
        else:
            self._current = None
            self._candidates = []
            self.candidate_table.setRowCount(0)
            self.chapter_label.setText("No chapters match the current filters")
            self.status_label.setText("")

    # ------------------------------------------------------------------ selection
    def _chapter_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return
        index = rows[0].row()
        if not (0 <= index < len(self._rows)):
            return
        self._current = self._rows[index]
        self._load_chapter(self._current)

    def _load_chapter(self, row: coverage.ChapterRow) -> None:
        handbook = coverage.HANDBOOK_LABELS.get(row.handbook, row.handbook)
        self.chapter_label.setText(f"<b>{row.pattern_name}</b> — {handbook} · chapter {row.chapter}")
        extra = ""
        if row.assignment and not row.selected_key:
            extra = " · local only: no R2 key yet, so a manifest export will list it as skipped"
        elif row.assignment and row.selected_key and not row.selected_remote_known:
            extra = " · the selected key is not in the current R2 inventory"
        self.status_label.setText(
            f"{row.status_label}{' · playback verified' if row.playback_verified else ''}{extra}"
        )
        self._candidates = list(row.candidates)
        self.candidate_table.blockSignals(True)
        try:
            self.candidate_table.setRowCount(len(self._candidates))
            for index, candidate in enumerate(self._candidates):
                local = bool(candidate.local_path and Path(candidate.local_path).is_file())
                values = (
                    candidate.label,
                    "R2" if candidate.key else "local",
                    f"v{candidate.version}" if candidate.version else "take",
                    _duration(candidate.duration_s),
                    _human_size(candidate.size_bytes),
                    ("local" if local else "") + (" + remote" if local and candidate.key else "")
                    + ("remote only" if candidate.key and not local else "")
                    + ("missing" if not local and not candidate.key else ""),
                    "rejected" if candidate.rejected else (
                        f"{candidate.confidence:.0%}" if candidate.confidence is not None else ""
                    ),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if candidate.rejected:
                        item.setToolTip(candidate.reject_reason or "Rejected for this project")
                    self.candidate_table.setItem(index, column, item)
        finally:
            self.candidate_table.blockSignals(False)
        self.candidate_table.resizeColumnsToContents()
        self.candidate_count.setText(f"{len(self._candidates)} candidate(s)")
        self.previous_button.setEnabled(len(self._candidates) > 1)
        self.next_button.setEnabled(len(self._candidates) > 1)
        preferred = 0
        if self._last_candidate_ref and self._last_candidate_chapter == (
            row.pattern_slug, row.handbook, row.chapter
        ):
            for index, candidate in enumerate(self._candidates):
                if self._candidate_ref(candidate) == self._last_candidate_ref:
                    preferred = index
                    break
            else:
                chosen = row.selected
                if chosen is not None and chosen in self._candidates:
                    preferred = self._candidates.index(chosen)
        else:
            chosen = row.selected
            if chosen is not None and chosen in self._candidates:
                preferred = self._candidates.index(chosen)
        if self._candidates:
            self.candidate_table.selectRow(preferred)
        else:
            self.candidate_position.setText("—")
            self.detail.setPlainText("No candidate video for this chapter yet.")
        self._load_history(row)

    @staticmethod
    def _candidate_ref(candidate) -> str:
        return str(getattr(candidate, "key", "") or getattr(candidate, "asset_id", "") or candidate.label)

    def _candidate_index(self) -> int:
        rows = (
            self.candidate_table.selectionModel().selectedRows()
            if self.candidate_table.selectionModel()
            else []
        )
        return rows[0].row() if rows else -1

    def _update_candidate_position(self) -> None:
        index = self._candidate_index()
        if index < 0 or not self._candidates:
            self.candidate_position.setText("—")
        else:
            self.candidate_position.setText(f"{index + 1} of {len(self._candidates)}")

    def select_candidate(self, index: int) -> None:
        """Select and preview one candidate by position, keeping the chapter unchanged."""
        if not self._candidates:
            return
        index = max(0, min(len(self._candidates) - 1, int(index)))
        self.candidate_table.selectRow(index)
        self.candidate_table.setFocus()

    def next_candidate(self) -> None:
        self.select_candidate(self._candidate_index() + 1)

    def previous_candidate(self) -> None:
        self.select_candidate(self._candidate_index() - 1)

    def _candidate_selected(self) -> None:
        candidate = self.selected_candidate()
        if candidate is None:
            self._update_candidate_position()
            return
        if self._current is not None:
            self._last_candidate_chapter = (
                self._current.pattern_slug,
                self._current.handbook,
                self._current.chapter,
            )
        self._last_candidate_ref = self._candidate_ref(candidate)
        self._update_candidate_position()
        local = bool(candidate.local_path and Path(candidate.local_path).is_file())
        bits = [
            f"Key: {candidate.key or '(not uploaded)'}",
            f"Source: {'R2 object' if candidate.key else 'local clip'}"
            + (f" · {candidate.local_path}" if candidate.local_path else ""),
            "Availability: " + (
                "local file" if local and not candidate.key else
                "local file + remote object" if local else
                "remote only (decoded playback depends on the network)" if candidate.key else
                "file missing — the catalogue row has no playable media"
            ),
        ]
        if not candidate.key:
            bits.append("No R2 key yet — review and approve offline; export lists it until uploaded.")
        if candidate.reason:
            bits.append(candidate.reason)
        bits.append(
            f"Version {candidate.version or '—'} · {_human_size(candidate.size_bytes)}"
            + (f" · {candidate.width}×{candidate.height}" if candidate.width and candidate.height else "")
        )
        if candidate.rejected:
            bits.append("Rejected for this project" + (f": {candidate.reject_reason}" if candidate.reject_reason else ""))
        self.detail.setPlainText("\n".join(bits))
        # Selecting a candidate changes the preview only. Approval stays a separate action.
        self._preview_timer.start()

    def _load_selected_preview(self) -> None:
        candidate = self.selected_candidate()
        if candidate is None:
            return
        if candidate.local_path and Path(candidate.local_path).is_file():
            self.remote.stop()
            self.player.set_source(candidate.local_path, autoplay=False)
            self.playback_status.setText(
                f"Loaded {Path(candidate.local_path).name} (local). Press Play to watch."
            )
            return
        if candidate.key:
            # Prefetch a remote-only candidate only while the page is on screen; a hidden page
            # must not fire network probes for whatever row happens to be selected.
            if self.isVisible():
                self.remote.load(candidate.key, autoplay=False)
            return
        self.player.stop()
        self.player.show_error(
            "This candidate has no playable media: the local file is gone and there is no remote object."
        )
        self.playback_status.setText(playback.describe_candidate_failure(candidate))

    # ------------------------------------------------------------------ remote preview reporting
    def _remote_status(self, text: str) -> None:
        if self.remote.is_verified(self.remote.key):
            text += " · playback verified"
        self.playback_status.setText(text)

    def _remote_failed(self, key: str, message: str) -> None:
        self.playback_status.setText(f"Preview failed for {key.split('/')[-1]}: {message.splitlines()[0]}")
        self.detail.appendPlainText(message)

    def _remote_verified(self, key: str) -> None:
        self.playback_status.setText(
            f"Playing {key.split('/')[-1]} · remote playback verified in this session"
        )

    def selected_candidate(self) -> coverage.Candidate | None:
        rows = (
            self.candidate_table.selectionModel().selectedRows()
            if self.candidate_table.selectionModel()
            else []
        )
        if not rows:
            return None
        index = rows[0].row()
        if 0 <= index < len(self._candidates):
            return self._candidates[index]
        return None

    def _load_history(self, row: coverage.ChapterRow) -> None:
        if not self.state.project_id:
            return
        events = [
            event
            for event in coverage.history(self.state.conn, self.state.project_id, limit=200)
            if event["pattern_slug"] == row.pattern_slug
            and event["handbook"] == row.handbook
            and int(event["chapter"] or 0) == row.chapter
        ][:8]
        if not events:
            self.history.setPlainText("No decisions recorded for this chapter yet.")
            return
        lines = []
        for event in events:
            stamp = str(event["created_at"] or "").replace("T", " ")[:16]
            key = str(event["r2_key"] or "").split("/")[-1]
            lines.append(f"{stamp}  {event['action']}" + (f"  {key}" if key else ""))
        self.history.setPlainText("\n".join(lines))

    # ------------------------------------------------------------------ actions
    def _settings(self) -> r2_config.R2Settings:
        try:
            settings, _prefix = r2_config.settings_for_project(
                self.state.conn, self.state.project_id or ""
            )
            return settings
        except Exception:  # noqa: BLE001 - previews work without a configured account
            return r2_config.R2Settings()

    def play_selected(self) -> None:
        candidate = self.selected_candidate()
        if candidate is None:
            self.state.message("Select a candidate first")
            return
        if candidate.local_path and Path(candidate.local_path).is_file():
            self.player.set_source(candidate.local_path, autoplay=True, loop=False)
            return
        if candidate.key:
            self.preview_remote()
            return
        self.state.message("This local clip has no file to play")

    def preview_remote(self) -> None:
        candidate = self.selected_candidate()
        key = candidate.key if candidate else (self._current.selected_key if self._current else "")
        if not key:
            self.state.message("That candidate has no R2 key yet")
            return
        self.remote.load(key, autoplay=True)

    def copy_key(self) -> None:
        candidate = self.selected_candidate()
        key = candidate.key if candidate else (self._current.selected_key if self._current else "")
        if not key:
            self.state.message("No R2 key to copy")
            return
        from PySide6.QtGui import QGuiApplication

        QGuiApplication.clipboard().setText(key)
        self.state.message("Object key copied")

    def _identity(self) -> tuple[str, str, int] | None:
        if self._current is None or not self.state.project_id:
            self.state.message("Select a chapter first")
            return None
        return (self._current.pattern_name, self._current.handbook, self._current.chapter)

    def use_candidate(self) -> None:
        candidate = self.selected_candidate()
        if candidate is None or self._current is None:
            self.state.message("Select a candidate first")
            return
        try:
            coverage.choose(
                self.state.conn,
                self.state.project_id,
                pattern=self._current.pattern_name,
                handbook=self._current.handbook,
                chapter=self._current.chapter,
                r2_key=candidate.key,
                asset_id=candidate.asset_id,
            )
        except coverage.CoverageError as exc:
            QMessageBox.warning(self, "Cannot select this video", str(exc))
            return
        if candidate.key:
            self.state.message(f"Chapter {self._current.chapter}: selected {candidate.label}")
        else:
            self.state.message(
                f"Chapter {self._current.chapter}: selected {candidate.label} (local only — "
                "upload it before the manifest can reference this chapter)"
            )
        self._after_change()

    def approve_chapter(self) -> None:
        identity = self._identity()
        if identity is None:
            return
        try:
            coverage.approve(
                self.state.conn, self.state.project_id,
                pattern=identity[0], handbook=identity[1], chapter=identity[2],
            )
        except coverage.CoverageError as exc:
            QMessageBox.warning(self, "Cannot approve", str(exc))
            return
        self.state.message(f"Chapter {identity[2]} approved")
        self._after_change()

    def mark_verified(self) -> None:
        identity = self._identity()
        if identity is None:
            return
        try:
            coverage.set_verified(
                self.state.conn, self.state.project_id,
                pattern=identity[0], handbook=identity[1], chapter=identity[2], verified=True,
            )
        except coverage.CoverageError as exc:
            QMessageBox.warning(self, "Nothing to verify", str(exc))
            return
        self.state.message("Playback verification recorded")
        self._after_change()

    def reject_candidate(self) -> None:
        candidate = self.selected_candidate()
        if candidate is None:
            self.state.message("Select a candidate first")
            return
        try:
            coverage.reject_candidate(
                self.state.conn,
                self.state.project_id,
                candidate.key,
                asset_id=candidate.asset_id,
                reason="rejected in review",
            )
        except coverage.CoverageError as exc:
            QMessageBox.warning(self, "Cannot reject this video", str(exc))
            return
        self.state.message(f"Rejected {candidate.label} for this project")
        self._after_change()

    def restore_candidate(self) -> None:
        candidate = self.selected_candidate()
        if candidate is None:
            return
        coverage.restore_candidate(
            self.state.conn, self.state.project_id, candidate.key, asset_id=candidate.asset_id
        )
        self.state.message(f"Restored {candidate.label}")
        self._after_change()

    def clear_chapter(self) -> None:
        identity = self._identity()
        if identity is None:
            return
        if coverage.unassign(
            self.state.conn, self.state.project_id,
            pattern=identity[0], handbook=identity[1], chapter=identity[2],
        ):
            self.state.message(f"Chapter {identity[2]} now has no selected video")
        self._after_change()

    def _after_change(self) -> None:
        self.player.pause()
        self.reload()
        self.state.notify_changed()

    # ------------------------------------------------------------------ layout
    def reset_layout(self) -> None:
        """Return this workspace's dividers to their sane defaults."""
        self.layout_group.reset()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        if watched is getattr(self, "candidate_table", None) and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self.play_selected()
                return True
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------ totals / export
    def edit_totals(self) -> None:
        if not self.state.project_id:
            return
        current = coverage.chapter_totals(self.state.conn, self.state.project_id)
        dialog = ChapterTotalsDialog(self, brutal=current["brutal"], recovery=current["recovery"])
        if dialog.exec() != QDialog.Accepted:
            return
        coverage.set_chapter_total(self.state.conn, self.state.project_id, "brutal", dialog.brutal.value())
        coverage.set_chapter_total(self.state.conn, self.state.project_id, "recovery", dialog.recovery.value())
        self.reload()

    def export_manifest(self) -> None:
        if not self.state.project_id:
            return
        build = manifest.build_manifest(self.state.conn, self.state.project_id)
        payload = build.payload
        problems = manifest.validate_manifest(payload)
        if problems:
            QMessageBox.warning(self, "Manifest is not valid", "\n".join(problems[:8]))
            return
        default = str(Path.home() / f"{payload['project']['slug']}-video-manifest.json")
        path, _filter = QFileDialog.getSaveFileName(self, "Export manifest", default, "JSON (*.json)")
        if not path:
            return
        try:
            manifest.write_manifest(path, payload)
        except (OSError, manifest.ManifestError) as exc:
            QMessageBox.warning(self, "Export failed", str(exc))
            return
        manifest.remember(self.state.conn, self.state.project_id, payload)
        self.state.message(
            f"Exported {payload['summary']['assignments']} approved assignment(s) to {Path(path).name}"
        )
        self.hint.setText(
            f"Exported {payload['summary']['assignments']} assignment(s) · "
            f"{payload['summary']['skipped']} skipped"
        )

    def shutdown(self) -> None:
        self.layout_group.save()
        try:
            self.remote.shutdown()
        except (AttributeError, RuntimeError):
            pass
        self.player.stop()
