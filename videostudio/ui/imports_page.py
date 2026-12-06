"""Imports page: register folders, run imports in the background, review conflicts."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import db, importer, library
from ..paths import toolchain
from .layout import SplitterWorkspace
from .state import AppState


class ImportWorker(QThread):
    progress = Signal(str, int, int, str)
    finished_with = Signal(dict)

    def __init__(
        self,
        db_path: Path,
        project_id: str,
        root_ids: list[str],
        hash_media: bool,
        fingerprint: bool,
        workers: int,
    ) -> None:
        super().__init__()
        self.db_path = db_path
        self.project_id = project_id
        self.root_ids = root_ids
        self.hash_media = hash_media
        self.fingerprint = fingerprint
        self.workers = workers
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:  # noqa: D102
        payload: dict[str, object] = {"status": "ok", "errors": [], "new": 0, "updated": 0, "skipped": 0, "conflicts": 0}
        try:
            conn = db.open_database(self.db_path)
        except Exception as exc:  # pragma: no cover - defensive
            self.finished_with.emit({"status": "failed", "errors": [str(exc)]})
            return
        try:
            options = importer.ImportOptions(
                project_id=self.project_id,
                hash_media=self.hash_media,
                fingerprint=self.fingerprint,
                workers=self.workers,
                toolchain=toolchain(),
            )
            for root_id in self.root_ids:
                if self._cancelled:
                    payload["status"] = "cancelled"
                    break
                worker = importer.Importer(conn, options)
                stats = worker.run(root_id, progress=lambda phase, done, total, detail: self.progress.emit(phase, done, total, detail))
                payload["new"] = int(payload["new"]) + stats.assets_new
                payload["updated"] = int(payload["updated"]) + stats.assets_updated
                payload["skipped"] = int(payload["skipped"]) + stats.assets_skipped
                payload["conflicts"] = int(payload["conflicts"]) + stats.conflicts
                payload["errors"].extend(stats.errors[:10])  # type: ignore[union-attr]
                payload["duration"] = round(stats.duration_s, 1)
        except Exception as exc:  # pragma: no cover - defensive
            payload["status"] = "failed"
            payload["errors"].append(str(exc))  # type: ignore[union-attr]
        finally:
            conn.close()
        self.finished_with.emit(payload)


class ImportsPage(QWidget):
    conflicts_changed = Signal()

    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self.worker: ImportWorker | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 12)
        root.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel("Imports")
        title.setObjectName("Title")
        header.addWidget(title)
        self.summary = QLabel("")
        self.summary.setObjectName("Subtitle")
        header.addWidget(self.summary)
        header.addStretch(1)
        root.addLayout(header)

        sources = QGroupBox("Source folders (imported read-only)")
        sources_layout = QVBoxLayout(sources)
        self.roots_table = QTableWidget(0, 4)
        self.roots_table.setHorizontalHeaderLabels(["Folder", "Batches", "Clips", "Last scan"])
        self.roots_table.horizontalHeader().setStretchLastSection(True)
        self.roots_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.roots_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.roots_table.verticalHeader().setVisible(False)
        sources_layout.addWidget(self.roots_table, 1)

        options = QHBoxLayout()
        self.hash_box = QCheckBox("Detect byte-identical duplicates (SHA-256)")
        self.hash_box.setChecked(True)
        options.addWidget(self.hash_box)
        self.fingerprint_box = QCheckBox("Perceptual fingerprints (slower)")
        options.addWidget(self.fingerprint_box)
        options.addWidget(QLabel("Workers"))
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 8)
        self.workers_spin.setValue(3)
        options.addWidget(self.workers_spin)
        options.addStretch(1)
        sources_layout.addLayout(options)

        buttons = QHBoxLayout()
        add = QPushButton("Add folder…")
        add.setObjectName("Primary")
        add.clicked.connect(self.add_folder)
        buttons.addWidget(add)
        self.import_button = QPushButton("Import now")
        self.import_button.clicked.connect(self.start_import)
        buttons.addWidget(self.import_button)
        remove = QPushButton("Remove from catalog")
        remove.clicked.connect(self.remove_root)
        buttons.addWidget(remove)
        buttons.addStretch(1)
        sources_layout.addLayout(buttons)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.progress.setMinimumHeight(16)
        sources_layout.addWidget(self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(90)
        sources_layout.addWidget(self.log)
        sources.setMinimumHeight(190)

        conflicts = QGroupBox("Review queue")
        conflicts_layout = QVBoxLayout(conflicts)
        self.conflict_table = QTableWidget(0, 4)
        self.conflict_table.setHorizontalHeaderLabels(["Severity", "Kind", "Finding", "Subject"])
        self.conflict_table.horizontalHeader().setStretchLastSection(True)
        self.conflict_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.conflict_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.conflict_table.verticalHeader().setVisible(False)
        self.conflict_table.itemSelectionChanged.connect(self._conflict_selected)
        conflicts_layout.addWidget(self.conflict_table, 1)
        self.conflict_detail = QLabel("Select a finding to see details.")
        self.conflict_detail.setObjectName("Meta")
        self.conflict_detail.setWordWrap(True)
        conflicts_layout.addWidget(self.conflict_detail)
        row = QHBoxLayout()
        dismiss = QPushButton("Dismiss selected")
        dismiss.clicked.connect(self.dismiss_conflict)
        row.addWidget(dismiss)
        forget = QPushButton("Dismiss all shown")
        forget.clicked.connect(self.dismiss_all)
        row.addWidget(forget)
        row.addStretch(1)
        conflicts_layout.addLayout(row)
        conflicts.setMinimumHeight(170)

        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.setObjectName("ImportsSplitter")
        self.splitter.addWidget(sources)
        self.splitter.addWidget(conflicts)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([420, 300])
        root.addWidget(self.splitter, 1)
        self.layout_group = SplitterWorkspace(
            self, state, "imports", {"main": self.splitter}, defaults={"main": [420, 300]}
        )

        self.state.hub.project_changed.connect(lambda _pid: self.reload())
        self.state.hub.library_changed.connect(self.reload)

    # ------------------------------------------------------------------ data
    def reset_layout(self) -> None:
        """Restore the default sources/review-queue split."""
        self.layout_group.reset()

    def reload(self) -> None:
        roots = [row for row in self.state.conn.execute("SELECT * FROM source_root WHERE project_id = ? ORDER BY added_at", (self.state.project_id,))]
        self.roots_table.setRowCount(len(roots))
        for index, row in enumerate(roots):
            batches = self.state.conn.execute(
                "SELECT COUNT(*) c FROM source_batch WHERE root_id = ?", (row["id"],)
            ).fetchone()["c"]
            clips = self.state.conn.execute(
                "SELECT COUNT(*) c FROM asset a JOIN source_batch b ON b.id = a.batch_id WHERE b.root_id = ?",
                (row["id"],),
            ).fetchone()["c"]
            cells = [row["path"], str(batches), str(clips), row["last_scan_at"] or "never"]
            for column, value in enumerate(cells):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setData(Qt.UserRole, row["id"])
                self.roots_table.setItem(index, column, item)
        if roots:
            self.roots_table.selectRow(0)

        findings = library.conflicts(self.state.conn)
        self.conflict_table.setRowCount(len(findings))
        for index, row in enumerate(findings):
            cells = [row["severity"], row["kind"], row["summary"], row["asset_filename"] or row["batch_label"] or ""]
            for column, value in enumerate(cells):
                item = QTableWidgetItem(str(value))
                if column == 0:
                    item.setData(Qt.UserRole, row["id"])
                    item.setData(Qt.UserRole + 1, row["detail"])
                self.conflict_table.setItem(index, column, item)
        self.summary.setText(f"{len(findings)} open finding(s)")
        self.conflict_table.resizeColumnsToContents()

    def _conflict_selected(self) -> None:
        items = self.conflict_table.selectedItems()
        if not items:
            return
        row = items[0].row()
        first = self.conflict_table.item(row, 0)
        detail = first.data(Qt.UserRole + 1) if first else ""
        summary = self.conflict_table.item(row, 2)
        self.conflict_detail.setText(f"{summary.text() if summary else ''}\n{detail or ''}")

    # ------------------------------------------------------------------ actions
    def add_folder(self) -> None:
        if not self.state.project_id:
            QMessageBox.warning(self, "No project", "Create or select a project first.")
            return
        path = QFileDialog.getExistingDirectory(self, "Choose a folder of batches or clips", str(Path.home()))
        if not path:
            return
        root = db.add_root(self.state.conn, self.state.project_id, path)
        self.log.appendPlainText(f"Added {root['path']}")
        self.reload()
        self.state.message("Folder added — importing now")
        self.start_import(root_ids=[root["id"]])

    def start_import(self, root_ids: list[str] | None = None) -> None:
        if self.worker is not None:
            QMessageBox.information(self, "Import running", "An import is already running.")
            return
        if not self.state.project_id:
            return
        if root_ids is None:
            row = self.roots_table.currentRow()
            if row >= 0:
                item = self.roots_table.item(row, 0)
                root_ids = [item.data(Qt.UserRole)] if item else []
            if not root_ids:
                root_ids = [
                    r["id"]
                    for r in self.state.conn.execute(
                        "SELECT id FROM source_root WHERE project_id = ?", (self.state.project_id,)
                    )
                ]
        if not root_ids:
            QMessageBox.information(self, "No folders", "Add a source folder first.")
            return
        self.worker = ImportWorker(
            self.state.db_path,
            self.state.project_id,
            list(root_ids),
            self.hash_box.isChecked(),
            self.fingerprint_box.isChecked(),
            self.workers_spin.value(),
        )
        self.worker.progress.connect(self._on_progress)
        self.worker.finished_with.connect(self._on_finished)
        self.import_button.setEnabled(False)
        self.progress.setValue(0)
        self.log.appendPlainText("Import started — files are only read, never modified.")
        self.worker.start()

    def _on_progress(self, phase: str, done: int, total: int, detail: str) -> None:
        if total:
            self.progress.setValue(int(done / total * 100))
        if detail:
            self.log.appendPlainText(f"[{phase}] {done}/{total} {detail}")

    def _on_finished(self, payload: dict) -> None:
        self.worker = None
        self.import_button.setEnabled(True)
        self.progress.setValue(100 if payload.get("status") == "ok" else 0)
        self.log.appendPlainText(
            f"Finished: {payload.get('new')} new, {payload.get('updated')} updated, "
            f"{payload.get('skipped')} unchanged, {payload.get('conflicts')} findings"
        )
        for error in payload.get("errors") or []:
            self.log.appendPlainText(f"! {error}")
        self.state.message("Import finished")
        self.reload()
        self.conflicts_changed.emit()
        self.state.notify_changed()

    def dismiss_conflict(self) -> None:
        row = self.conflict_table.currentRow()
        if row < 0:
            return
        item = self.conflict_table.item(row, 0)
        if item:
            library.resolve_conflict(self.state.conn, item.data(Qt.UserRole), "dismissed")
            self.reload()
            self.conflicts_changed.emit()

    def dismiss_all(self) -> None:
        for index in range(self.conflict_table.rowCount()):
            item = self.conflict_table.item(index, 0)
            if item:
                library.resolve_conflict(self.state.conn, item.data(Qt.UserRole), "dismissed")
        self.reload()
        self.conflicts_changed.emit()

    def remove_root(self) -> None:
        row = self.roots_table.currentRow()
        if row < 0:
            return
        item = self.roots_table.item(row, 0)
        if not item:
            return
        root_id = item.data(Qt.UserRole)
        confirm = QMessageBox.question(
            self,
            "Remove folder",
            "Remove this folder from the catalog?\n\nFiles on disk are never deleted; review edits for its clips are also removed.",
        )
        if confirm != QMessageBox.Yes:
            return
        with db.transaction(self.state.conn):
            self.state.conn.execute("DELETE FROM source_root WHERE id = ?", (root_id,))
            db.audit(self.state.conn, "root.removed", root_id, {})
        self.reload()
        self.state.notify_changed()
