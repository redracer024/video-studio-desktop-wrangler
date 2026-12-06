"""Settings: locations, toolchain health, brand kit and portable metadata export."""

from __future__ import annotations

import json
import shutil
import subprocess
import webbrowser
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import db, library, transitions
from .. import r2 as r2_config
from ..paths import cache_dir, config_dir, data_dir, default_render_dir, toolchain
from ..publish import oauth, secrets, store
from ..publish import settings as publish_settings
from ..publish import youtube
from ..publish.types import THUMBNAIL_QUOTA_COST, UPLOAD_QUOTA_COST
from .scrolling import PageScroll
from .state import AppState
from .workers import DatabaseTask


class SettingsPage(QWidget):
    def __init__(self, state: AppState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = state

        self.publish_settings = publish_settings.load()
        self.r2_settings = r2_config.load_settings(self.state.conn)
        self._task: DatabaseTask | None = None
        self._cancel_flag = False
        self._events: list[str] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        container = QWidget()
        root = QVBoxLayout(container)
        root.setContentsMargins(18, 16, 18, 12)
        # The page-level container, so settings gets the same "fill the window, scroll only
        # when the form genuinely does not fit" sizing as every other page.
        scroll = PageScroll(container)
        outer.addWidget(scroll)

        title = QLabel("Settings")
        title.setObjectName("Title")
        root.addWidget(title)

        paths = QGroupBox("Locations")
        form = QFormLayout(paths)
        form.addRow("Catalog database", self._value(str(state.db_path)))
        form.addRow("Application data", self._value(str(data_dir())))
        form.addRow("Renders", self._value(str(default_render_dir())))
        form.addRow("Thumbnail cache", self._value(str(cache_dir())))
        tools = toolchain()
        form.addRow("ffmpeg", self._value(tools.ffmpeg or "not found"))
        form.addRow("ffprobe", self._value(tools.ffprobe or "not found"))
        root.addWidget(paths)

        actions = QHBoxLayout()
        for label, slot in (
            ("Open data folder", lambda: self._open(data_dir())),
            ("Back up catalog", self._backup),
            ("Export metadata (JSON)", self._export_json),
            ("Export metadata (CSV)", self._export_csv),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            actions.addWidget(button)
        actions.addStretch(1)
        root.addLayout(actions)

        brand = QGroupBox("Brand kit")
        brand_form = QFormLayout(brand)
        self.brand_name = QLineEdit("BodySignal")
        brand_form.addRow("Kit name", self.brand_name)
        self.outro_path = QLineEdit()
        outro_row = QHBoxLayout()
        outro_row.addWidget(self.outro_path, 1)
        pick_outro = QPushButton("Choose…")
        pick_outro.clicked.connect(lambda: self._pick(self.outro_path))
        outro_row.addWidget(pick_outro)
        brand_form.addRow("Outro video", self._wrap(outro_row))
        self.logo_path = QLineEdit()
        logo_row = QHBoxLayout()
        logo_row.addWidget(self.logo_path, 1)
        pick_logo = QPushButton("Choose…")
        pick_logo.clicked.connect(lambda: self._pick(self.logo_path))
        logo_row.addWidget(pick_logo)
        brand_form.addRow("Logo", self._wrap(logo_row))
        self.outro_mode = QComboBox()
        for label, value in (
            ("Append outro video exactly", "append"),
            ("Logo card", "logo_card"),
            ("Overlay logo in last seconds", "overlay"),
        ):
            self.outro_mode.addItem(label, value)
        brand_form.addRow("Outro mode", self.outro_mode)
        self.outro_duration = QDoubleSpinBox()
        self.outro_duration.setRange(0.5, 30.0)
        self.outro_duration.setValue(4.0)
        self.outro_duration.setSingleStep(0.5)
        brand_form.addRow("Outro seconds", self.outro_duration)
        self.outro_transition = QComboBox()
        self.outro_transition.setToolTip(
            "Project default for the cut into the branded ending; new assemblies start with it"
        )
        self.outro_transition.addItem("Cut (hard)", "none")
        for entry in transitions.items():
            if entry.engine == "cut":
                continue
            self.outro_transition.addItem(entry.label, entry.key)
        brand_form.addRow("Outro transition", self.outro_transition)
        self.outro_transition_duration = QDoubleSpinBox()
        self.outro_transition_duration.setRange(transitions.MIN_DURATION, transitions.MAX_DURATION)
        self.outro_transition_duration.setSingleStep(0.05)
        self.outro_transition_duration.setDecimals(2)
        self.outro_transition_duration.setSuffix(" s")
        self.outro_transition_duration.setValue(0.6)
        self.outro_transition_duration.setToolTip(
            "How long the project's default ending transition runs"
        )
        brand_form.addRow("Transition seconds", self.outro_transition_duration)
        self.cta_text = QLineEdit()
        self.cta_text.setPlaceholderText("Call to action shown on the card")
        brand_form.addRow("CTA text", self.cta_text)
        self.disclosure_text = QLineEdit()
        self.disclosure_text.setPlaceholderText("AI-generated disclosure / copyright line")
        brand_form.addRow("Disclosure", self.disclosure_text)
        save = QPushButton("Save brand kit")
        save.setObjectName("Primary")
        save.clicked.connect(self.save_brand_kit)
        brand_form.addRow("", save)

        # Accounts and publishing come before the brand kit: connecting a channel is the first
        # thing a new user needs, so it should not be below the fold.
        root.addWidget(self._build_accounts())
        root.addWidget(self._build_publishing())
        root.addWidget(self._build_r2())
        root.addWidget(brand)
        root.addStretch(1)

        self.hint = QLabel("")
        self.hint.setObjectName("Meta")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        self.state.hub.project_changed.connect(lambda _pid: self.load_brand_kit())
        self.refresh_accounts()

    def _value(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        label.setObjectName("Meta")
        return label

    @staticmethod
    def _wrap(layout: QHBoxLayout) -> QWidget:
        holder = QWidget()
        layout.setContentsMargins(0, 0, 0, 0)
        holder.setLayout(layout)
        return holder

    # ------------------------------------------------------------------ connected accounts
    def _build_accounts(self) -> QWidget:
        box = QGroupBox("Connected accounts")
        layout = QVBoxLayout(box)
        layout.setSpacing(6)

        heading = QLabel("YouTube")
        heading.setObjectName("Subtitle")
        layout.addWidget(heading)
        blurb = QLabel(
            "Select the OAuth client JSON for a Google Cloud <i>Desktop app</i> client, then connect. "
            "Authorization happens in your browser; tokens are kept in the system credential store."
        )
        blurb.setObjectName("Meta")
        blurb.setWordWrap(True)
        layout.addWidget(blurb)

        client_row = QHBoxLayout()
        client_row.addWidget(QLabel("OAuth client JSON"))
        self.client_path = QLineEdit(self.publish_settings.client_config_path)
        self.client_path.setPlaceholderText("client_secret_….json from Google Cloud → Credentials")
        client_row.addWidget(self.client_path, 1)
        pick = QPushButton("Choose…")
        pick.clicked.connect(self._pick_client_json)
        client_row.addWidget(pick)
        layout.addLayout(client_row)

        self.channel_list = QListWidget()
        self.channel_list.setMaximumHeight(96)
        layout.addWidget(self.channel_list)

        buttons = QHBoxLayout()
        self.connect_button = QPushButton("Connect YouTube account")
        self.connect_button.setObjectName("Primary")
        self.connect_button.clicked.connect(self.connect_youtube)
        buttons.addWidget(self.connect_button)
        self.reconnect_button = QPushButton("Reconnect account")
        self.reconnect_button.clicked.connect(self.reconnect_youtube)
        buttons.addWidget(self.reconnect_button)
        self.test_button = QPushButton("Test connection")
        self.test_button.setToolTip("Read your channel from YouTube to confirm the stored token still works.")
        self.test_button.clicked.connect(self.test_youtube)
        buttons.addWidget(self.test_button)
        self.disconnect_button = QPushButton("Disconnect account")
        self.disconnect_button.setToolTip("Revoke the token at Google and delete it from this machine. History is kept.")
        self.disconnect_button.clicked.connect(self.disconnect_youtube)
        buttons.addWidget(self.disconnect_button)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setToolTip("Stop waiting for the browser and close the local callback listener.")
        self.cancel_button.setVisible(False)
        self.cancel_button.clicked.connect(self.cancel_connection)
        buttons.addWidget(self.cancel_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.account_status = QLabel("Not connected.")
        self.account_status.setObjectName("Meta")
        self.account_status.setWordWrap(True)
        layout.addWidget(self.account_status)

        self.diagnostics = QPlainTextEdit()
        self.diagnostics.setReadOnly(True)
        self.diagnostics.setMaximumHeight(118)
        self.diagnostics.setObjectName("Diagnostics")
        self.diagnostics.setPlaceholderText("Account-connection diagnostics appear here")
        layout.addWidget(self.diagnostics)
        copy = QPushButton("Copy diagnostics")
        copy.clicked.connect(self._copy_diagnostics)
        layout.addWidget(copy, alignment=Qt.AlignRight)
        return box

    def _build_publishing(self) -> QWidget:
        box = QGroupBox("Publishing")
        form = QFormLayout(box)

        self.chunk_combo = QComboBox()
        for megabytes in (1, 2, 4, 8, 16, 32):
            self.chunk_combo.addItem(f"{megabytes} MiB", megabytes * 1024 * 1024)
        index = self.chunk_combo.findData(self.publish_settings.chunk_size)
        self.chunk_combo.setCurrentIndex(max(0, index))
        form.addRow("Upload chunk size", self.chunk_combo)

        self.quota_spin = QSpinBox()
        self.quota_spin.setRange(UPLOAD_QUOTA_COST, 1_000_000)
        self.quota_spin.setSingleStep(100)
        self.quota_spin.setValue(max(UPLOAD_QUOTA_COST, self.publish_settings.daily_quota_units))
        self.quota_spin.setToolTip(
            "Quota shared by everything except uploads: 10,000 units/day on a default Google "
            "project, and each custom thumbnail costs 50 units."
        )
        form.addRow("Daily quota budget (units)", self.quota_spin)

        self.upload_limit_spin = QSpinBox()
        self.upload_limit_spin.setRange(1, 10_000)
        self.upload_limit_spin.setValue(max(1, self.publish_settings.daily_upload_limit))
        self.upload_limit_spin.setToolTip(
            "videos.insert has its own bucket: 1 unit per call and 100 uploads/day by default. "
            "The queue stops starting uploads once this many ran in the last 24 hours."
        )
        form.addRow("Daily upload limit", self.upload_limit_spin)

        self.default_visibility_combo = QComboBox()
        for label, value in (("Private", "private"), ("Unlisted", "unlisted"), ("Public", "public")):
            self.default_visibility_combo.addItem(label, value)
        index = self.default_visibility_combo.findData(self.publish_settings.default_visibility)
        self.default_visibility_combo.setCurrentIndex(max(0, index))
        form.addRow("Default visibility", self.default_visibility_combo)

        self.default_tags_edit = QLineEdit(", ".join(self.publish_settings.default_tags))
        self.default_tags_edit.setPlaceholderText("shorts, bodysignal")
        form.addRow("Default tags", self.default_tags_edit)

        self.poll_check = QCheckBox("Check YouTube processing status after each upload")
        self.poll_check.setChecked(self.publish_settings.poll_processing)
        form.addRow("", self.poll_check)

        save = QPushButton("Save publishing settings")
        save.clicked.connect(self.save_publishing)
        form.addRow("", save)
        return box

    # ------------------------------------------------------------------ account actions
    def _provider(self) -> youtube.YouTubeProvider:
        return youtube.YouTubeProvider(self.state.conn)

    def _pick_client_json(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose OAuth client JSON", str(Path.home()), "JSON (*.json)"
        )
        if path:
            self.client_path.setText(path)

    def selected_account_id(self) -> str:
        item = self.channel_list.currentItem()
        return str(item.data(Qt.UserRole)) if item else ""

    def refresh_accounts(self) -> None:
        rows = store.account_rows(self.state.conn, "youtube")
        current = self.selected_account_id()
        self.channel_list.clear()
        for row in rows:
            item = QListWidgetItem(
                f"{row['channel_title'] or '(untitled channel)'}   ·   {row['channel_id']}   ·   {row['status']}"
            )
            item.setData(Qt.UserRole, row["id"])
            if row["last_error"]:
                item.setToolTip(row["last_error"])
            self.channel_list.addItem(item)
        for index in range(self.channel_list.count()):
            if self.channel_list.item(index).data(Qt.UserRole) == current:
                self.channel_list.setCurrentRow(index)
                break
        if rows and self.channel_list.currentRow() < 0:
            self.channel_list.setCurrentRow(0)

        if rows:
            connected = [row for row in rows if row["status"] == "connected"]
            primary = (connected or rows)[0]
            self.account_status.setText(
                f"✓ {primary['channel_title'] or primary['channel_id']} · {primary['channel_id']} · "
                f"{len(connected)}/{len(rows)} ready to publish · credentials in {self._store_name()}"
            )
        else:
            self.account_status.setText(
                "Not connected. Choose a Desktop-app OAuth client JSON and press Connect YouTube account."
            )
        self._set_busy(self._task is not None, self._task is not None and self._cancel_flag is False)
        self.diagnostics.setPlainText(self.diagnostics_text())

    @staticmethod
    def _store_name() -> str:
        try:
            return secrets.store().describe()
        except Exception:  # noqa: BLE001 - diagnostics must never crash settings
            return "unavailable"

    def diagnostics_text(self) -> str:
        rows = store.account_rows(self.state.conn, "youtube")
        lines = [
            f"provider            youtube (google-api-python-client: {'yes' if youtube.google_client_available() else 'no, REST fallback'})",
            f"scopes              {', '.join(oauth.YOUTUBE_SCOPES)}",
            f"credential store    {self._store_name()}",
            f"client JSON         {self.client_path.text() or '(none selected)'}",
            f"config file         {config_dir() / publish_settings.SETTINGS_FILE}",
            f"chunk size          {self.chunk_combo.currentData() // (1024 * 1024)} MiB",
            f"upload limit        {self.upload_limit_spin.value():,} uploads/day (Video Uploads bucket)",
            f"quota guard         {self.quota_spin.value():,} units/day for other calls (thumbnail = {THUMBNAIL_QUOTA_COST})",
            f"used last 24h       {store.uploads_started(self.state.conn):,} upload(s) · "
            f"{store.quota_units_used(self.state.conn):,} units",
        ]
        if not rows:
            lines.append("accounts            none")
        for row in rows:
            lines.append(
                f"account             {row['channel_title'] or '?'} · {row['channel_id']} · {row['status']}"
                f" · checked {row['last_checked_at'] or 'never'}"
            )
            if row["last_error"]:
                lines.append(f"  last error        {row['last_error'][:180]}")
        if self._events:
            lines.append("")
            lines.append("recent activity")
            lines.extend(f"  {event}" for event in self._events)
        return "\n".join(lines)

    def _copy_diagnostics(self) -> None:
        from PySide6.QtGui import QGuiApplication

        QGuiApplication.clipboard().setText(self.diagnostics.toPlainText())
        self.hint.setText("Diagnostics copied (no secrets included)")

    def connect_youtube(self) -> None:
        client = self.client_path.text().strip()
        if not client:
            self._pick_client_json()
            client = self.client_path.text().strip()
        if not client:
            QMessageBox.information(self, "No client JSON", "Choose the Desktop-app OAuth client JSON first.")
            return
        self.publish_settings.client_config_path = client
        publish_settings.save(self.publish_settings)
        self._cancel_flag = False

        def action(conn):
            # A *new* provider over this worker-owned connection: nothing thread-bound is shared
            # with the GUI, which is what used to raise the SQLite ProgrammingError here.
            provider = youtube.YouTubeProvider(conn)
            return provider.connect(client, open_browser=webbrowser.open, cancel=lambda: self._cancel_flag)

        self._start_task(
            action,
            self._connect_finished,
            busy_text="Waiting for authorization in your browser… (Cancel stops the wait)",
            cancellable=True,
        )

    def cancel_connection(self) -> None:
        self._cancel_flag = True
        if self._task is not None:
            self._task.cancel()
        self.account_status.setText("Canceling authorization…")
        self._log("cancel requested")

    def _connect_finished(self, channel) -> None:
        title = getattr(channel, "title", "") or getattr(channel, "channel_id", "")
        handle = getattr(channel, "handle", "")
        label = f"Connected to {title}" + (f" ({handle})" if handle else "")
        self.account_status.setText(label)
        self.state.message(f"YouTube account connected: {title}")
        self._log(label)
        self.refresh_accounts()

    def reconnect_youtube(self) -> None:
        self.connect_youtube()

    def test_youtube(self) -> None:
        account_id = self.selected_account_id()
        if not account_id:
            QMessageBox.information(self, "No account", "Connect a YouTube account first.")
            return

        def action(conn):
            return youtube.YouTubeProvider(conn).test_connection(account_id)

        def done(channel) -> None:
            self.account_status.setText(f"Connection OK · {channel.label}")
            self.state.message("YouTube connection OK")
            self._log(f"connection OK · {channel.label}")
            self.refresh_accounts()

        self._start_task(action, done, busy_text="Contacting YouTube…")

    def disconnect_youtube(self) -> None:
        account_id = self.selected_account_id()
        if not account_id:
            return
        row = store.account(self.state.conn, account_id)
        name = (row["channel_title"] if row else "") or "this account"
        answer = QMessageBox.question(
            self,
            "Disconnect YouTube",
            f"Disconnect {name}?\n\nStored credentials are deleted and any pending uploads will need re-authorization. "
            "Publishing history is kept.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        def action(conn):
            youtube.YouTubeProvider(conn).disconnect(account_id)
            return name

        def done(_name) -> None:
            self.account_status.setText("Disconnected.")
            self._log("account disconnected; history kept")
            self.refresh_accounts()

        self._start_task(action, done, busy_text="Disconnecting…")

    # ------------------------------------------------------------------ background work
    def _start_task(
        self,
        action,
        on_success,
        *,
        busy_text: str,
        cancellable: bool = False,
    ) -> None:
        """Run one account operation on a worker with its own database connection."""
        if self._task is not None:
            self.state.message("An account operation is already running")
            return
        task = DatabaseTask(self.state.db_path, action, self)
        self._task = task
        self._set_busy(True, cancellable)
        self.account_status.setText(busy_text)
        self._log(busy_text)

        def succeeded(result) -> None:
            self._task = None
            self._set_busy(False)
            on_success(result)

        def failed(message: str, kind: str) -> None:
            self._task = None
            self._set_busy(False)
            self._log(f"failed [{kind}]: {message}")
            self.refresh_accounts()
            # Set the message *after* the refresh so it is not replaced by the account summary.
            self.account_status.setText(f"Failed: {message}")
            if kind != "canceled":
                QMessageBox.warning(self, "Connection problem", message[:1500])

        task.succeeded.connect(succeeded)
        task.failed.connect(failed)
        task.start()

    def _set_busy(self, busy: bool, cancellable: bool = False) -> None:
        for button in (
            getattr(self, "connect_button", None),
            getattr(self, "reconnect_button", None),
            getattr(self, "test_button", None),
            getattr(self, "disconnect_button", None),
        ):
            if button is not None:
                button.setEnabled(not busy)
        if getattr(self, "cancel_button", None) is not None:
            self.cancel_button.setVisible(busy and cancellable)

    def _log(self, message: str) -> None:
        stamp = db.utc_now()[11:19]
        self._events.append(f"{stamp}  {message}")
        del self._events[:-12]
        if getattr(self, "diagnostics", None) is not None:
            self.diagnostics.setPlainText(self.diagnostics_text())

    def save_publishing(self) -> None:
        self.publish_settings.chunk_size = int(self.chunk_combo.currentData())
        self.publish_settings.daily_quota_units = int(self.quota_spin.value())
        self.publish_settings.daily_upload_limit = int(self.upload_limit_spin.value())
        self.publish_settings.default_visibility = str(self.default_visibility_combo.currentData())
        self.publish_settings.default_tags = [
            tag.strip() for tag in self.default_tags_edit.text().split(",") if tag.strip()
        ]
        self.publish_settings.poll_processing = self.poll_check.isChecked()
        publish_settings.save(self.publish_settings)
        self.hint.setText("Publishing settings saved")
        self.state.message("Publishing settings saved")
        self.refresh_accounts()

    # ------------------------------------------------------------------ Cloudflare R2
    def _build_r2(self) -> QWidget:
        box = QGroupBox("Cloudflare R2")
        form = QFormLayout(box)

        blurb = QLabel(
            "S3-compatible storage for handbook clips (bucket bodysignal-media). "
            "Secrets stay in the system credential store; the database only keeps references."
        )
        blurb.setObjectName("Meta")
        blurb.setWordWrap(True)
        form.addRow(blurb)

        self.r2_account = QLineEdit(self.r2_settings.account_id)
        self.r2_account.setPlaceholderText("Cloudflare account ID")
        form.addRow("Account ID", self.r2_account)
        self.r2_key_id = QLineEdit(self.r2_settings.access_key_id)
        self.r2_key_id.setPlaceholderText("R2 API token key / access key ID")
        form.addRow("Access key ID", self.r2_key_id)
        self.r2_secret = QLineEdit(r2_config.load_secret())
        self.r2_secret.setEchoMode(QLineEdit.Password)
        self.r2_secret.setPlaceholderText("Secret access key (stored securely, never shown)")
        form.addRow("Secret access key", self.r2_secret)
        self.r2_bucket = QLineEdit(self.r2_settings.bucket or r2_config.DEFAULT_BUCKET)
        form.addRow("Bucket", self.r2_bucket)
        self.r2_endpoint = QLineEdit(self.r2_settings.endpoint_url)
        self.r2_endpoint.setPlaceholderText("https://<account>.r2.cloudflarestorage.com (auto from account ID)")
        form.addRow("Endpoint URL", self.r2_endpoint)
        self.r2_public_base = QLineEdit(self.r2_settings.public_base or r2_config.DEFAULT_PUBLIC_BASE)
        form.addRow("Public base URL", self.r2_public_base)
        self.r2_backend = QLineEdit(self.r2_settings.backend_url)
        self.r2_backend.setPlaceholderText("https://bodysignal.example (BodySignal studio API)")
        form.addRow("Backend URL", self.r2_backend)
        self.r2_backend_token = QLineEdit(r2_config.load_backend_token(self.state.conn))
        self.r2_backend_token.setEchoMode(QLineEdit.Password)
        self.r2_backend_token.setPlaceholderText("Studio bearer token (stored securely)")
        form.addRow("Backend token", self.r2_backend_token)

        transfer_row = QHBoxLayout()
        self.r2_concurrency = QSpinBox()
        self.r2_concurrency.setRange(1, 16)
        self.r2_concurrency.setValue(self.r2_settings.concurrency)
        self.r2_concurrency.setToolTip("Parallel part uploads for one file")
        transfer_row.addWidget(QLabel("Concurrency"))
        transfer_row.addWidget(self.r2_concurrency)
        self.r2_threshold = QSpinBox()
        self.r2_threshold.setRange(8, 512)
        self.r2_threshold.setSuffix(" MiB")
        self.r2_threshold.setValue(self.r2_settings.multipart_threshold_mb)
        self.r2_threshold.setToolTip("Files above this size upload in multipart chunks")
        transfer_row.addWidget(QLabel("Multipart from"))
        transfer_row.addWidget(self.r2_threshold)
        transfer_row.addStretch(1)
        transfer_holder = QWidget()
        transfer_holder.setLayout(transfer_row)
        form.addRow("Transfers", transfer_holder)

        buttons = QHBoxLayout()
        save = QPushButton("Save R2 settings")
        save.setObjectName("Primary")
        save.clicked.connect(self.save_r2)
        buttons.addWidget(save)
        self.r2_test_button = QPushButton("Test connection")
        self.r2_test_button.setToolTip("Head the bucket to confirm the credentials work. Nothing is uploaded.")
        self.r2_test_button.clicked.connect(self.test_r2)
        buttons.addWidget(self.r2_test_button)
        copy = QPushButton("Copy diagnostics")
        copy.clicked.connect(self._copy_r2_diagnostics)
        buttons.addWidget(copy)
        buttons.addStretch(1)
        buttons_holder = QWidget()
        buttons_holder.setLayout(buttons)
        form.addRow("", buttons_holder)

        self.r2_status = QLabel("Not tested.")
        self.r2_status.setObjectName("Meta")
        self.r2_status.setWordWrap(True)
        form.addRow("Status", self.r2_status)

        self.r2_diag = QPlainTextEdit()
        self.r2_diag.setReadOnly(True)
        self.r2_diag.setMaximumHeight(110)
        self.r2_diag.setObjectName("Diagnostics")
        self.r2_diag.setPlaceholderText("R2 diagnostics appear here (no secrets included)")
        form.addRow(self.r2_diag)
        self._refresh_r2_diag()
        return box

    def _collect_r2(self) -> "r2_config.R2Settings":
        settings = self.r2_settings
        settings.account_id = self.r2_account.text().strip()
        settings.access_key_id = self.r2_key_id.text().strip()
        settings.bucket = self.r2_bucket.text().strip() or r2_config.DEFAULT_BUCKET
        settings.endpoint_url = self.r2_endpoint.text().strip()
        settings.public_base = self.r2_public_base.text().strip() or r2_config.DEFAULT_PUBLIC_BASE
        settings.backend_url = self.r2_backend.text().strip()
        settings.concurrency = int(self.r2_concurrency.value())
        settings.multipart_threshold_mb = int(self.r2_threshold.value())
        return settings

    def _refresh_r2_diag(self) -> None:
        self.r2_diag.setPlainText("\n".join(r2_config.diagnostics_hint(self._collect_r2())))

    def _copy_r2_diagnostics(self) -> None:
        from PySide6.QtGui import QGuiApplication

        QGuiApplication.clipboard().setText(self.r2_diag.toPlainText())
        self.hint.setText("R2 diagnostics copied (no secrets included)")

    def save_r2(self) -> None:
        settings = self._collect_r2()
        try:
            r2_config.save_settings(
                self.state.conn, settings,
                secret_access_key=self.r2_secret.text(),
                backend_token=self.r2_backend_token.text(),
            )
        except Exception as exc:  # noqa: BLE001 - credential stores fail in surprising ways
            QMessageBox.warning(self, "R2 settings", f"Could not save: {exc}")
            return
        self.r2_settings = settings
        self._refresh_r2_diag()
        self.r2_status.setText("Saved.")
        self.hint.setText("R2 settings saved")
        self.state.message("R2 settings saved")

    def test_r2(self) -> None:
        settings = self._collect_r2()

        def action(conn):
            client = r2_config.R2Client(settings)
            return client.test_connection()

        def done(result) -> None:
            self.r2_status.setText(
                f"Connected to bucket {result['bucket']} ({result['latency_ms']} ms)."
            )
            self._log(f"r2 connection OK · {result['bucket']}")
            self.state.message("R2 connection OK")

        self._start_task(action, done, busy_text="Contacting R2…")

    # ------------------------------------------------------------------ brand kit
    def load_brand_kit(self) -> None:
        if not self.state.project_id:
            return
        row = self.state.conn.execute(
            "SELECT * FROM brand_kit WHERE project_id = ? ORDER BY updated_at DESC LIMIT 1", (self.state.project_id,)
        ).fetchone()
        if row is None:
            self.hint.setText("No brand kit saved yet for this project.")
            return
        self.brand_name.setText(row["name"])
        self.outro_path.setText(row["outro_path"])
        self.logo_path.setText(row["logo_path"])
        index = self.outro_mode.findData(row["outro_mode"])
        if index >= 0:
            self.outro_mode.setCurrentIndex(index)
        self.outro_duration.setValue(float(row["outro_duration_s"]))
        keys = set(row.keys())
        if "outro_transition" in keys:
            picked = self.outro_transition.findData(row["outro_transition"])
            self.outro_transition.setCurrentIndex(max(0, picked))
            self.outro_transition_duration.setValue(
                float(row["outro_transition_duration_s"] or 0.6)
            )
        self.cta_text.setText(row["cta_text"])
        self.disclosure_text.setText(row["disclosure_text"])
        self.hint.setText(f"Brand kit '{row['name']}' loaded")

    def save_brand_kit(self) -> None:
        if not self.state.project_id:
            QMessageBox.warning(self, "No project", "Create or select a project first.")
            return
        name = self.brand_name.text().strip() or "Default"
        now = db.utc_now()
        with db.transaction(self.state.conn):
            existing = self.state.conn.execute(
                "SELECT id FROM brand_kit WHERE project_id = ? AND name = ?", (self.state.project_id, name)
            ).fetchone()
            if existing:
                self.state.conn.execute(
                    "UPDATE brand_kit SET logo_path = ?, outro_path = ?, outro_mode = ?, outro_duration_s = ?,"
                    " cta_text = ?, disclosure_text = ?, outro_transition = ?,"
                    " outro_transition_duration_s = ?, updated_at = ? WHERE id = ?",
                    (
                        self.logo_path.text().strip(),
                        self.outro_path.text().strip(),
                        self.outro_mode.currentData(),
                        self.outro_duration.value(),
                        self.cta_text.text().strip(),
                        self.disclosure_text.text().strip(),
                        str(self.outro_transition.currentData() or "none"),
                        float(self.outro_transition_duration.value()),
                        now,
                        existing["id"],
                    ),
                )
            else:
                self.state.conn.execute(
                    "INSERT INTO brand_kit (id, project_id, name, logo_path, outro_path, outro_mode, outro_duration_s,"
                    " cta_text, disclosure_text, outro_transition, outro_transition_duration_s,"
                    " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        db.new_id(),
                        self.state.project_id,
                        name,
                        self.logo_path.text().strip(),
                        self.outro_path.text().strip(),
                        self.outro_mode.currentData(),
                        self.outro_duration.value(),
                        self.cta_text.text().strip(),
                        self.disclosure_text.text().strip(),
                        str(self.outro_transition.currentData() or "none"),
                        float(self.outro_transition_duration.value()),
                        now,
                        now,
                    ),
                )
            db.audit(self.state.conn, "brand_kit.saved", name, {})
        self.hint.setText(f"Saved brand kit '{name}'")
        self.state.message("Brand kit saved")

    # ------------------------------------------------------------------ misc actions
    def _pick(self, target: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose file", str(Path.home()), "Media (*.mp4 *.mov *.png *.jpg *.jpeg *.webp)"
        )
        if path:
            target.setText(path)

    def _open(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
        except OSError as exc:
            QMessageBox.warning(self, "Could not open", str(exc))

    def _backup(self) -> None:
        target = data_dir() / f"library-backup-{db.utc_now().replace(':', '')}.sqlite3"
        try:
            destination = db.connect(target)
            with destination:
                self.state.conn.backup(destination)
            destination.close()
        except Exception as exc:
            QMessageBox.critical(self, "Backup failed", str(exc))
            return
        self.hint.setText(f"Backed up catalog to {target}")
        self.state.message("Catalog backed up")

    def _export(self, fmt: str) -> None:
        suffix = ".csv" if fmt == "csv" else ".json"
        path, _ = QFileDialog.getSaveFileName(
            self, "Export metadata", str(Path.home() / f"clips{suffix}"), f"*.{fmt.lstrip('.')}"
        )
        if not path:
            return
        filt = self.state.filter()
        filt.limit = None
        library.write_metadata(self.state.conn, filt, Path(path), fmt)
        self.hint.setText(f"Wrote {path}")
        self.state.message("Metadata exported")

    def _export_json(self) -> None:
        self._export("json")

    def _export_csv(self) -> None:
        self._export("csv")
