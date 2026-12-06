"""R2 page: browse the Cloudflare R2 bucket, sync, upload, link and publish.

The page never deletes or renames remote objects. Overwriting an existing
remote object requires explicit confirmation, and publishing to the website is
a separate step from uploading (approval alone publishes nothing).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import db, library, manifest as manifest_lib, playback, r2 as r2_config, website
from ..r2 import CanceledError, HandbookRef, canonical_key
from .layout import SplitterWorkspace
from .player import VideoPlayer
from .remote_preview import RemotePreview
from .state import AppState

COLUMNS = ("Key", "Size", "Modified", "Handbook", "Chapter", "Ver", "Match", "Website")
PREFIX_ROLE = Qt.UserRole + 3


def _slugify_pattern(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return re.sub(r"-{2,}", "-", slug)


def _handbook_kind(guide: str) -> str:
    lowered = (guide or "").lower()
    if "brutal" in lowered:
        return "brutal"
    if "recovery" in lowered:
        return "recovery"
    return ""


@dataclass
class _TransferItem:
    direction: str  # "upload" | "download"
    asset_id: str
    local_path: str
    r2_key: str
    label: str


class SyncWorker(QThread):
    """List the bucket and reconcile it against the catalogue (read-only)."""

    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, db_path: Path, project_id: str = "", parent=None) -> None:
        super().__init__(parent)
        self.db_path = Path(db_path)
        self.project_id = project_id

    def run(self) -> None:  # noqa: D102 - QThread API
        conn = None
        try:
            conn = db.open_database(self.db_path)
            settings, prefix = r2_config.settings_for_project(conn, self.project_id)
            client = r2_config.R2Client(settings)
            objects = client.list_handbook_objects(prefix)
            report = r2_config.reconcile_objects(
                conn, objects, bucket=settings.bucket, project_id=self.project_id
            )
            db.audit(conn, "r2.sync", "", {"total": report.total, "matched": report.matched})
            summary = {
                "total": report.total,
                "matched": report.matched,
                "unmatched": report.unmatched,
                "ambiguous": report.ambiguous,
                "conflicts": report.conflicts,
                "remote_only": report.remote_only,
            }
        except Exception as exc:  # noqa: BLE001 - every failure belongs in the UI
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        self.finished_ok.emit(summary)


class ScanWorker(QThread):
    """Recursively list one prefix (every page) without touching the catalogue."""

    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        db_path: Path,
        project_id: str,
        bucket: str,
        prefix: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db_path = Path(db_path)
        self.project_id = project_id
        self.bucket = bucket
        self.prefix = prefix

    def run(self) -> None:  # noqa: D102 - QThread API
        conn = None
        try:
            conn = db.open_database(self.db_path)
            settings, _project_prefix = r2_config.settings_for_project(conn, self.project_id)
            if self.bucket:
                settings.bucket = self.bucket
            client = r2_config.R2Client(settings)
            scan = client.scan_prefix(self.prefix)
        except Exception as exc:  # noqa: BLE001 - report, never pretend a scan succeeded
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self.finished_ok.emit(scan)


class BucketListWorker(QThread):
    """Ask the account which buckets these credentials may see. Optional and permission-gated."""

    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, db_path: Path, project_id: str, parent=None) -> None:
        super().__init__(parent)
        self.db_path = Path(db_path)
        self.project_id = project_id

    def run(self) -> None:  # noqa: D102 - QThread API
        conn = None
        try:
            conn = db.open_database(self.db_path)
            settings, _prefix = r2_config.settings_for_project(conn, self.project_id)
            names = r2_config.R2Client(settings).list_buckets()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self.finished_ok.emit(names)


class TransferWorker(QThread):
    """Upload/download a batch sequentially with progress, retry and cancel."""

    progress = Signal(int, int, str)  # done, total, current label
    file_progress = Signal(int, int)  # bytes sent, bytes total for the current file
    log = Signal(str)
    finished_ok = Signal(object)  # {"done": n, "failed": [(label, error)]}
    failed = Signal(str)

    def __init__(
        self,
        db_path: Path,
        items: list[_TransferItem],
        *,
        overwrite: bool = False,
        project_id: str = "",
        owner: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db_path = Path(db_path)
        self.items = items
        self.overwrite = overwrite
        self.project_id = project_id
        self.owner = owner or db.current_owner("r2-transfer")
        self._cancel = False
        self._last_lease_refresh = 0.0

    def cancel(self) -> None:
        self._cancel = True
        self.requestInterruption()

    def _canceled(self) -> bool:
        return self._cancel or self.isInterruptionRequested()

    def run(self) -> None:  # noqa: D102 - QThread API
        conn = None
        try:
            conn = db.open_database(self.db_path)
            settings, _prefix = r2_config.settings_for_project(conn, self.project_id)
            client = r2_config.R2Client(settings)
            failures: list[tuple[str, str]] = []
            done = 0
            for index, item in enumerate(self.items):
                if self._canceled():
                    break
                self.progress.emit(index, len(self.items), item.label)
                transfer_id = db.new_id()
                now = db.utc_now()
                conn.execute(
                    "INSERT INTO r2_transfer (id, project_id, direction, asset_id, local_path, r2_key,"
                    " status, owner, progress, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'pending', '', 0, ?, ?)",
                    (transfer_id, self.project_id, item.direction, item.asset_id,
                     item.local_path, item.r2_key, now, now),
                )
                # Atomic claim: a second window or process uploading the same asset performs
                # its own pre-flight check and lands on the same key, so the object converges
                # instead of duplicating; the claim keeps recovery unambiguous.
                if not db.claim_r2_transfer(conn, transfer_id, self.owner):
                    # Never touched: another worker owns an equivalent transfer. Leave the
                    # row for its owner instead of failing it here.
                    conn.execute("DELETE FROM r2_transfer WHERE id = ?", (transfer_id,))
                    failures.append((item.label, "another worker claimed this transfer"))
                    continue
                self._last_lease_refresh = time.time()
                error = ""
                try:
                    if self._already_remote(client, item):
                        self.log.emit(f"= {item.label} (already complete remotely)")
                        r2_config.transfer_log(conn, transfer_id, "done", progress=1.0)
                    else:
                        self._transfer_one(client, item, transfer_id, conn)
                except CanceledError:
                    error = "canceled"
                    r2_config.transfer_log(conn, transfer_id, "canceled", error="canceled by user")
                except Exception as exc:  # noqa: BLE001 - per-file failure must not stop the batch
                    error = f"{type(exc).__name__}: {exc}"[:400]
                    r2_config.transfer_log(conn, transfer_id, "failed", error=error)
                    failures.append((item.label, error))
                if not error:
                    done += 1
                self._mark_asset(conn, item, error)
            self.progress.emit(len(self.items), len(self.items), "done")
            self.finished_ok.emit({"done": done, "failed": failures, "canceled": self._canceled()})
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def _transfer_one(self, client, item: _TransferItem, transfer_id: str, conn) -> None:
        attempts = 3
        last: Exception | None = None
        for attempt in range(attempts):
            if self._canceled():
                raise CanceledError("canceled by user")
            try:
                if item.direction == "upload":
                    if not Path(item.local_path).is_file():
                        raise FileNotFoundError(f"local file is gone: {item.local_path}")
                    client.upload_file(
                        item.local_path, item.r2_key,
                        progress=lambda sent, total: self._on_bytes(conn, transfer_id, sent, total),
                        cancel=self._canceled,
                    )
                    # Integrity check: the remote object must match the local byte count.
                    # A mismatch raises and the file is retried / reported, never marked done.
                    local_size = Path(item.local_path).stat().st_size
                    remote_size = client.head_size(item.r2_key)
                    if remote_size is not None and remote_size != local_size:
                        raise RuntimeError(
                            f"integrity check failed for {item.r2_key}: "
                            f"remote {remote_size} bytes != local {local_size} bytes"
                        )
                else:
                    client.download_file(
                        item.r2_key, item.local_path,
                        progress=lambda sent, total: self._on_bytes(conn, transfer_id, sent, total),
                        cancel=self._canceled,
                    )
                r2_config.transfer_log(conn, transfer_id, "done", progress=1.0)
                self.log.emit(f"{'↑' if item.direction == 'upload' else '↓'} {item.label}")
                return
            except CanceledError:
                raise
            except Exception as exc:  # noqa: BLE001 - retry transient failures with backoff
                last = exc
                transient = "canceled" not in str(exc).lower() and "FileNotFound" not in type(exc).__name__
                if transient and attempt + 1 < attempts:
                    time.sleep(2**attempt)
                    continue
                raise
        if last is not None:
            raise last

    def _already_remote(self, client, item: _TransferItem) -> bool:
        """Pre-flight dedupe: a complete remote object means a retried or double-started
        upload converges without sending a byte. Partial remotes are re-sent whole (S3
        replaces the key only on success) and still pass the integrity check below."""
        if item.direction != "upload" or self.overwrite:
            return False
        try:
            local_size = Path(item.local_path).stat().st_size
        except OSError:
            return False
        if local_size <= 0:
            return False
        try:
            return client.head_size(item.r2_key) == local_size
        except Exception:  # noqa: BLE001 - unknown remote state means upload normally
            return False

    def _on_bytes(self, conn, transfer_id: str, sent: int, total: int) -> None:
        self.file_progress.emit(sent, total)
        now = time.time()
        if now - self._last_lease_refresh >= 60.0:
            self._last_lease_refresh = now
            try:
                if not db.refresh_r2_transfer_lease(conn, transfer_id, self.owner):
                    self._cancel = True
                    self.requestInterruption()
                    return
            except Exception:  # noqa: BLE001 - heartbeat failure must not kill a transfer
                pass
        if total > 0 and sent % (4 * 1024 * 1024) < 65536:
            r2_config.transfer_log(conn, transfer_id, "running", progress=sent / total,
                                   bytes_sent=sent, bytes_total=total)

    def _mark_asset(self, conn, item: _TransferItem, error: str) -> None:
        now = db.utc_now()
        if item.direction == "upload" and item.asset_id:
            if error:
                conn.execute(
                    "UPDATE asset SET r2_status = 'failed', r2_error = ?, updated_at = ? WHERE id = ?",
                    (error[:300], now, item.asset_id),
                )
            else:
                conn.execute(
                    "UPDATE asset SET r2_key = ?, r2_status = 'uploaded', r2_error = '', updated_at = ? WHERE id = ?",
                    (item.r2_key, now, item.asset_id),
                )
            db.audit(conn, "r2.upload", item.asset_id, {"key": item.r2_key, "error": error})
        elif item.direction == "download":
            db.audit(conn, "r2.download", item.asset_id, {"key": item.r2_key, "error": error})


class R2Page(QWidget):
    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state
        self._rows: list[dict] = []
        self._sync_worker: SyncWorker | None = None
        self._transfer_worker: TransferWorker | None = None
        self._scan_worker: ScanWorker | None = None
        self._bucket_worker: BucketListWorker | None = None
        #: Last recursive listing. Everything the tree/search/counts show comes from here, and
        #: ``scan.root_prefix`` is what its totals are scoped to.
        self._scan: r2_config.BucketScan | None = None
        self._tree: dict[str, r2_config.PrefixStat] = {}
        self._prefix = ""
        self._bucket = ""
        self._cached_by_key: dict[str, dict] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("R2")
        title.setObjectName("Title")
        header.addWidget(title)
        self.summary = QLabel("Not synced yet.")
        self.summary.setObjectName("Subtitle")
        header.addWidget(self.summary)
        header.addStretch(1)
        layout.addLayout(header)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.sync_button = QPushButton("Sync remote")
        self.sync_button.setObjectName("Primary")
        self.sync_button.setToolTip("List the bucket and reconcile it against the catalogue (read-only)")
        self.sync_button.clicked.connect(self.sync_remote)
        toolbar.addWidget(self.sync_button)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search key, pattern, handbook, chapter…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)
        toolbar.addWidget(self.search, 2)
        self.pattern_combo = QComboBox()
        self.pattern_combo.currentIndexChanged.connect(self._apply_filter)
        toolbar.addWidget(self.pattern_combo)
        self.unmatched_only = QCheckBox("Unmatched only")
        self.unmatched_only.toggled.connect(self._apply_filter)
        toolbar.addWidget(self.unmatched_only)
        layout.addLayout(toolbar)
        layout.addLayout(self._build_navigation())

        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("R2Splitter")
        splitter.addWidget(self._build_tree())
        splitter.addWidget(self._build_table())
        splitter.addWidget(self._build_side())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 2)
        splitter.setSizes([230, 560, 380])
        layout.addWidget(splitter, 1)
        self.splitter = splitter
        self.layout_group = SplitterWorkspace(
            self, state, "r2", {"main": splitter}, defaults={"main": [230, 560, 380]}
        )

        self.remote = RemotePreview(self.player, state, self._preview_settings, self)
        self.remote.status.connect(self._remote_status)
        self.remote.failed.connect(self._remote_failed)
        self.remote.verified.connect(lambda _key: self._apply_filter())

        self.reset_layout_button = QPushButton("Reset layout")
        self.reset_layout_button.setToolTip("Restore the default tree / objects / preview split")
        self.reset_layout_button.clicked.connect(self.reset_layout)
        toolbar.addWidget(self.reset_layout_button)

        self.state.hub.project_changed.connect(lambda _pid: self.reload())

    # ------------------------------------------------------------------ widgets
    def _build_navigation(self) -> QHBoxLayout:
        """Bucket picker, breadcrumb and the two refresh scopes."""
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel("Bucket"))
        self.bucket_combo = QComboBox()
        self.bucket_combo.setEditable(True)
        self.bucket_combo.setMinimumWidth(170)
        self.bucket_combo.setToolTip(
            "Browse any bucket these credentials can read. The project destination stays unchanged."
        )
        self.bucket_combo.currentTextChanged.connect(self._bucket_text_changed)
        row.addWidget(self.bucket_combo)
        self.buckets_button = QPushButton("Buckets…")
        self.buckets_button.setToolTip("Ask the account which buckets are visible (may be permission-gated)")
        self.buckets_button.clicked.connect(self.list_buckets)
        row.addWidget(self.buckets_button)

        self.breadcrumb = QLabel("")
        self.breadcrumb.setObjectName("Meta")
        self.breadcrumb.setTextFormat(Qt.RichText)
        self.breadcrumb.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.breadcrumb.linkActivated.connect(self._breadcrumb_clicked)
        row.addWidget(self.breadcrumb, 2)

        self.prefix_edit = QLineEdit()
        self.prefix_edit.setPlaceholderText("prefix/ (empty = bucket root)")
        self.prefix_edit.setClearButtonEnabled(True)
        self.prefix_edit.returnPressed.connect(lambda: self.navigate_prefix(self.prefix_edit.text().strip()))
        row.addWidget(self.prefix_edit, 2)
        self.go_button = QPushButton("Go")
        self.go_button.clicked.connect(lambda: self.navigate_prefix(self.prefix_edit.text().strip()))
        row.addWidget(self.go_button)
        self.scan_button = QPushButton("Scan bucket")
        self.scan_button.setObjectName("Primary")
        self.scan_button.setToolTip(
            "Recursively index every object in this bucket (all S3 pages). This is the only action "
            "that may call a listing the complete bucket inventory."
        )
        self.scan_button.clicked.connect(lambda: self.scan(prefix=""))
        row.addWidget(self.scan_button)
        self.refresh_button = QPushButton("Refresh prefix")
        self.refresh_button.setToolTip("Re-index only the current prefix; the totals stay prefix-limited")
        self.refresh_button.clicked.connect(lambda: self.scan(prefix=self._prefix))
        row.addWidget(self.refresh_button)
        return row

    def _build_tree(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(190)
        box = QVBoxLayout(panel)
        box.setContentsMargins(0, 0, 4, 0)
        box.setSpacing(4)
        box.addWidget(QLabel("Buckets & prefixes"))
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setObjectName("R2Tree")
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setMinimumHeight(150)
        self.tree.itemClicked.connect(self._tree_clicked)
        self.tree.itemDoubleClicked.connect(self._tree_clicked)
        box.addWidget(self.tree, 1)
        self.tree_hint = QLabel("Scan a bucket to build the prefix tree.")
        self.tree_hint.setObjectName("Meta")
        self.tree_hint.setWordWrap(True)
        box.addWidget(self.tree_hint)
        return panel

    def _build_table(self) -> QWidget:
        container = QWidget()
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(True)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.itemDoubleClicked.connect(lambda _item: self.preview_remote())
        box.addWidget(self.table, 1)

        actions = QHBoxLayout()
        for label, slot in (
            ("Upload approved", self.upload_approved),
            ("Upload selected", self.upload_selected),
            ("Upload render…", self.upload_render),
            ("Download", self.download_selected),
            ("Cancel transfer", self.cancel_transfer),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            actions.addWidget(button)
        actions.addStretch(1)
        box.addLayout(actions)
        return container

    def _build_side(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(320)
        box = QVBoxLayout(panel)
        box.setContentsMargins(4, 0, 0, 0)
        box.setSpacing(6)

        self.detail = QLabel("Select a remote object or a local clip below.")
        self.detail.setObjectName("Meta")
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(self.detail)

        self.player = VideoPlayer(self)
        self.player.setMinimumHeight(240)
        box.addWidget(self.player)

        row = QHBoxLayout()
        for label, slot in (
            ("Preview", self.preview_remote),
            ("Open remote", self.open_remote),
            ("Copy URL", self.copy_url),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            row.addWidget(button)
        row.addStretch(1)
        box.addLayout(row)

        link_group = QGroupBox("Website association")
        link_box = QVBoxLayout(link_group)
        self.link_label = QLabel("Link the selected clip to its BodySignal handbook chapter.")
        self.link_label.setObjectName("Meta")
        self.link_label.setWordWrap(True)
        link_box.addWidget(self.link_label)
        link_row = QHBoxLayout()
        for label, slot in (
            ("Link to handbook", self.link_selected),
            ("Publish", self.publish_selected),
            ("Unpublish", self.unpublish_selected),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            link_row.addWidget(button)
        link_box.addLayout(link_row)

        self.local_list = QComboBox()
        self.local_list.setToolTip("Local clip to link (approved handbook clips first)")
        # A real catalogue has a thousand filenames; without this the combo's size hint would
        # force the whole page into horizontal scrolling at 1366×768.
        self.local_list.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.local_list.setMinimumContentsLength(18)
        link_box.addWidget(self.local_list)
        self._refresh_local_list()
        box.addWidget(link_group)

        # The manifest is the only hand-off to the web app: a file, not a shared database.
        manifest_group = QGroupBox("Web-app manifest")
        manifest_box = QVBoxLayout(manifest_group)
        manifest_hint = QLabel(
            "Versioned JSON of approved chapter assignments and their exact R2 keys. "
            "The web app validates and merges it; nothing is published by exporting."
        )
        manifest_hint.setObjectName("Meta")
        manifest_hint.setWordWrap(True)
        manifest_box.addWidget(manifest_hint)
        manifest_row = QHBoxLayout()
        export_full = QPushButton("Export full…")
        export_full.setToolTip("Write every approved assignment for this project")
        export_full.clicked.connect(lambda: self.export_manifest(False))
        manifest_row.addWidget(export_full)
        export_delta = QPushButton("Export changes…")
        export_delta.setToolTip(
            "Write only assignments added or changed since the last exported manifest, plus removals"
        )
        export_delta.clicked.connect(lambda: self.export_manifest(True))
        manifest_row.addWidget(export_delta)
        validate_button = QPushButton("Validate…")
        validate_button.clicked.connect(self.validate_manifest_file)
        manifest_row.addWidget(validate_button)
        manifest_row.addStretch(1)
        manifest_box.addLayout(manifest_row)
        box.addWidget(manifest_group)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setFormat("idle")
        box.addWidget(self.progress)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(120)
        self.log.setObjectName("Diagnostics")
        box.addWidget(self.log)
        box.addStretch(1)
        return panel

    # ------------------------------------------------------------------ data
    def focus_asset(self, asset_id: str) -> None:
        self._refresh_local_list()
        index = self.local_list.findData(asset_id)
        if index >= 0:
            self.local_list.setCurrentIndex(index)

    def reload(self) -> None:
        self._refresh_local_list()
        settings, project_prefix = r2_config.settings_for_project(
            self.state.conn, self.state.project_id or ""
        )
        self._bucket = self._bucket or settings.bucket
        self._sync_bucket_combo(settings.bucket)
        self._load_cached_objects()
        if self._scan is None:
            # The handbook Coverage workflow still needs the project prefix; make it the initial
            # navigation scope until someone scans a wider scope.
            self._prefix = self._prefix or project_prefix
            self.prefix_edit.setText(self._prefix)
            self._update_breadcrumb()
            self._rebuild_tree()

    # ------------------------------------------------------------------ navigation
    def _preview_settings(self):
        settings, _prefix = r2_config.settings_for_project(self.state.conn, self.state.project_id or "")
        if self._bucket:
            settings.bucket = self._bucket
        return settings

    def _sync_bucket_combo(self, configured: str) -> None:
        current = self._bucket or configured
        self.bucket_combo.blockSignals(True)
        try:
            existing = [self.bucket_combo.itemText(i) for i in range(self.bucket_combo.count())]
            if current and current not in existing:
                self.bucket_combo.addItem(current)
            if configured and configured not in [self.bucket_combo.itemText(i) for i in range(self.bucket_combo.count())]:
                self.bucket_combo.addItem(configured)
            self.bucket_combo.setCurrentText(current or configured)
        finally:
            self.bucket_combo.blockSignals(False)

    def _bucket_text_changed(self, text: str) -> None:
        """A different bucket means a different inventory; the old scan must not be reused."""
        cleaned = (text or "").strip()
        if not cleaned or cleaned == self._bucket:
            return
        self._bucket = cleaned
        self._scan = None
        self._tree = {}
        self._prefix = ""
        self.prefix_edit.setText("")
        self._update_breadcrumb()
        self._rebuild_tree()
        self.tree_hint.setText(f"Bucket {cleaned} is selected. Press “Scan bucket” to index it.")
        self._rows = []
        self._apply_filter()

    def list_buckets(self) -> None:
        if self._bucket_worker is not None:
            return
        self.buckets_button.setEnabled(False)
        worker = BucketListWorker(self.state.db_path, self.state.project_id, self)
        self._bucket_worker = worker
        worker.finished_ok.connect(self._buckets_loaded)
        worker.failed.connect(self._buckets_failed)
        worker.start()

    def _buckets_loaded(self, names: list[str]) -> None:
        self._bucket_worker = None
        self.buckets_button.setEnabled(True)
        if not names:
            self._log("bucket list: none visible to these credentials")
            return
        current = self.bucket_combo.currentText()
        self.bucket_combo.blockSignals(True)
        try:
            for name in names:
                if self.bucket_combo.findText(name) < 0:
                    self.bucket_combo.addItem(name)
            self.bucket_combo.setCurrentText(current or names[0])
        finally:
            self.bucket_combo.blockSignals(False)
        self._log(f"bucket list: {len(names)} visible")

    def _buckets_failed(self, message: str) -> None:
        self._bucket_worker = None
        self.buckets_button.setEnabled(True)
        QMessageBox.information(
            self,
            "List buckets",
            "This token cannot list buckets (that permission is often withheld). "
            "Type the bucket name instead.\n\n" + message[:400],
        )
        self._log(f"bucket list failed: {message[:160]}")

    def navigate_prefix(self, prefix: str) -> None:
        """Show one prefix. This never uploads, imports or assigns anything."""
        clean = (prefix or "").strip().strip("/")
        clean = f"{clean}/" if clean else ""
        self._prefix = clean
        self.prefix_edit.setText(clean)
        self._update_breadcrumb()
        self._rebuild_tree()
        self._apply_filter()

    def _breadcrumb_clicked(self, link: str) -> None:
        if link.startswith("prefix:"):
            self.navigate_prefix(link.split("prefix:", 1)[1])

    def _update_breadcrumb(self) -> None:
        bucket = self._bucket or "(no bucket)"
        parts = [f'<a href="prefix:" style="color:#9aa0b4;text-decoration:none">{bucket}</a>']
        if self._prefix:
            accumulated = ""
            for segment in [part for part in self._prefix.strip("/").split("/") if part]:
                accumulated = f"{accumulated}{segment}/"
                parts.append(f'<a href="prefix:{accumulated}" style="color:#9aa0b4;text-decoration:none">{segment}/</a>')
        self.breadcrumb.setText(" / ".join(parts))

    def _rebuild_tree(self) -> None:
        self.tree.blockSignals(True)
        try:
            self.tree.clear()
            root_label = self._bucket or "(no bucket)"
            root = QTreeWidgetItem([root_label])
            root.setData(0, PREFIX_ROLE, "")
            self.tree.addTopLevelItem(root)
            if self._tree:
                self._add_tree_children(root, "")
                root.setExpanded(True)
                self._select_tree_prefix(self._prefix)
            else:
                self.tree_hint.setText(
                    f"Bucket {root_label} has no index yet. Scan the bucket for the full tree, "
                    "or open a prefix once the project prefix is known."
                )
        finally:
            self.tree.blockSignals(False)

    def _add_tree_children(self, parent: QTreeWidgetItem, prefix: str) -> None:
        stat = self._tree.get(prefix)
        if stat is None:
            return
        for child in stat.children:
            child_stat = self._tree.get(child)
            label = child.rstrip("/").rsplit("/", 1)[-1]
            count = f"  ({child_stat.descendant_objects})" if child_stat else ""
            item = QTreeWidgetItem([f"{label}/{count}"])
            item.setData(0, PREFIX_ROLE, child)
            item.setToolTip(0, f"{child}\n{child_stat.descendant_objects if child_stat else 0} object(s)")
            parent.addChild(item)
            self._add_tree_children(item, child)

    def _select_tree_prefix(self, prefix: str) -> None:
        if not prefix:
            if self.tree.topLevelItemCount():
                self.tree.setCurrentItem(self.tree.topLevelItem(0))
            return
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            if item.data(0, PREFIX_ROLE) == prefix:
                self.tree.setCurrentItem(item)
                self.tree.scrollToItem(item, QAbstractItemView.PositionAtCenter)
                return
            stack.extend(item.child(i) for i in range(item.childCount()))

    def _tree_clicked(self, item: QTreeWidgetItem, _column: int = 0) -> None:
        prefix = item.data(0, PREFIX_ROLE)
        if prefix is not None:
            self.navigate_prefix(str(prefix))

    # ------------------------------------------------------------------ scanning
    def scan(self, *, prefix: str = "") -> None:
        if self._scan_worker is not None:
            self.state.message("A storage scan is already running")
            return
        settings = r2_config.load_settings(self.state.conn)
        if not settings.access_key_id or not r2_config.load_secret():
            QMessageBox.information(
                self, "R2 not configured",
                "Fill in the Cloudflare R2 credentials under Settings first.")
            return
        worker = ScanWorker(self.state.db_path, self.state.project_id, self._bucket, prefix, self)
        self._scan_worker = worker
        self.scan_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.progress.setFormat(f"indexing {prefix or 'the bucket'}…")
        worker.finished_ok.connect(self._scan_done)
        worker.failed.connect(self._scan_failed)
        worker.start()

    def apply_scan(self, scan: r2_config.BucketScan) -> None:
        """Adopt one scan as the page's inventory (the only source for tree/search/totals)."""
        self._scan = scan
        self._bucket = scan.bucket or self._bucket
        self._sync_bucket_combo(self._bucket)
        self._tree = r2_config.build_prefix_tree(scan.objects, root=scan.root_prefix)
        self._prefix = scan.root_prefix or ""
        self.prefix_edit.setText(self._prefix)
        self._update_breadcrumb()
        self._rebuild_tree()
        self._load_cached_objects()
        self._apply_filter()
        scope = scan.root_prefix or "entire bucket"
        state = "PARTIAL" if scan.partial else "complete for this scope"
        self.tree_hint.setText(
            f"{len(scan.objects)} object(s) indexed under {scope} · {scan.pages} page(s) · {state}"
            + (f"\n{scan.error}" if scan.error else "")
        )

    def _scan_done(self, scan) -> None:
        self._scan_worker = None
        self.scan_button.setEnabled(True)
        self.refresh_button.setEnabled(True)
        self.progress.setFormat("idle")
        self.apply_scan(scan)
        scope = scan.root_prefix or "entire bucket"
        self._log(
            f"scan {scope}: {len(scan.objects)} objects, {scan.pages} page(s), "
            f"{'partial' if scan.partial else 'complete'}"
        )
        if scan.error:
            self._log(f"scan error: {scan.error[:200]}")
        self.state.message(
            f"Indexed {len(scan.objects)} object(s) under {scope}"
            + (" (partial)" if scan.partial else "")
        )

    def _scan_failed(self, message: str) -> None:
        self._scan_worker = None
        self.scan_button.setEnabled(True)
        self.refresh_button.setEnabled(True)
        self.progress.setFormat("idle")
        self.tree_hint.setText("The scan failed; any objects already shown are unchanged.")
        QMessageBox.warning(self, "Storage scan failed", message[:800])
        self._log(f"scan failed: {message[:200]}")

    def reset_layout(self) -> None:
        self.layout_group.reset()

    def _refresh_local_list(self) -> None:
        current = self.local_list.currentData()
        self.local_list.blockSignals(True)
        self.local_list.clear()
        self.local_list.addItem("Local clip…", None)
        try:
            rows = self.state.conn.execute(
                "SELECT id, filename, pattern, guide, chapter, review_status, r2_status, website_status"
                " FROM asset WHERE project_id = ? ORDER BY review_status = 'approved' DESC, filename",
                (self.state.project_id or "",),
            ).fetchall()
        except Exception:  # noqa: BLE001 - old database without the new columns
            rows = []
        for row in rows:
            try:
                label = (f"{'✓ ' if row['review_status'] == 'approved' else ''}{row['filename']}"
                         f" · {row['review_status']} · R2:{row['r2_status']} · web:{row['website_status']}")
            except (KeyError, IndexError):
                label = row["filename"]
            self.local_list.addItem(label, row["id"])
        index = self.local_list.findData(current)
        self.local_list.setCurrentIndex(max(0, index))
        self.local_list.blockSignals(False)

    def _load_cached_objects(self) -> None:
        """Load the reconciled objects this project already knows about (the handbook scope)."""
        try:
            rows = self.state.conn.execute(
                "SELECT o.*, a.filename AS local_filename FROM r2_object o"
                " LEFT JOIN asset a ON a.id = o.matched_asset_id"
                " WHERE o.project_id = ? ORDER BY o.key LIMIT 5000",
                (self.state.project_id or "",),
            ).fetchall()
        except Exception:  # noqa: BLE001 - table missing before migration runs
            rows = []
        self._cached_by_key = {str(r["key"]): dict(r) for r in rows}
        self._rows = self._inventory_rows() if self._scan is not None else [dict(r) for r in rows]
        patterns = sorted({(r.get("pattern_slug") or "") for r in self._rows if r.get("pattern_slug")})
        current = self.pattern_combo.currentData()
        self.pattern_combo.blockSignals(True)
        self.pattern_combo.clear()
        self.pattern_combo.addItem("All patterns", None)
        for pattern in patterns:
            self.pattern_combo.addItem(pattern, pattern)
        index = self.pattern_combo.findData(current)
        self.pattern_combo.setCurrentIndex(max(0, index))
        self.pattern_combo.blockSignals(False)
        self._apply_filter()

    def _inventory_rows(self) -> list[dict]:
        """Objects from the current scan, enriched with what the catalogue already matched.

        Browsing only reads: no asset, assignment or reconciliation row is created here.
        """
        if self._scan is None:
            return []
        out: list[dict] = []
        for raw in self._scan.objects:
            key = str(raw.get("Key") or "")
            if not key:
                continue
            cached = self._cached_by_key.get(key, {})
            ref = r2_config.parse_handbook_filename(key)
            out.append({
                "key": key,
                "bucket": self._scan.bucket,
                "size_bytes": int(raw.get("Size") or 0),
                "etag": raw.get("ETag", ""),
                "last_modified": raw.get("LastModified", ""),
                "pattern_slug": ref.pattern_slug if ref else cached.get("pattern_slug", ""),
                "handbook": ref.handbook if ref else cached.get("handbook", ""),
                "chapter": ref.chapter if ref else cached.get("chapter"),
                "version": ref.version if ref else cached.get("version"),
                "matched_asset_id": cached.get("matched_asset_id"),
                "local_filename": cached.get("local_filename"),
            })
        return out

    def _apply_filter(self) -> None:
        text = (self.search.text() or "").lower()
        pattern = self.pattern_combo.currentData()
        unmatched_only = self.unmatched_only.isChecked()
        shown = []
        for row in self._rows:
            key = str(row.get("key") or "")
            if self._scan is not None and self._prefix and not key.startswith(self._prefix):
                continue
            if pattern and row.get("pattern_slug") != pattern:
                continue
            if unmatched_only and row.get("matched_asset_id"):
                continue
            if text:
                haystack = " ".join(str(row.get(k) or "") for k in
                                    ("key", "pattern_slug", "handbook", "chapter", "local_filename")).lower()
                if text not in haystack:
                    continue
            shown.append(row)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(shown))
        for i, row in enumerate(shown):
            values = [
                row.get("key", ""),
                _human_size(row.get("size_bytes") or 0),
                str(row.get("last_modified") or "")[:19].replace("T", " "),
                row.get("handbook", ""),
                str(row.get("chapter") or ""),
                str(row.get("version") or ""),
                (("→ " + (row.get("local_filename") or "local clip")) if row.get("matched_asset_id") else "unmatched")
                + ("  ▶" if self._is_verified(str(row.get("key") or "")) else ""),
                self._website_status(row.get("matched_asset_id")),
            ]
            for j, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.UserRole, row.get("key", ""))
                self.table.setItem(i, j, item)
        self.table.setSortingEnabled(True)
        self.table.resizeColumnsToContents()
        total = len(self._rows)
        matched = sum(1 for r in self._rows if r.get("matched_asset_id"))
        missing = self._approved_missing_remote()
        extra = f" · {missing} approved clip(s) not yet on R2" if missing else ""
        if self._scan is None:
            self.summary.setText(
                f"{len(shown)} shown · {total} cached remote handbook object(s)"
                f" (not a bucket inventory — press “Scan bucket”) · {matched} matched{extra}"
            )
        else:
            scan_scope = self._scan.root_prefix or "entire bucket"
            scope = self._prefix or scan_scope
            limited = "prefix-limited" if (self._prefix or self._scan.root_prefix) else "complete bucket scope"
            partial = " · PARTIAL" if self._scan.partial else ""
            self.summary.setText(
                f"{len(shown)} shown · {total} indexed · scope {scope} ({limited}){partial}"
                f" · {matched} matched{extra}"
            )
            if self._scan.partial:
                self.summary.setToolTip(
                    (self._scan.error or "The page cap stopped the listing early.")
                    + " These totals are not the complete bucket inventory."
                )
            else:
                self.summary.setToolTip(
                    "Indexed with S3 list-objects-v2 across every continuation token."
                    + (" Only this prefix was scanned." if self._scan.root_prefix else "")
                )

    def _approved_missing_remote(self) -> int:
        try:
            row = self.state.conn.execute(
                "SELECT COUNT(*) c FROM asset WHERE project_id = ? AND review_status = 'approved'"
                " AND (r2_key = '' OR r2_status IN ('local-only', 'failed'))",
                (self.state.project_id or "",),
            ).fetchone()
        except Exception:  # noqa: BLE001 - old database without the new columns
            return 0
        return int(row["c"]) if row else 0

    def _website_status(self, asset_id) -> str:
        if not asset_id:
            return ""
        try:
            row = self.state.conn.execute(
                "SELECT r2_status, website_status FROM asset WHERE id = ?", (asset_id,)).fetchone()
        except Exception:  # noqa: BLE001
            return ""
        if row is None:
            return ""
        return f"{row['r2_status']}/{row['website_status']}"

    # ------------------------------------------------------------------ sync
    def sync_remote(self) -> None:
        if self._sync_worker is not None:
            self.state.message("A sync is already running")
            return
        settings = r2_config.load_settings(self.state.conn)
        if not settings.access_key_id or not r2_config.load_secret():
            QMessageBox.information(
                self, "R2 not configured",
                "Fill in the Cloudflare R2 credentials under Settings first.")
            return
        worker = SyncWorker(self.state.db_path, self.state.project_id, self)
        self._sync_worker = worker
        self.sync_button.setEnabled(False)
        self.progress.setFormat("listing remote objects…")
        worker.finished_ok.connect(self._sync_done)
        worker.failed.connect(self._sync_failed)
        worker.start()

    def _sync_done(self, summary: dict) -> None:
        self._sync_worker = None
        self.sync_button.setEnabled(True)
        self.progress.setFormat("idle")
        self._load_cached_objects()
        unmatched = len(summary.get("unmatched", []))
        ambiguous = len(summary.get("ambiguous", []))
        remote_only = len(summary.get("remote_only", []))
        self._log(f"sync: {summary['total']} objects, {summary['matched']} matched,"
                  f" {unmatched} unmatched, {ambiguous} ambiguous, {remote_only} remote-only")
        if unmatched or ambiguous:
            self._log("unmatched: " + ", ".join(u["key"].split("/")[-1] for u in summary["unmatched"][:8]))
        self.state.message(f"R2 sync: {summary['matched']}/{summary['total']} matched")
        self.state.notify_changed()

    def _sync_failed(self, message: str) -> None:
        self._sync_worker = None
        self.sync_button.setEnabled(True)
        self.progress.setFormat("idle")
        QMessageBox.warning(self, "R2 sync failed", message[:800])
        self._log(f"sync failed: {message[:200]}")

    # ------------------------------------------------------------------ transfers
    def _selected_keys(self) -> list[str]:
        keys = []
        for item in self.table.selectedItems():
            key = str(item.data(Qt.UserRole) or "")
            if key and key not in keys:
                keys.append(key)
        return keys

    def _handbook_target(self, asset_id: str) -> tuple[str, str]:
        """Derive and verify the R2 destination for one local clip. No guessing."""
        row = self.state.asset(asset_id)
        if row is None:
            raise website.WebsiteError("clip not found")
        slug = _slugify_pattern(row["pattern"] or "")
        kind = _handbook_kind(row["guide"] or "")
        chapter = r2_config._chapter_number(row["chapter"] or "")
        if not slug or not kind or not chapter:
            raise website.WebsiteError(
                "clip needs a pattern, a Brutal/Recovery guide and a chapter number before upload "
                f"(has pattern={row['pattern']!r} guide={row['guide']!r} chapter={row['chapter']!r})")
        ref = HandbookRef(pattern_slug=slug, handbook="brutal" if kind == "brutal" else "recovery",
                          chapter=chapter, version=None)
        _settings, prefix = r2_config.settings_for_project(self.state.conn, self.state.project_id)
        base = canonical_key(ref, prefix=prefix)
        existing = [r["key"] for r in self._rows
                    if r.get("pattern_slug") == slug and r.get("handbook") == ref.handbook
                    and r.get("chapter") == chapter]
        version = 1
        for key in existing:
            parsed = r2_config.parse_handbook_filename(key)
            if parsed and parsed.version:
                version = max(version, parsed.version + 1)
        if version > 1:
            ref = HandbookRef(pattern_slug=slug, handbook=ref.handbook, chapter=chapter, version=version)
            return canonical_key(ref, prefix=prefix), f"v{version:02d} (bumps existing)"
        return base, "v01"

    def _r2_settings(self):
        """Project bucket/prefix with global fallback; warns when nothing is configured."""
        settings, prefix = r2_config.settings_for_project(self.state.conn, self.state.project_id)
        if not settings.bucket:
            QMessageBox.information(
                self, "R2",
                "This project has no R2 bucket yet. Assign one in the Project Manager"
                " (File → Projects) or under Settings.",
            )
            return None
        return settings, prefix

    def _start_transfer(self, items: list[_TransferItem], *, overwrite: bool = False) -> None:
        if self._transfer_worker is not None:
            self.state.message("A transfer is already running")
            return
        worker = TransferWorker(
            self.state.db_path, items, overwrite=overwrite,
            project_id=self.state.project_id, parent=self,
        )
        self._transfer_worker = worker
        worker.progress.connect(self._transfer_progress)
        worker.file_progress.connect(self._file_progress)
        worker.log.connect(self._log)
        worker.finished_ok.connect(self._transfer_done)
        worker.failed.connect(self._transfer_failed)
        worker.start()

    def upload_approved(self) -> None:
        rows = library.query(self.state.conn, self.state.filter(limit=None))
        items = []
        skipped = 0
        for row in rows:
            if row["review_status"] != "approved":
                continue
            if row["r2_status"] == "uploaded" and row["r2_key"]:
                continue  # duplicate prevention: already up there
            try:
                key, _note = self._handbook_target(row["id"])
            except website.WebsiteError:
                skipped += 1
                continue
            items.append(_TransferItem("upload", row["id"], row["path"], key, row["filename"]))
        if not items:
            QMessageBox.information(self, "Upload approved", "No approved clips need uploading.")
            return
        answer = QMessageBox.question(
            self, "Upload approved",
            f"Upload {len(items)} approved clip(s) to R2?{f' ({skipped} skipped: no handbook destination.)' if skipped else ''}\n"
            "Existing remote objects are never overwritten without confirmation.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self._start_transfer(items)

    def upload_selected(self) -> None:
        asset_id = self.local_list.currentData()
        if not asset_id:
            QMessageBox.information(self, "Upload", "Pick a local clip first.")
            return
        row = self.state.asset(asset_id)
        if row is None:
            return
        if row["review_status"] != "approved":
            answer = QMessageBox.question(
                self, "Upload unapproved clip",
                f"“{row['filename']}” is {row['review_status']}, not approved. Upload anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        try:
            key, note = self._handbook_target(asset_id)
        except website.WebsiteError as exc:
            QMessageBox.warning(self, "Upload", str(exc)[:600])
            return
        if row["r2_status"] == "uploaded" and row["r2_key"] and not self._confirm_overwrite(row["r2_key"]):
            return
        self._start_transfer([_TransferItem("upload", asset_id, row["path"], key, f"{row['filename']} ({note})")])

    def _confirm_overwrite(self, key: str) -> bool:
        answer = QMessageBox.question(
            self, "Overwrite remote object?",
            f"R2 already holds {key}.\nReplace it? The old object cannot be recovered.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return answer == QMessageBox.Yes

    def upload_render(self) -> None:
        """Upload a rendered assembly to the selected local clip's handbook destination."""
        from ..paths import default_render_dir

        asset_id = self.local_list.currentData()
        if not asset_id:
            QMessageBox.information(self, "Upload render", "Pick the local clip whose handbook chapter this render belongs to.")
            return
        render_dir = default_render_dir()
        render_dir.mkdir(parents=True, exist_ok=True)
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose rendered assembly", str(render_dir), "Video (*.mp4 *.mov *.m4v *.webm)"
        )
        if not path:
            return
        row = self.state.asset(asset_id)
        if row is None:
            return
        if row["review_status"] != "approved":
            answer = QMessageBox.question(
                self, "Upload render",
                f"The linked clip “{row['filename']}” is {row['review_status']}, not approved. Upload anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        try:
            key, note = self._handbook_target(asset_id)
        except website.WebsiteError as exc:
            QMessageBox.warning(self, "Upload render", str(exc)[:600])
            return
        answer = QMessageBox.question(
            self, "Upload render",
            f"Upload {Path(path).name} to R2 as\n{key} ({note})?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self._start_transfer([_TransferItem("upload", asset_id, path, key, f"{Path(path).name} ({note})")])

    def download_selected(self) -> None:
        keys = self._selected_keys()
        if not keys:
            QMessageBox.information(self, "Download", "Select one or more remote objects first.")
            return
        target = QFileDialog.getExistingDirectory(self, "Download to folder", str(Path.home()))
        if not target:
            return
        items = [_TransferItem("download", "", str(Path(target) / key.split("/")[-1]), key, key)
                 for key in keys]
        self._start_transfer(items)

    def cancel_transfer(self) -> None:
        if self._transfer_worker is not None:
            self._transfer_worker.cancel()
            self.state.message("Canceling transfer…")

    def _transfer_progress(self, done: int, total: int, label: str) -> None:
        self.progress.setMaximum(total)
        self.progress.setValue(done)
        self.progress.setFormat(f"{done}/{total} · {label[:60]}")

    def _file_progress(self, sent: int, total: int) -> None:
        if total > 0:
            self.progress.setFormat(f"{sent / (1024 * 1024):.1f}/{total / (1024 * 1024):.1f} MB")

    def _transfer_done(self, result: dict) -> None:
        self._transfer_worker = None
        self.progress.setFormat("idle")
        failed = result.get("failed", [])
        self._log(f"transfer done: {result.get('done')} ok, {len(failed)} failed"
                  + (" (canceled)" if result.get("canceled") else ""))
        for label, error in failed[:5]:
            self._log(f"FAILED {label}: {error[:160]}")
        self._load_cached_objects()
        self._refresh_local_list()
        self.state.notify_changed()

    def _transfer_failed(self, message: str) -> None:
        self._transfer_worker = None
        self.progress.setFormat("idle")
        QMessageBox.warning(self, "Transfer failed", message[:800])

    # ------------------------------------------------------------------ preview / links
    def _current_key(self) -> str:
        keys = self._selected_keys()
        if keys:
            return keys[0]
        return ""

    def _settings_or_warn(self):
        resolved = self._r2_settings()
        if resolved is None:
            return None
        return resolved[0]
        return settings

    def _is_verified(self, key: str) -> bool:
        remote = getattr(self, "remote", None)
        return bool(key and remote is not None and remote.is_verified(key))

    def preview_remote(self) -> None:
        key = self._current_key()
        if not key:
            QMessageBox.information(self, "Preview", "Select a remote object first.")
            return
        self.remote.load(key, autoplay=True)
        self.detail.setText(
            f"Previewing {key}\nPlayback is verified only after the player starts decoding."
        )

    def _remote_status(self, text: str) -> None:
        self.detail.setText(
            f"{text}\n" + ("playback verified" if self._is_verified(self.remote.key) else "checking…")
        )

    def _remote_failed(self, key: str, message: str) -> None:
        self.detail.setText(f"Could not preview {key}\n{message}")
        self._log(f"preview failed {key}: {message.splitlines()[0][:160]}")

    def open_remote(self) -> None:
        key = self._current_key()
        if not key:
            QMessageBox.information(self, "Open remote", "Select a remote object first.")
            return
        try:
            source = playback.resolve_playback_source(self._preview_settings(), key)
        except playback.PlaybackError as exc:
            QMessageBox.warning(self, "Open remote", f"{exc.message}\n\n{playback.failure_advice(exc.kind)}")
            return
        QDesktopServices.openUrl(QUrl(source.url))

    def copy_url(self) -> None:
        from PySide6.QtGui import QGuiApplication

        key = self._current_key()
        if not key:
            return
        try:
            source = playback.resolve_playback_source(self._preview_settings(), key)
        except playback.PlaybackError as exc:
            QMessageBox.warning(self, "Copy URL", f"{exc.message}\n\n{playback.failure_advice(exc.kind)}")
            return
        QGuiApplication.clipboard().setText(source.url)
        message = "Playback URL copied"
        if source.kind == "presigned":
            message += f" ({max(1, source.expires_s // 60)} min signature; it will stop working after that)"
        self.state.message(message)

    def _selection_changed(self) -> None:
        key = self._current_key()
        if not key:
            return
        row = next((r for r in self._rows if r.get("key") == key), None)
        if row is None:
            return
        lines = [key, f"{_human_size(row.get('size_bytes') or 0)} · modified {str(row.get('last_modified') or '')[:19]}"]
        if row.get("matched_asset_id"):
            try:
                asset = self.state.asset(row["matched_asset_id"])
            except Exception:  # noqa: BLE001
                asset = None
            if asset is not None:
                lines.append(f"linked clip: {asset['filename']} · {asset['review_status']}"
                             f" · web:{asset['website_status']}")
        else:
            lines.append("no local clip matched")
        lines.append(f"bucket {self._scan.bucket if self._scan else self._bucket or '(configured)'}")
        if self._is_verified(key):
            lines.append("remote playback verified in this session")
        self.detail.setText("\n".join(lines))

    # ------------------------------------------------------------------ website
    def _link_registration(self, asset_id: str) -> website.Registration:
        row = self.state.asset(asset_id)
        if row is None:
            raise website.WebsiteError("clip not found")
        if not row["r2_key"]:
            raise website.WebsiteError("upload the clip to R2 first — linking needs a remote object")
        ref = r2_config.parse_handbook_filename(row["r2_key"])
        if ref is None:
            raise website.WebsiteError(f"recorded R2 key is not a handbook clip: {row['r2_key']}")
        try:
            task_id = ""
            if row["prompt_record_id"]:
                prompt = self.state.conn.execute(
                    "SELECT task_id FROM prompt_record WHERE id = ?", (row["prompt_record_id"],)).fetchone()
                task_id = (prompt["task_id"] if prompt else "") or ""
        except (KeyError, IndexError):
            task_id = ""
        return website.Registration(
            clip_id=asset_id, pattern_slug=ref.pattern_slug, handbook=ref.handbook,
            chapter=ref.chapter, r2_key=row["r2_key"], version=ref.version, task_id=task_id,
            duration_s=row["duration_s"], width=row["width"], height=row["height"],
            editorial_status=row["review_status"],
        )

    def link_selected(self) -> None:
        settings = self._settings_or_warn()
        asset_id = self.local_list.currentData()
        if settings is None or not asset_id:
            QMessageBox.information(self, "Link", "Pick a local clip first.")
            return
        try:
            registration = self._link_registration(asset_id)
        except website.WebsiteError as exc:
            QMessageBox.warning(self, "Link", str(exc)[:600])
            return
        try:
            result = website.register_clip(settings, r2_config.load_backend_token(self.state.conn), registration)
        except website.WebsiteError as exc:
            QMessageBox.warning(self, "Link failed", str(exc)[:800])
            return
        guide = result.get("guideId", "")
        with db.transaction(self.state.conn):
            self.state.conn.execute(
                "UPDATE asset SET website_status = 'linked', website_url = ?, updated_at = ? WHERE id = ?",
                (result.get("playbackUrl", ""), db.utc_now(), asset_id),
            )
            db.audit(self.state.conn, "website.linked", asset_id, {"guide": guide, "key": registration.r2_key})
        self.link_label.setText(f"Linked to {guide} ch.{registration.chapter}. Publish makes it live.")
        self.state.message(f"Linked to {guide}")
        self._refresh_local_list()
        self._apply_filter()
        self.state.notify_changed()

    def publish_selected(self) -> None:
        self._set_publication(True)

    def unpublish_selected(self) -> None:
        self._set_publication(False)

    def _set_publication(self, published: bool) -> None:
        settings = self._settings_or_warn()
        asset_id = self.local_list.currentData()
        if settings is None or not asset_id:
            QMessageBox.information(self, "Publish", "Pick a local clip first.")
            return
        try:
            registration = self._link_registration(asset_id)
        except website.WebsiteError as exc:
            QMessageBox.warning(self, "Publish", str(exc)[:600])
            return
        verb = "Publish" if published else "Unpublish"
        answer = QMessageBox.question(
            self, verb,
            f"{verb} {registration.pattern_slug} / {registration.handbook} ch.{registration.chapter} on the website?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        try:
            website.set_publication(
                settings, r2_config.load_backend_token(self.state.conn),
                pattern_slug=registration.pattern_slug, handbook=registration.handbook,
                chapter=registration.chapter, published=published)
        except website.WebsiteError as exc:
            QMessageBox.warning(self, f"{verb} failed", str(exc)[:800])
            return
        with db.transaction(self.state.conn):
            self.state.conn.execute(
                "UPDATE asset SET website_status = ?, updated_at = ? WHERE id = ?",
                ("published" if published else "unpublished", db.utc_now(), asset_id),
            )
            db.audit(self.state.conn, "website.publication", asset_id, {"published": published})
        self.state.message(f"{verb}ed {registration.pattern_slug} ch.{registration.chapter}")
        self._refresh_local_list()
        self.state.notify_changed()

    # ------------------------------------------------------------------ manifest
    def export_manifest(self, delta: bool) -> None:
        """Write the versioned JSON manifest the web app imports."""
        if not self.state.project_id:
            QMessageBox.information(self, "Manifest", "Open a project first.")
            return
        project = self.state.conn.execute(
            "SELECT name, slug FROM project WHERE id = ?", (self.state.project_id,)
        ).fetchone()
        slug = str(project["slug"]) if project else "project"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        suffix = "-changes" if delta else ""
        default = str(Path.home() / "Downloads" / f"{slug}-video-manifest{suffix}-{stamp}.json")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export manifest", default, "JSON (*.json)"
        )
        if not path:
            return
        settings, prefix = r2_config.settings_for_project(
            self.state.conn, self.state.project_id
        )
        try:
            build = manifest_lib.build_manifest(
                self.state.conn,
                self.state.project_id,
                bucket=settings.bucket,
                prefix=prefix,
                public_base=settings.public_base,
                delta=delta,
            )
            target = manifest_lib.write_manifest(path, build.payload)
        except manifest_lib.ManifestError as exc:
            QMessageBox.warning(self, "Export manifest", str(exc))
            return
        # A delta export becomes the next baseline, otherwise the same changes repeat forever.
        if delta:
            manifest_lib.remember(self.state.conn, self.state.project_id, build.payload)
        summary = build.payload["summary"]
        message = (
            f"{summary['assignments']} assignment(s) exported of {summary['total_approved']} approved"
            f" · {summary['skipped']} skipped"
        )
        self._log(f"manifest {target.name}: {message}")
        self.state.message("Manifest exported")
        QMessageBox.information(self, "Export manifest", f"{target}\n\n{message}")

    def validate_manifest_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Validate manifest", str(Path.home()), "JSON (*.json)"
        )
        if not path:
            return
        try:
            payload = manifest_lib.load_manifest(path)
        except manifest_lib.ManifestError as exc:
            QMessageBox.warning(self, "Validate manifest", str(exc))
            return
        QMessageBox.information(
            self,
            "Validate manifest",
            f"Valid {payload['kind']} v{payload['version']}\n"
            f"Project: {payload['project'].get('name', payload['project']['id'])}\n"
            f"Assignments: {len(payload.get('assignments', []))}\n"
            f"Removals: {len(payload.get('removals', []))}\n"
            f"{payload.get('checksum', '')}",
        )

    def _log(self, message: str) -> None:
        stamp = db.utc_now()[11:19]
        self.log.appendPlainText(f"{stamp}  {message}")

    def shutdown(self) -> None:
        try:
            self.layout_group.save()
        except (AttributeError, RuntimeError):
            pass
        if self._transfer_worker is not None:
            self._transfer_worker.cancel()
            self._transfer_worker.wait(3000)
        if self._sync_worker is not None:
            self._sync_worker.wait(3000)
        if self._scan_worker is not None:
            self._scan_worker.wait(3000)
        if self._bucket_worker is not None:
            self._bucket_worker.wait(3000)
        try:
            self.remote.shutdown()
        except (AttributeError, RuntimeError):
            pass
        self.player.stop()


def _human_size(size: int) -> str:
    size = int(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024
    return f"{size:.1f} GB"
