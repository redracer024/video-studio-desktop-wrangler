"""Zernio dialog tests: the real widgets, offscreen, with a fake API client."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from videostudio import db  # noqa: E402
from videostudio.publish import secrets as publish_secrets  # noqa: E402
from videostudio.publish import zernio, zernio_store  # noqa: E402
from videostudio.publish.queue import PublishQueue, QueueOptions  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402
from videostudio.ui.zernio_dialog import ZernioDialog  # noqa: E402

from fake_publish import FakePublishProvider, MemoryCredentialStore, make_asset  # noqa: E402

KEY = "sk_" + "abcdef0123456789" * 2


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch):
    seen: list[str] = []

    def record(kind, answer=QMessageBox.Ok):
        def _dialog(*args, **kwargs):
            seen.append(f"{kind}: {args[2] if len(args) > 2 else ''}")
            return answer

        return staticmethod(_dialog)

    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, name, record(name))
    monkeypatch.setattr(QMessageBox, "question", record("question", QMessageBox.No))
    return seen


@pytest.fixture()
def credentials(monkeypatch):
    store = MemoryCredentialStore()
    publish_secrets.set_store(store)
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    yield store
    publish_secrets.set_store(None)


class FakeZernioClient:
    def __init__(self) -> None:
        self.accounts_list = [
            zernio.ZernioAccount(id="acc-tiktok", platform="tiktok", username="@studio", profile_id="p1"),
            zernio.ZernioAccount(id="acc-ig", platform="instagram", username="studio.ig", profile_id="p1"),
        ]
        self.uploads: list[Path] = []
        self.posts: list[dict] = []

    def accounts(self):
        return list(self.accounts_list)

    def upload_media(self, path, *, on_progress=None, cancel=None, **_kwargs):
        self.uploads.append(Path(path))
        if on_progress is not None:
            on_progress(5, 10)
            on_progress(10, 10)
        return zernio.PresignedUpload(
            upload_url="https://upload.invalid/put",
            public_url="https://media.zernio.com/temp/clip.mp4",
            media_type="video",
            bytes_sent=10,
        )

    def create_post(self, **kwargs):
        self.posts.append(kwargs)
        return zernio.ZernioPost(
            id="65f1c0a9e2b5af0012ab34cd",
            status="draft" if kwargs.get("is_draft") else "scheduled",
        )


@pytest.fixture()
def ui_state(qapp, tmp_path):
    conn = db.open_database(tmp_path / "zernio-ui.sqlite3")
    project = db.get_or_create_project(conn, "Alpha")
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"video-bytes")
    asset_id = make_asset(conn, clip, project_id=project["id"], title="Clip")
    state = AppState(conn=conn, db_path=tmp_path / "zernio-ui.sqlite3")
    state.set_project(project["id"])
    yield state, clip, asset_id
    conn.close()


def pump(app, seconds: float = 0.01) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def wait_for(app, condition, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


def close_dialog(dialog, app) -> None:
    """Close and delete the widget so no live Qt object outlives the QApplication."""
    dialog.close()
    dialog.deleteLater()
    app.processEvents()


def make_dialog(state, clip, client=None, **kwargs):
    return ZernioDialog(state, client=client or FakeZernioClient(), preset_file=str(clip), **kwargs)


# ---------------------------------------------------------------------- tests
def test_dialog_lists_accounts_and_defaults_to_a_draft(qapp, credentials, ui_state):
    state, clip, _asset_id = ui_state
    dialog = make_dialog(state, clip, preset_title="Episode 1", preset_caption="Caption")
    assert dialog.timing_mode() == "draft"
    assert dialog.schedule_edit.isEnabled() is False
    assert dialog.refresh_accounts() is True
    assert dialog.account_table.rowCount() == 2
    assert dialog.account_table.item(0, 1).text() == "tiktok"
    dialog.select_all_check.setChecked(True)
    assert [account.id for account in dialog.selected_accounts()] == ["acc-tiktok", "acc-ig"]
    close_dialog(dialog, qapp)


def test_key_is_saved_to_the_credential_store(qapp, credentials, ui_state):
    state, clip, _asset_id = ui_state
    dialog = ZernioDialog(state, client=FakeZernioClient())
    dialog.key_edit.setText(KEY)
    assert dialog.save_key() is True
    assert credentials.data["zernio-api-key"] == {"api_key": KEY}
    assert KEY[-4:] in dialog.key_label.text()
    assert "in-memory" in dialog.key_label.text()
    dialog.forget_key()
    assert "zernio-api-key" not in credentials.data
    close_dialog(dialog, qapp)


def test_send_uploads_and_records_a_draft(qapp, credentials, ui_state):
    state, clip, asset_id = ui_state
    client = FakeZernioClient()
    dialog = ZernioDialog(state, client=client, preset_file=str(clip), preset_asset_id=asset_id)
    dialog.refresh_accounts()
    dialog.select_all_check.setChecked(True)
    dialog.title_edit.setText("Episode 1")
    dialog.caption_edit.setPlainText("Caption")
    results: list[tuple[bool, str]] = []
    dialog.send_finished.connect(lambda ok, message: results.append((ok, message)))

    assert dialog.send() is True
    assert wait_for(qapp, lambda: bool(results)), "the worker never reported back"
    ok, message = results[0]
    assert ok is True, message
    assert "draft" in message.lower()

    row = zernio_store.recent_posts(state.conn)[0]
    assert row["status"] == "draft"
    assert row["remote_id"] == "65f1c0a9e2b5af0012ab34cd"
    assert row["media_url"] == "https://media.zernio.com/temp/clip.mp4"
    assert row["asset_id"] == asset_id
    assert row["platforms"] == '["instagram", "tiktok"]'
    assert client.posts[0]["is_draft"] is True
    assert client.posts[0]["accounts"][0].platform == "tiktok"
    assert dialog.history.rowCount() == 1
    close_dialog(dialog, qapp)


def test_schedule_mode_passes_a_timestamp(qapp, credentials, ui_state):
    state, clip, _asset_id = ui_state
    client = FakeZernioClient()
    dialog = ZernioDialog(state, client=client, preset_file=str(clip))
    dialog.refresh_accounts()
    dialog.select_all_check.setChecked(True)
    dialog.caption_edit.setPlainText("Later")
    dialog.timing_combo.setCurrentIndex(dialog.timing_combo.findData("schedule"))
    assert dialog.schedule_edit.isEnabled() is True
    future = dialog.schedule_edit.dateTime().addSecs(7200)
    dialog.schedule_edit.setDateTime(future)

    results: list[tuple[bool, str]] = []
    dialog.send_finished.connect(lambda ok, message: results.append((ok, message)))
    assert dialog.send() is True
    assert wait_for(qapp, lambda: bool(results))
    assert results[0][0] is True, results[0][1]
    assert client.posts[0]["scheduled_for"]
    row = zernio_store.recent_posts(state.conn)[0]
    assert row["status"] == "scheduled" and row["scheduled_for"]
    close_dialog(dialog, qapp)


def test_send_refuses_without_an_account_or_file(qapp, credentials, ui_state):
    state, clip, _asset_id = ui_state
    dialog = ZernioDialog(state, client=FakeZernioClient(), preset_file=str(clip))
    dialog.refresh_accounts()
    for row in range(dialog.account_table.rowCount()):
        dialog.account_table.item(row, 0).setCheckState(Qt.Unchecked)
    dialog.caption_edit.setPlainText("Caption")
    dialog.send_button.click()
    assert "account" in dialog.status_label.text().lower()
    assert zernio_store.recent_posts(state.conn) == []

    dialog.media_edit.clear()
    dialog.select_all_check.setChecked(True)
    dialog.send_button.click()
    assert "existing file" in dialog.status_label.text().lower()
    close_dialog(dialog, qapp)


def test_failure_is_recorded_and_reported(qapp, credentials, ui_state):
    state, clip, _asset_id = ui_state

    class Broken(FakeZernioClient):
        def upload_media(self, path, **_kwargs):
            raise zernio.ZernioError("Zernio refused the media upload (HTTP 500)", "transient", retryable=True)

    dialog = ZernioDialog(state, client=Broken(), preset_file=str(clip))
    dialog.refresh_accounts()
    dialog.select_all_check.setChecked(True)
    dialog.caption_edit.setPlainText("Boom")
    results: list[tuple[bool, str]] = []
    dialog.send_finished.connect(lambda ok, message: results.append((ok, message)))
    assert dialog.send() is True
    assert wait_for(qapp, lambda: bool(results))
    assert results[0][0] is False and "HTTP 500" in results[0][1]
    row = zernio_store.recent_posts(state.conn)[0]
    assert row["status"] == "failed" and "HTTP 500" in row["error"]
    close_dialog(dialog, qapp)


def test_publish_page_exposes_the_zernio_entry(qapp, credentials, ui_state, monkeypatch):
    state, clip, _asset_id = ui_state
    from videostudio.ui.publish_page import PublishPage

    provider = FakePublishProvider(state.conn)
    page = PublishPage(
        state,
        queue_factory=lambda: PublishQueue(
            state.conn,
            provider_factory=lambda conn: provider,
            options=QueueOptions(enforce_quota=False),
            sleep=lambda seconds: None,
        ),
    )
    captured: dict = {}

    class StubDialog:
        def __init__(self, state_arg, parent=None, **kwargs):
            captured.update(kwargs)
            captured["state"] = state_arg

        def exec(self):
            captured["shown"] = True

    monkeypatch.setattr("videostudio.ui.zernio_dialog.ZernioDialog", StubDialog)
    page.clip_list.setCurrentRow(0)
    page.zernio_button.click()
    assert captured.get("shown") is True
    assert captured["preset_file"].endswith(".mp4")
    assert Path(captured["preset_file"]) == clip
    page.close()
