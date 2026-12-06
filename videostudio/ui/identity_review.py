"""Identity review workspace: make every unresolved identity a human decision.

The dialog is part of the Coverage page, not a separate tool. It shows one group per unresolved
identity (a raw filename code, a chapter the manuscript does not have, an ambiguous handbook
code, or an otherwise unplaced clip) with the evidence the resolver used, the real manuscript
heading, a playable preview, and explicit actions.

The separation this module protects
-----------------------------------
Confirming an identity resolves *which* pattern/handbook/chapter a clip is. It does not select
that clip for a chapter, does not mark playback verified, and does not approve anything. Those
remain three later actions on the chapter matrix. Recording a decision never rewrites a filename
or a manuscript.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import identity, r2 as r2_config
from .player import VideoPlayer
from .remote_preview import RemotePreview
from .state import AppState

GROUP_COLUMNS = ("Kind", "Identity", "Clips", "Status")
KIND_LABELS = {
    "pattern": "Pattern code",
    "chapter": "Chapter",
    "handbook": "Handbook",
    "clip": "Clip",
}
KIND_ORDER = ("chapter", "handbook", "pattern", "clip")


def _kind_rank(kind: str) -> int:
    return KIND_ORDER.index(kind) if kind in KIND_ORDER else len(KIND_ORDER)


class IdentityReviewDialog(QDialog):
    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.setWindowTitle("Identity review")
        self.setObjectName("IdentityReview")
        # 1366×768 is the smallest supported screen; the dialog is sized to leave the window
        # frame and task bar visible and never grows past it.
        self.resize(1320, 730)
        self.setMinimumSize(1180, 660)
        self._items: list[dict] = []
        self._catalogue: list[dict] = []
        self._current: dict | None = None
        self._registry = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Identity review")
        title.setObjectName("Title")
        header.addWidget(title)
        self.summary = QLabel("")
        self.summary.setObjectName("Subtitle")
        self.summary.setWordWrap(True)
        header.addWidget(self.summary, 1)
        self.registry_button = QPushButton("Load registry…")
        self.registry_button.setToolTip(
            "Read the website's manuscript folder (content-import/pattern-handbooks). "
            "Without it, patterns and chapter headings cannot be offered."
        )
        self.registry_button.clicked.connect(self.load_registry)
        header.addWidget(self.registry_button)
        layout.addLayout(header)

        self.registry_note = QLabel("")
        self.registry_note.setObjectName("Meta")
        self.registry_note.setWordWrap(True)
        layout.addWidget(self.registry_note)

        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("Show"))
        self.kind_combo = QComboBox()
        self.kind_combo.addItem("All unresolved", "")
        for kind in KIND_ORDER:
            self.kind_combo.addItem(f"{KIND_LABELS[kind]}s", kind)
        self.kind_combo.currentIndexChanged.connect(lambda _i: self._fill_table())
        toolbar.addWidget(self.kind_combo)
        self.manual_only = QCheckBox("Needs manual review only")
        self.manual_only.toggled.connect(lambda _c: self._fill_table())
        toolbar.addWidget(self.manual_only)
        toolbar.addStretch(1)
        self.hint = QLabel(
            "A decision fixes an identity. Selecting and approving the chapter video stay separate."
        )
        self.hint.setObjectName("Meta")
        toolbar.addWidget(self.hint)
        layout.addLayout(toolbar)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_list())
        splitter.addWidget(self._build_detail())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        splitter.setSizes([480, 820])
        layout.addWidget(splitter, 1)

        buttons = QHBoxLayout()
        self.history_label = QLabel("Decision history (a newer decision replaces the governing one)")
        self.history_label.setObjectName("Meta")
        buttons.addWidget(self.history_label)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self.reload()

    # ------------------------------------------------------------------ widgets
    def _build_list(self) -> QWidget:
        panel = QWidget()
        box = QVBoxLayout(panel)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(4)
        self.table = QTableWidget(0, len(GROUP_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(GROUP_COLUMNS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._item_selected)
        box.addWidget(self.table, 1)
        return panel

    def _build_detail(self) -> QWidget:
        panel = QWidget()
        box = QVBoxLayout(panel)
        box.setContentsMargins(8, 0, 0, 0)
        box.setSpacing(5)

        # Metadata can be long (paths, chapter headings, evidence), so it scrolls inside its own
        # pane instead of pushing the playback controls below the 768-pixel window edge.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumHeight(150)
        inner = QWidget()
        inner_box = QVBoxLayout(inner)
        inner_box.setContentsMargins(0, 0, 6, 0)
        inner_box.setSpacing(4)

        self.detail_title = QLabel("Select an unresolved identity")
        self.detail_title.setWordWrap(True)
        self.detail_title.setObjectName("Subtitle")
        inner_box.addWidget(self.detail_title)

        self.original = QLabel("")
        self.original.setWordWrap(True)
        self.original.setObjectName("Meta")
        self.original.setTextInteractionFlags(Qt.TextSelectableByMouse)
        inner_box.addWidget(self.original)

        self.manuscript = QPlainTextEdit()
        self.manuscript.setObjectName("Diagnostics")
        self.manuscript.setReadOnly(True)
        self.manuscript.setFixedHeight(62)
        self.manuscript.setPlainText("No manuscript loaded.")
        inner_box.addWidget(self.manuscript)

        # The last evidence line is the verdict ("Needs manual review"), so it is also shown as
        # its own badge instead of relying on the reader scrolling to the end of a text pane.
        self.review_flag = QLabel("Needs manual review — the evidence cannot choose a cause.")
        self.review_flag.setObjectName("Meta")
        self.review_flag.setWordWrap(True)
        self.review_flag.setVisible(False)
        inner_box.addWidget(self.review_flag)

        evidence_row = QHBoxLayout()
        evidence_row.setSpacing(6)
        evidence_box = QVBoxLayout()
        evidence_box.setSpacing(2)
        evidence_box.addWidget(QLabel("Evidence and reason"))
        self.evidence = QPlainTextEdit()
        self.evidence.setObjectName("Diagnostics")
        self.evidence.setReadOnly(True)
        self.evidence.setFixedHeight(64)
        evidence_box.addWidget(self.evidence)
        evidence_row.addLayout(evidence_box, 3)
        side = QVBoxLayout()
        side.setSpacing(2)
        side.addWidget(QLabel("Clip in this group"))
        self.clip_combo = QComboBox()
        self.clip_combo.setMinimumWidth(240)
        self.clip_combo.currentIndexChanged.connect(lambda _i: self._clip_selected())
        side.addWidget(self.clip_combo)
        self.availability = QLabel("")
        self.availability.setObjectName("Meta")
        self.availability.setWordWrap(True)
        side.addWidget(self.availability)
        side.addStretch(1)
        evidence_row.addLayout(side, 2)
        inner_box.addLayout(evidence_row)
        inner_box.addStretch(1)

        scroll.setWidget(inner)
        box.addWidget(scroll, 1)

        self.player = VideoPlayer(self)
        self.player.setMinimumSize(240, 126)
        self.player.setMaximumHeight(134)
        box.addWidget(self.player)
        self.remote = RemotePreview(self.player, self.state, self._preview_settings, self)
        self.remote.failed.connect(self._remote_failed)

        choose = QHBoxLayout()
        choose.setSpacing(6)
        choose.addWidget(QLabel("Identity"))
        self.pattern_combo = QComboBox()
        self.pattern_combo.setMinimumWidth(180)
        self.pattern_combo.setEditable(True)
        self.pattern_combo.setInsertPolicy(QComboBox.NoInsert)
        self.pattern_combo.currentIndexChanged.connect(lambda _i: self._pattern_changed())
        choose.addWidget(self.pattern_combo, 2)
        self.handbook_combo = QComboBox()
        self.handbook_combo.currentIndexChanged.connect(lambda _i: self._handbook_changed())
        choose.addWidget(self.handbook_combo, 1)
        self.chapter_combo = QComboBox()
        self.chapter_combo.setMinimumWidth(190)
        choose.addWidget(self.chapter_combo, 2)
        box.addLayout(choose)

        self.suggestion_row = QWidget()
        suggestion_row = QHBoxLayout(self.suggestion_row)
        suggestion_row.setContentsMargins(0, 0, 0, 0)
        suggestion_row.setSpacing(6)
        suggestion_row.addWidget(QLabel("Suggestion"))
        self.suggestion_combo = QComboBox()
        self.suggestion_combo.setMinimumWidth(220)
        suggestion_row.addWidget(self.suggestion_combo, 1)
        self.confirm_suggestion_button = QPushButton("Confirm suggestion")
        self.confirm_suggestion_button.setToolTip(
            "Record the proposed identity exactly as shown. Nothing is selected or approved."
        )
        self.confirm_suggestion_button.clicked.connect(self.confirm_suggestion)
        suggestion_row.addWidget(self.confirm_suggestion_button)
        box.addWidget(self.suggestion_row)

        note_row = QHBoxLayout()
        note_row.setSpacing(6)
        note_row.addWidget(QLabel("Why / evidence"))
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText(
            "Optional: what you compared (chapter heading, watched clip, folder note)"
        )
        note_row.addWidget(self.note_edit, 1)
        box.addLayout(note_row)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.confirm_chosen = QPushButton("Confirm chosen identity")
        self.confirm_chosen.setObjectName("Primary")
        self.confirm_chosen.setToolTip("Resolve to the identity in the three menus above")
        self.confirm_chosen.clicked.connect(self.confirm_choice)
        actions.addWidget(self.confirm_chosen)
        self.reject_button = QPushButton("Reject suggestion")
        self.reject_button.clicked.connect(self.reject_suggestion)
        actions.addWidget(self.reject_button)
        self.leave_button = QPushButton("Leave unresolved")
        self.leave_button.clicked.connect(self.leave_unresolved)
        actions.addWidget(self.leave_button)
        self.unrelated_button = QPushButton("Not handbook footage")
        self.unrelated_button.setToolTip(
            "Exclude this clip from chapter work. The file, the row and the history stay."
        )
        self.unrelated_button.clicked.connect(self.mark_unrelated)
        actions.addWidget(self.unrelated_button)
        actions.addStretch(1)
        box.addLayout(actions)

        self.history = QPlainTextEdit()
        self.history.setObjectName("Diagnostics")
        self.history.setReadOnly(True)
        self.history.setFixedHeight(32)
        box.addWidget(self.history)
        return panel

    # ------------------------------------------------------------------ data
    def reload(self) -> None:
        if not self.state.project_id:
            self.summary.setText("Open a project first.")
            self._items = []
            self._fill_table()
            return
        self._registry = identity.stored_registry(self.state.conn)
        if self._registry is None:
            self.registry_note.setText(
                "No manuscript registry is loaded, so canonical patterns and chapter headings "
                "cannot be offered. Load the website's pattern-handbooks folder first."
            )
        else:
            self.registry_note.setText(
                f"Registry: {len(self._registry.handbooks)} handbooks from "
                f"{self._registry.source or 'the stored snapshot'}."
            )
        self._catalogue = identity.pattern_catalogue(self._registry) if self._registry else []
        self._items = (
            identity.review_items(self.state.conn, self.state.project_id, self._registry)
            if self._registry
            else []
        )
        summary = (
            identity.review_summary(self.state.conn, self.state.project_id, self._registry)
            if self._registry
            else {"unresolved_before": 0, "unresolved_after": 0, "resolved": 0, "clips": 0,
                  "unrelated": 0, "decided": 0}
        )
        self.summary.setText(
            f"Unresolved clips: {summary['unresolved_before']} before decisions → "
            f"{summary['unresolved_after']} now · {len(self._items)} group(s) · "
            f"{summary['resolved']:,} / {summary['clips']:,} clips resolved · "
            f"{summary.get('unrelated', 0)} marked not handbook footage"
        )
        self._fill_table()

    def _visible_items(self) -> list[dict]:
        wanted = self.kind_combo.currentData() or ""
        items = [item for item in self._items if not wanted or item["kind"] == wanted]
        if self.manual_only.isChecked():
            items = [item for item in items if item.get("needs_manual_review")]
        return sorted(items, key=lambda item: (_kind_rank(item["kind"]), -item["clips_count"], item["title"]))

    def _fill_table(self) -> None:
        items = self._visible_items()
        previous_key = self._current["key"] if self._current else ""
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(items))
            select_row = 0
            for index, item in enumerate(items):
                values = (
                    KIND_LABELS.get(item["kind"], item["kind"]),
                    item["title"],
                    str(item["clips_count"]),
                    item["status_label"] + (" · manual" if item.get("needs_manual_review") else ""),
                )
                for column, value in enumerate(values):
                    cell = QTableWidgetItem(value)
                    cell.setToolTip(value)
                    self.table.setItem(index, column, cell)
                if item["key"] == previous_key:
                    select_row = index
        finally:
            self.table.blockSignals(False)
        # Fixed widths for the narrow columns and a stretching identity column: no horizontal
        # scrollbar, and the status stays readable at 1366 pixels.
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 96)
        self.table.setColumnWidth(1, 198)
        self.table.setColumnWidth(2, 38)
        self.table.setColumnWidth(3, 140)
        if items:
            self.table.selectRow(select_row)
            # Rebuilding the table after a decision can leave `_current` pointing at a group that
            # no longer exists without emitting a selection change, so refresh the detail here.
            self._item_selected()
        else:
            self._current = None
            self.detail_title.setText("Nothing matches these filters")
            self.original.setText("")
            self.evidence.setPlainText("")
            self.manuscript.setPlainText("No unresolved identity in this filter.")
            self.clip_combo.clear()
            self.history.setPlainText("")

    def _item_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return
        items = self._visible_items()
        index = rows[0].row()
        if 0 <= index < len(items):
            self._show(items[index])

    def _show(self, item: dict) -> None:
        self._current = item
        self.detail_title.setText(item["title"])
        clips = item["clips"]
        path_lines = []
        for clip in clips[:2]:
            folder = str(Path(clip["path"]).parent) if clip.get("path") else "(no path)"
            if len(folder) > 74:
                folder = "…" + folder[-73:]
            path_lines.append(f"{clip['filename']}  ·  {folder}")
        if len(clips) > 2:
            path_lines.append(f"… and {len(clips) - 2} more file(s)")
        parsed = item["parsed"]
        self.original.setText(
            f"Parsed: pattern {parsed['pattern'] or '—'} · handbook {parsed['handbook'] or '—'} · "
            f"chapter {parsed['chapter'] or '—'}   |   " + "\n".join(path_lines)
        )
        manuscript = item.get("manuscript")
        if manuscript is None and item.get("suggestions") and self._registry:
            first = item["suggestions"][0]
            ref = identity.guide_ref(self._registry, first.get("guide_id") or "")
            manuscript = (
                {
                    "guide_id": ref.guide_id,
                    "slug": ref.slug,
                    "title": ref.title,
                    "version": ref.version,
                    "chapters": [
                        {"chapter": n, "title": ref.chapter_title(n)} for n in ref.chapters
                    ],
                    "extra_headings": list(ref.extra_headings),
                }
                if ref
                else None
            )
        if manuscript:
            lines = [
                f"{manuscript['title'] or manuscript['guide_id']} "
                f"({manuscript['slug']}.md, v{manuscript['version']})"
            ]
            lines += [
                f"Ch.{chapter['chapter']}: {chapter['title'] or '(untitled heading)'}"
                for chapter in manuscript["chapters"]
            ]
            if manuscript["extra_headings"]:
                lines.append("Non-chapter: " + "; ".join(manuscript["extra_headings"]))
            self.manuscript.setPlainText("\n".join(lines))
        else:
            self.manuscript.setPlainText("No matching manuscript for this identity.")
        self.evidence.setPlainText("\n".join(item["evidence"]) or item["reason"])
        self.review_flag.setVisible(bool(item.get("needs_manual_review")))

        self.clip_combo.blockSignals(True)
        try:
            self.clip_combo.clear()
            for clip in clips:
                self.clip_combo.addItem(
                    f"{clip['filename']} — {clip['status_label']}", clip["asset_id"]
                )
        finally:
            self.clip_combo.blockSignals(False)

        self.suggestion_combo.clear()
        for option in item["suggestions"]:
            label = self._option_label(option)
            self.suggestion_combo.addItem(label, option)
        self.confirm_suggestion_button.setEnabled(self.suggestion_combo.count() > 0)
        # Only pattern-code groups carry a proposal. Hiding the empty row keeps the metadata,
        # playback, identity menus and actions all visible at 768 pixels.
        self.suggestion_row.setVisible(self.suggestion_combo.count() > 0)
        if not self.suggestion_combo.count():
            self.confirm_suggestion_button.setToolTip(
                "No suggestion is supported by the evidence here; use the identity menus."
            )

        self._fill_identity_menus(item)
        self._clip_selected()
        self._load_history(item)

    def _option_label(self, option: dict) -> str:
        chapter = option.get("chapter")
        heading = f"Ch.{chapter}: {option.get('chapter_title') or '(untitled)'}" if chapter else "pattern only"
        return (
            f"{option.get('pattern_id')} · {option.get('handbook')} · {heading}"
            + (f"  ({option.get('note')})" if option.get("note") else "")
        )

    def _fill_identity_menus(self, item: dict) -> None:
        parsed = item["parsed"]
        pattern = parsed.get("pattern_id") or ""
        handbook = parsed.get("handbook") or ""
        chapter = parsed.get("chapter")
        if item["suggestions"]:
            first = item["suggestions"][0]
            pattern = pattern or first.get("pattern_id") or ""
            handbook = handbook or first.get("handbook") or ""
        self.pattern_combo.blockSignals(True)
        try:
            self.pattern_combo.clear()
            for entry in self._catalogue:
                self.pattern_combo.addItem(entry["pattern_id"], entry["pattern_id"])
            index = self.pattern_combo.findData(pattern)
            if index >= 0:
                self.pattern_combo.setCurrentIndex(index)
            elif pattern:
                self.pattern_combo.setEditText(pattern)
            else:
                self.pattern_combo.setCurrentIndex(-1)
        finally:
            self.pattern_combo.blockSignals(False)
        self._pattern_changed(preferred_handbook=handbook, preferred_chapter=chapter)

    def _pattern_entry(self) -> dict | None:
        pattern = self.pattern_combo.currentData() or self.pattern_combo.currentText().strip()
        for entry in self._catalogue:
            if entry["pattern_id"] == pattern:
                return entry
        return None

    def _pattern_changed(self, preferred_handbook: str = "", preferred_chapter=None) -> None:
        entry = self._pattern_entry()
        self.handbook_combo.blockSignals(True)
        try:
            self.handbook_combo.clear()
            if entry:
                for handbook in ("brutal", "recovery"):
                    if handbook in entry["guides"]:
                        self.handbook_combo.addItem(
                            "Satirical / Brutal" if handbook == "brutal" else "Recovery", handbook
                        )
                wanted = preferred_handbook or self.handbook_combo.currentData() or ""
                index = self.handbook_combo.findData(wanted)
                self.handbook_combo.setCurrentIndex(max(0, index))
        finally:
            self.handbook_combo.blockSignals(False)
        self._handbook_changed(preferred_chapter)

    def _handbook_changed(self, preferred_chapter=None) -> None:
        entry = self._pattern_entry()
        handbook = self.handbook_combo.currentData() or ""
        self.chapter_combo.blockSignals(True)
        try:
            self.chapter_combo.clear()
            guide = (entry or {}).get("guides", {}).get(handbook)
            # No chapter is preselected unless the evidence already named one: a menu that
            # silently defaults to chapter 1 would invite a wrong decision.
            self.chapter_combo.addItem("— no chapter chosen —", None)
            for chapter in (guide or {}).get("chapters", []):
                self.chapter_combo.addItem(
                    f"Ch.{chapter['chapter']}: {chapter['title'] or '(untitled)'}", chapter["chapter"]
                )
            index = self.chapter_combo.findData(int(preferred_chapter)) if preferred_chapter is not None else 0
            self.chapter_combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.chapter_combo.blockSignals(False)

    def _clip_selected(self) -> None:
        asset_id = self.clip_combo.currentData() or ""
        clip = next(
            (item for item in (self._current or {}).get("clips", []) if item["asset_id"] == asset_id),
            None,
        )
        if clip is None:
            self.availability.setText("")
            return
        self.availability.setText(clip.get("availability") or "")
        self._play(clip)
        self._load_history(self._current)

    def _play(self, clip: dict) -> None:
        if clip.get("playback_path") and Path(clip["playback_path"]).is_file():
            self.player.set_source(clip["playback_path"], autoplay=False, loop=False)
            return
        key = str(clip.get("r2_key") or "")
        if key:
            self.remote.load(key, autoplay=False)
            return
        self.player.pause()
        self.player.clear()

    def _preview_settings(self):
        settings, _prefix = r2_config.settings_for_project(
            self.state.conn, self.state.project_id or ""
        )
        return settings

    def _remote_failed(self, _key: str, message: str) -> None:
        """Remote preview failures are shown in the availability line, not silently swallowed."""
        self.availability.setText(message.splitlines()[0] if message else "Remote preview failed")

    def _subjects(self) -> list[tuple[str, str]]:
        if not self._current:
            return []
        if self._current["subject_kind"] == "code":
            return [("code", self._current["subject_id"])]
        asset_id = self.clip_combo.currentData() or self._current["subject_id"]
        return [("asset", asset_id)]

    def _load_history(self, item: dict | None) -> None:
        if not item or not self.state.project_id:
            return
        lines = []
        for kind, subject in self._subjects():
            for event in identity.decision_history(
                self.state.conn, self.state.project_id, subject_kind=kind, subject_id=subject, limit=6
            ):
                target = " ".join(
                    str(part)
                    for part in (
                        event.get("pattern_id"),
                        event.get("handbook"),
                        f"ch.{event['chapter']}" if event.get("chapter") else "",
                    )
                    if part
                )
                stamp = str(event.get("created_at") or "").replace("T", " ")[:16]
                lines.append(
                    f"{stamp}  {identity.DECISION_LABELS.get(event['action'], event['action'])}"
                    + (f" → {target}" if target else "")
                    + (f"  ({event['note']})" if event.get("note") else "")
                )
        self.history.setPlainText(
            "\n".join(lines) if lines else "No decision recorded for this item yet."
        )

    # ------------------------------------------------------------------ actions
    def _evidence_text(self) -> str:
        note = self.note_edit.text().strip()
        filenames = ", ".join(clip["filename"] for clip in (self._current or {}).get("clips", [])[:2])
        base = f"Coverage identity review of {filenames or 'this group'}"
        return f"{base} — {note}" if note else base

    def _record(self, action: str, *, pattern: str = "", handbook: str = "", chapter=None) -> None:
        if not self._current or not self.state.project_id:
            return
        try:
            for kind, subject in self._subjects():
                identity.record_decision(
                    self.state.conn,
                    self.state.project_id,
                    subject_kind=kind,
                    subject_id=subject,
                    action=action,
                    pattern_id=pattern,
                    handbook=handbook,
                    chapter=chapter,
                    evidence=self._evidence_text(),
                    note=self.note_edit.text().strip(),
                )
        except ValueError as exc:
            QMessageBox.warning(self, "Cannot record that decision", str(exc))
            return
        self._after_decision()

    def _after_decision(self) -> None:
        self.player.pause()
        self.note_edit.clear()
        self.state.notify_changed()
        self.reload()

    def confirm_suggestion(self) -> None:
        option = self.suggestion_combo.currentData()
        if not option:
            return
        if self._current and self._current["subject_kind"] == "code":
            # A code maps to a canonical pattern for every clip that carries it. Record the alias
            # (which survives future imports) and the equivalent decision row.
            try:
                identity.confirm_alias(
                    self.state.conn,
                    self._registry,
                    self._current["subject_id"],
                    option["pattern_id"],
                    self._evidence_text(),
                )
            except ValueError as exc:
                QMessageBox.warning(self, "Cannot confirm that pattern", str(exc))
                return
        self._record(
            "confirm" if not option.get("handbook") else "select",
            pattern=option.get("pattern_id") or "",
            handbook=option.get("handbook") or "",
            chapter=option.get("chapter"),
        )
        self.state.message(f"Identity confirmed: {option.get('pattern_id')}")

    def set_choice(self, pattern: str, handbook: str = "", chapter: int | None = None) -> None:
        """Programmatic selection (used by tests and screenshots): set the three menus."""
        index = self.pattern_combo.findData(pattern)
        if index >= 0:
            self.pattern_combo.setCurrentIndex(index)
        else:
            self.pattern_combo.setEditText(pattern)
            self._pattern_changed(preferred_handbook=handbook, preferred_chapter=chapter)
        self._pattern_changed(preferred_handbook=handbook, preferred_chapter=chapter)
        handbook_index = self.handbook_combo.findData(handbook)
        if handbook_index >= 0:
            self.handbook_combo.setCurrentIndex(handbook_index)
        self._handbook_changed(chapter)

    def chosen(self) -> tuple[str, str, int | None]:
        pattern = self.pattern_combo.currentData() or self.pattern_combo.currentText().strip()
        handbook = self.handbook_combo.currentData() or ""
        chapter = self.chapter_combo.currentData()
        return str(pattern), str(handbook), int(chapter) if chapter not in (None, "") else None

    def confirm_choice(self) -> None:
        pattern, handbook, chapter = self.chosen()
        if not pattern:
            QMessageBox.information(self, "Pick an identity", "Choose a canonical pattern first.")
            return
        if self._current and self._current["subject_kind"] == "asset" and chapter is None:
            QMessageBox.information(
                self,
                "Pick a chapter",
                "Choose the chapter this clip belongs to, or use \"Leave unresolved\" if you "
                "are not ready to decide.",
            )
            return
        if self._current and self._current["subject_kind"] == "asset" and not handbook:
            QMessageBox.information(self, "Pick a handbook", "Choose brutal or recovery.")
            return
        if self._current and self._current["subject_kind"] == "code":
            try:
                identity.confirm_alias(
                    self.state.conn,
                    self._registry,
                    self._current["subject_id"],
                    pattern,
                    self._evidence_text(),
                )
            except ValueError as exc:
                QMessageBox.warning(self, "Cannot confirm that pattern", str(exc))
                return
        self._record("select", pattern=pattern, handbook=handbook, chapter=chapter)
        target = " · ".join(part for part in (pattern, handbook, f"ch.{chapter}" if chapter else "") if part)
        self.state.message(f"Identity recorded: {target}")

    def reject_suggestion(self) -> None:
        self._record("reject")
        self.state.message("Suggestion rejected; the clip stays unresolved")

    def leave_unresolved(self) -> None:
        self._record("leave")
        self.state.message("Left unresolved — nothing about this clip changed")

    def mark_unrelated(self) -> None:
        self._record("unrelated")
        self.state.message("Marked as not handbook footage")

    def load_registry(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Website pattern-handbooks folder", str(Path.home())
        )
        if not folder:
            return
        try:
            registry = identity.load_registry(folder)
            if not registry.handbooks:
                raise ValueError("no manuscripts with a brutal/recovery contentType were found")
            identity.store_registry(self.state.conn, registry)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Cannot load that folder", str(exc))
            return
        self.state.message(f"Registry loaded: {len(registry.handbooks)} handbooks")
        self._current = None
        self.reload()

    def shutdown(self) -> None:
        self.player.stop()


__all__ = ["IdentityReviewDialog"]
