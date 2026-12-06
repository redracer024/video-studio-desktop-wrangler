"""Send a clip or render to the other connected platforms through Zernio.

The dialog is deliberately conservative: the default action saves a **draft** inside Zernio and
nothing leaves the app until the user picks "Publish now" (which asks again). The API key goes to
the OS credential store, never to the catalogue, a settings file or a log line.

Network work runs in a small :class:`QThread` so a multi-hundred-megabyte upload cannot freeze
the window, and real byte progress is reported by the streaming PUT.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QDateTime, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..publish import zernio, zernio_store
from ..publish.types import PublishError, format_bytes
from .state import AppState

TIMING_MODES = (("Save as draft", "draft"), ("Schedule for later", "schedule"), ("Publish now", "publish"))
HISTORY_COLUMNS = ("Created", "Platforms", "Status", "Title", "Zernio id")


def _remote_status(raw: str, mode: str) -> str:
    """Map Zernio's post status onto the local vocabulary."""
    status = (raw or "").lower()
    mapping = {
        "draft": "draft",
        "scheduled": "scheduled",
        "queued": "scheduled",
        "pending": "publishing",
        "publishing": "publishing",
        "processing": "publishing",
        "published": "published",
        "partial": "partial",
        "failed": "failed",
    }
    if status in mapping:
        return mapping[status]
    return {"draft": "draft", "schedule": "scheduled", "publish": "publishing"}.get(mode, "publishing")


class SendWorker(QThread):
    """Upload one file and create the post, off the GUI thread."""

    progress = Signal(int, int)
    completed = Signal(str, str, str)  # remote id, status, media url
    failed = Signal(str)

    def __init__(
        self,
        client: zernio.ZernioClient,
        path: Path,
        payload: dict[str, Any],
        idempotency_key: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.path = path
        self.payload = payload
        self.idempotency_key = idempotency_key
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:  # pragma: no cover - exercised through the dialog
        try:
            uploaded = self.client.upload_media(
                self.path,
                on_progress=lambda sent, total: self.progress.emit(sent, total),
                cancel=lambda: self._cancel,
            )
            post = self.client.create_post(
                media_url=uploaded.public_url,
                media_type=uploaded.media_type,
                idempotency_key=self.idempotency_key,
                **self.payload,
            )
            self.completed.emit(post.id, post.status, uploaded.public_url)
        except PublishError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 - a crashed worker must still free the dialog
            self.failed.emit(f"Unexpected Zernio failure: {exc}")


class ZernioDialog(QDialog):
    """Key setup, destination accounts, media and one post at a time."""

    send_finished = Signal(bool, str)  # success, message

    def __init__(
        self,
        state: AppState,
        parent: QWidget | None = None,
        *,
        client: zernio.ZernioClient | None = None,
        preset_file: str = "",
        preset_asset_id: str = "",
        preset_title: str = "",
        preset_caption: str = "",
    ) -> None:
        super().__init__(parent)
        self.state = state
        self._client = client
        self._accounts: list[zernio.ZernioAccount] = []
        self._worker: SendWorker | None = None
        self._local_post_id = ""
        self._pending_mode = "draft"
        self._pending_scheduled = ""
        self.asset_id = preset_asset_id

        self.setWindowTitle("Send to other platforms · Zernio")
        self.setMinimumSize(760, 820)
        root = QVBoxLayout(self)
        root.setSpacing(10)

        header = QLabel("Publish the same file to TikTok, Instagram, Facebook, YouTube and more")
        header.setObjectName("Subtitle")
        header.setWordWrap(True)
        root.addWidget(header)

        root.addWidget(self._build_key_box())
        root.addWidget(self._build_accounts_box(), 2)
        root.addWidget(self._build_post_box())
        root.addWidget(self._build_history_box(), 2)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        buttons = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setObjectName("Meta")
        self.status_label.setWordWrap(True)
        buttons.addWidget(self.status_label, 1)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        buttons.addWidget(close_button)
        self.send_button = QPushButton("Send to Zernio")
        self.send_button.setDefault(True)
        self.send_button.clicked.connect(self.send)
        buttons.addWidget(self.send_button)
        root.addLayout(buttons)

        if preset_file:
            self.media_edit.setText(preset_file)
        if preset_title:
            self.title_edit.setText(preset_title)
        if preset_caption:
            self.caption_edit.setPlainText(preset_caption)

        self._refresh_key_state()
        self.refresh_history()
        if zernio.api_key():
            self.refresh_accounts(silent=True)

    # ------------------------------------------------------------------ widgets
    def _build_key_box(self) -> QWidget:
        box = QGroupBox("Zernio API key")
        layout = QGridLayout(box)
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.Password)
        self.key_edit.setPlaceholderText("Paste the key from zernio.com → dashboard → API keys")
        layout.addWidget(self.key_edit, 0, 0, 1, 3)
        save_button = QPushButton("Save to keyring")
        save_button.clicked.connect(self.save_key)
        layout.addWidget(save_button, 0, 3)
        forget_button = QPushButton("Forget key")
        forget_button.clicked.connect(self.forget_key)
        layout.addWidget(forget_button, 0, 4)
        self.key_label = QLabel("")
        self.key_label.setObjectName("Meta")
        self.key_label.setWordWrap(True)
        layout.addWidget(self.key_label, 1, 0, 1, 5)
        return box

    def _build_accounts_box(self) -> QWidget:
        box = QGroupBox("Destination accounts")
        layout = QVBoxLayout(box)
        self.account_table = QTableWidget(0, 4)
        self.account_table.setHorizontalHeaderLabels(("", "Platform", "Account", "Profile"))
        self.account_table.verticalHeader().setVisible(False)
        self.account_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.account_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.account_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.account_table.setMinimumHeight(150)
        layout.addWidget(self.account_table, 1)

        row = QHBoxLayout()
        refresh = QPushButton("Refresh accounts")
        refresh.clicked.connect(lambda: self.refresh_accounts())
        row.addWidget(refresh)
        self.select_all_check = QCheckBox("Select all")
        self.select_all_check.stateChanged.connect(self._select_all_accounts)
        row.addWidget(self.select_all_check)
        hint = QLabel("Accounts are connected in the Zernio dashboard.")
        hint.setObjectName("Meta")
        row.addWidget(hint, 1)
        layout.addLayout(row)
        return box

    def _build_post_box(self) -> QWidget:
        box = QGroupBox("Post")
        form = QFormLayout(box)
        media_row = QWidget()
        media_layout = QHBoxLayout(media_row)
        media_layout.setContentsMargins(0, 0, 0, 0)
        self.media_edit = QLineEdit()
        self.media_edit.setPlaceholderText("Clip, render or image to send")
        media_layout.addWidget(self.media_edit, 1)
        browse = QPushButton("Choose…")
        browse.clicked.connect(self.choose_file)
        media_layout.addWidget(browse)
        form.addRow("File", media_row)

        self.title_edit = QLineEdit()
        self.title_edit.setMaxLength(200)
        form.addRow("Title", self.title_edit)
        self.caption_edit = QPlainTextEdit()
        self.caption_edit.setFixedHeight(80)
        self.caption_edit.setPlaceholderText("Caption / description used by every selected platform")
        form.addRow("Caption", self.caption_edit)

        timing_row = QWidget()
        timing_layout = QHBoxLayout(timing_row)
        timing_layout.setContentsMargins(0, 0, 0, 0)
        self.timing_combo = QComboBox()
        for label, value in TIMING_MODES:
            self.timing_combo.addItem(label, value)
        self.timing_combo.currentIndexChanged.connect(self._timing_changed)
        timing_layout.addWidget(self.timing_combo)
        self.schedule_edit = QDateTimeEdit(QDateTime.currentDateTime().addSecs(3600))
        self.schedule_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.schedule_edit.setCalendarPopup(True)
        self.schedule_edit.setEnabled(False)
        timing_layout.addWidget(self.schedule_edit, 1)
        form.addRow("When", timing_row)
        return box

    def _build_history_box(self) -> QWidget:
        box = QGroupBox("Recent Zernio posts")
        layout = QVBoxLayout(box)
        self.history = QTableWidget(0, len(HISTORY_COLUMNS))
        self.history.setHorizontalHeaderLabels(HISTORY_COLUMNS)
        self.history.verticalHeader().setVisible(False)
        self.history.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.history.setSelectionBehavior(QAbstractItemView.SelectRows)
        header = self.history.horizontalHeader()
        for index in range(len(HISTORY_COLUMNS) - 1):
            header.setSectionResizeMode(index, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(len(HISTORY_COLUMNS) - 1, QHeaderView.Stretch)
        self.history.setMinimumHeight(150)
        layout.addWidget(self.history, 1)
        return box

    # ------------------------------------------------------------------ key
    @property
    def client(self) -> zernio.ZernioClient:
        if self._client is None:
            self._client = zernio.ZernioClient()
        return self._client

    def _refresh_key_state(self) -> None:
        source = zernio.key_source()
        stored = zernio.api_key()
        if stored:
            self.key_label.setText(f"Key {zernio.masked(stored)} · stored in {source}")
        else:
            self.key_label.setText(
                "No key stored. Paste one above, or export ZERNIO_API_KEY for this shell."
            )

    def save_key(self) -> bool:
        try:
            zernio.save_api_key(self.key_edit.text())
        except PublishError as exc:
            QMessageBox.warning(self, "Zernio key not saved", str(exc))
            return False
        self.key_edit.clear()
        self._client = None
        self._refresh_key_state()
        self.status_label.setText("API key stored in the system credential store.")
        self.refresh_accounts(silent=True)
        return True

    def forget_key(self) -> None:
        zernio.clear_api_key()
        self._client = None
        self._accounts = []
        self.account_table.setRowCount(0)
        self._refresh_key_state()
        self.status_label.setText("Zernio API key removed from this machine.")

    # ------------------------------------------------------------------ accounts
    def refresh_accounts(self, *, silent: bool = False) -> bool:
        try:
            accounts = self.client.accounts()
        except PublishError as exc:
            if not silent:
                QMessageBox.warning(self, "Zernio accounts unavailable", str(exc))
            self.status_label.setText(str(exc))
            return False
        self._accounts = accounts
        self.account_table.setRowCount(0)
        for account in accounts:
            row = self.account_table.rowCount()
            self.account_table.insertRow(row)
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(Qt.Checked if account.active else Qt.Unchecked)
            check.setData(Qt.UserRole, account.id)
            self.account_table.setItem(row, 0, check)
            self.account_table.setItem(row, 1, QTableWidgetItem(account.platform))
            self.account_table.setItem(row, 2, QTableWidgetItem(account.username or account.display_name))
            self.account_table.setItem(row, 3, QTableWidgetItem(account.profile_name or account.profile_id))
        if not accounts:
            self.status_label.setText(
                "Zernio reports no connected accounts. Connect one at zernio.com, then refresh."
            )
        else:
            self.status_label.setText(f"{len(accounts)} connected Zernio account(s).")
        return True

    def _select_all_accounts(self, state: int) -> None:
        target = Qt.Checked if Qt.CheckState(state) == Qt.Checked else Qt.Unchecked
        for row in range(self.account_table.rowCount()):
            item = self.account_table.item(row, 0)
            if item is not None:
                item.setCheckState(target)

    def selected_accounts(self) -> list[zernio.ZernioAccount]:
        by_id = {account.id: account for account in self._accounts}
        out: list[zernio.ZernioAccount] = []
        for row in range(self.account_table.rowCount()):
            item = self.account_table.item(row, 0)
            if item is None or Qt.CheckState(item.checkState()) != Qt.Checked:
                continue
            account = by_id.get(str(item.data(Qt.UserRole) or ""))
            if account is not None:
                out.append(account)
        return out

    # ------------------------------------------------------------------ post
    def choose_file(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self, "Choose the file to send", "", "Media (*.mp4 *.mov *.m4v *.webm *.jpg *.jpeg *.png)"
        )
        if path:
            self.media_edit.setText(path)

    def _timing_changed(self, *_args: object) -> None:
        self.schedule_edit.setEnabled(self.timing_combo.currentData() == "schedule")

    def timing_mode(self) -> str:
        return str(self.timing_combo.currentData() or "draft")

    def scheduled_for(self) -> datetime | None:
        local = self.schedule_edit.dateTime().toPython()
        if local.tzinfo is None:
            local = local.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return local

    def send(self) -> bool:
        """Validate, record the attempt, then hand the transfer to a worker thread."""
        if self._worker is not None and self._worker.isRunning():
            return False
        path = Path(self.media_edit.text().strip())
        if not path.is_file():
            self.status_label.setText("Choose an existing file to send first.")
            return False
        accounts = self.selected_accounts()
        if not accounts:
            self.status_label.setText("Tick at least one Zernio account, or refresh the list.")
            return False
        if not self.caption_edit.toPlainText().strip() and not self.title_edit.text().strip():
            self.status_label.setText("Give the post a caption or a title.")
            return False

        mode = self.timing_mode()
        scheduled = ""
        if mode == "schedule":
            moment = self.scheduled_for()
            assert moment is not None
            if moment <= datetime.now().astimezone():
                self.status_label.setText("Pick a future time, or switch to draft.")
                return False
            scheduled = moment.astimezone().isoformat(timespec="seconds")
        if mode == "publish":
            answer = QMessageBox.question(
                self,
                "Publish now?",
                f"Send {path.name} to {len(accounts)} account(s) immediately?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return False

        previous = zernio_store.duplicate_of(self.state.conn, str(path), accounts)
        if previous is not None:
            answer = QMessageBox.question(
                self,
                "Already sent?",
                f"{path.name} was already sent to these accounts on {previous['created_at'][:16]} "
                f"({previous['status']}). Send it again?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                self.status_label.setText("Send canceled; the earlier post history is unchanged.")
                return False

        local = zernio_store.create_post(
            self.state.conn,
            title=self.title_edit.text().strip(),
            content=self.caption_edit.toPlainText().strip(),
            media_path=str(path),
            accounts=accounts,
            status="draft" if mode == "draft" else "scheduled" if mode == "schedule" else "publishing",
            scheduled_for=scheduled,
            asset_id=self.asset_id,
        )
        self._local_post_id = local["id"]
        self._pending_mode = mode
        self._pending_scheduled = scheduled

        payload: dict[str, Any] = {
            "content": self.caption_edit.toPlainText().strip(),
            "title": self.title_edit.text().strip(),
            "accounts": accounts,
            "is_draft": mode == "draft",
            "publish_now": mode == "publish",
        }
        if scheduled:
            payload["scheduled_for"] = scheduled

        self.send_button.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.status_label.setText(f"Uploading {path.name} to Zernio…")
        worker = SendWorker(
            self.client, path, payload, zernio.new_idempotency_key(), parent=self
        )
        worker.progress.connect(self._on_progress)
        worker.completed.connect(self._on_completed)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(lambda: self.send_button.setEnabled(True))
        self._worker = worker
        worker.start()
        return True

    # ------------------------------------------------------------------ results
    def _on_progress(self, sent: int, total: int) -> None:
        percent = int(sent * 100 / total) if total else 0
        self.progress.setValue(max(0, min(100, percent)))
        self.status_label.setText(f"Uploading to Zernio… {format_bytes(sent)} of {format_bytes(total)}")

    def _on_completed(self, remote_id: str, status: str, media_url: str) -> None:
        if self._local_post_id:
            zernio_store.mark_uploaded(
                self.state.conn,
                self._local_post_id,
                media_url=media_url,
                remote_id=remote_id,
                status=_remote_status(status, self._pending_mode),
                scheduled_for=self._pending_scheduled,
            )
        self.progress.setValue(100)
        self.progress.setVisible(False)
        mode = self._pending_mode
        wording = {
            "draft": "Saved as a draft in Zernio",
            "schedule": f"Scheduled in Zernio for {self._pending_scheduled[:16].replace('T', ' ')}",
            "publish": "Handed to Zernio for publishing",
        }[mode]
        message = f"{wording} (post {remote_id or 'unknown'})."
        self.status_label.setText(message)
        self._refresh_key_state()
        self.refresh_history()
        self.send_finished.emit(True, message)

    def _on_failed(self, message: str) -> None:
        if self._local_post_id:
            zernio_store.mark_failed(self.state.conn, self._local_post_id, message)
        self.progress.setVisible(False)
        self.status_label.setText(message)
        self.refresh_history()
        self.send_finished.emit(False, message)

    def refresh_history(self) -> None:
        rows = zernio_store.recent_posts(self.state.conn, limit=25)
        self.history.setRowCount(0)
        for row in rows:
            index = self.history.rowCount()
            self.history.insertRow(index)
            title = row["title"] or Path(row["media_path"]).name
            cells = (
                row["created_at"][:16].replace("T", " "),
                zernio_store.platforms_label(row) or "-",
                row["status"],
                title,
                row["remote_id"] or row["error"][:40] or "-",
            )
            for column, text in enumerate(cells):
                self.history.setItem(index, column, QTableWidgetItem(str(text)))

    # ------------------------------------------------------------------ lifecycle
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(5000)
        super().closeEvent(event)


__all__ = ["HISTORY_COLUMNS", "SendWorker", "TIMING_MODES", "ZernioDialog"]
