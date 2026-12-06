"""Regression tests for "SQLite objects created in a thread...".

The original failure: Settings built a YouTubeProvider over the GUI thread's connection and ran
``provider.connect`` in a QThread, so the first write in ``store.upsert_account`` raised
``sqlite3.ProgrammingError``. These tests pin the failure mode and the fix.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from videostudio import db  # noqa: E402
from videostudio.publish import oauth, store  # noqa: E402
from videostudio.publish.types import Channel  # noqa: E402
from videostudio.ui import settings_page  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402
from videostudio.ui.workers import DatabaseTask  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def quiet_dialogs(monkeypatch):
    seen: list[tuple[str, str]] = []

    def record(kind):
        def _dialog(*args, **kwargs):
            seen.append((kind, str(args[2]) if len(args) > 2 else ""))
            return QMessageBox.Ok

        return staticmethod(_dialog)

    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, name, record(name))
    return seen


@pytest.fixture()
def state(tmp_path):
    path = tmp_path / "threading.sqlite3"
    conn = db.open_database(path)
    db.get_or_create_project(conn, "Alpha")
    st = AppState(conn=conn, db_path=path)
    yield st
    conn.close()


def pump(app, predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------------- the failure itself
def test_sharing_one_connection_across_threads_still_raises(state):
    """Documents why the fix is per-thread connections, not check_same_thread=False."""
    captured: list[BaseException] = []

    def worker() -> None:
        try:
            store.account_rows(state.conn, "youtube")
        except BaseException as exc:  # noqa: BLE001 - this is the assertion
            captured.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(5)
    assert captured, "a shared sqlite3 connection must not be silently usable from another thread"
    assert isinstance(captured[0], sqlite3.ProgrammingError)
    assert "same thread" in str(captured[0])


def test_database_task_opens_its_own_connection(qapp, state):
    threads: list[int] = []

    def action(conn):
        threads.append(threading.get_ident())
        store.upsert_account(conn, "youtube", "UC_worker", title="Worker", token_key="youtube:UC_worker")
        return store.account_rows(conn, "youtube")

    task = DatabaseTask(state.db_path, action)
    results: list[object] = []
    task.succeeded.connect(results.append)
    task.start()
    assert task.wait(10_000), "worker did not finish"
    assert pump(qapp, lambda: bool(results)), "the success signal never arrived"

    assert threads and threads[0] != threading.get_ident()
    reader = db.open_database(state.db_path)
    assert [row["channel_id"] for row in store.account_rows(reader, "youtube")] == ["UC_worker"]
    reader.close()


def test_database_task_reports_errors_without_crashing(qapp, state):
    def action(_conn):
        raise RuntimeError("boom")

    task = DatabaseTask(state.db_path, action)
    failures: list[tuple[str, str]] = []
    task.failed.connect(lambda message, kind: failures.append((message, kind)))
    task.start()
    assert task.wait(10_000)
    assert pump(qapp, lambda: bool(failures)), "the failure signal never arrived"
    assert failures[0][0] == "RuntimeError: boom" and failures[0][1] == "permanent"


# ---------------------------------------------------------------------- settings page
class FakeProvider:
    """Stands in for YouTubeProvider; writes to whatever connection it was given."""

    instances: list["FakeProvider"] = []
    thread_ids: list[int] = []

    def __init__(self, conn):
        self.conn = conn
        FakeProvider.instances.append(self)

    def connect(self, client_path, *, open_browser=None, cancel=None):
        FakeProvider.thread_ids.append(threading.get_ident())
        if cancel is not None and cancel():
            raise oauth.OAuthError("Authorization canceled.", "canceled")
        store.upsert_account(
            self.conn,
            "youtube",
            "UC_threadsafe",
            title="Threadsafe Studio",
            token_key="youtube:UC_threadsafe",
            status="connected",
        )
        return Channel(channel_id="UC_threadsafe", title="Threadsafe Studio", handle="@threadsafe")


@pytest.fixture()
def settings(state, monkeypatch, tmp_path):
    FakeProvider.instances = []
    FakeProvider.thread_ids = []
    monkeypatch.setattr(settings_page.youtube, "YouTubeProvider", FakeProvider)
    client = tmp_path / "client.json"
    client.write_text('{"installed": {"client_id": "x", "client_secret": "y"}}', encoding="utf-8")
    page = settings_page.SettingsPage(state)
    page.client_path.setText(str(client))
    yield page
    page._task = None
    page.close()
    page.deleteLater()


def test_connect_runs_off_the_gui_thread_and_persists(qapp, settings, state):
    assert settings._task is None
    settings.connect_youtube()
    assert settings._task is not None, "connecting must be asynchronous"
    assert pump(qapp, lambda: settings._task is None), "the connect task never finished"

    assert FakeProvider.thread_ids and FakeProvider.thread_ids[0] != threading.get_ident()
    assert FakeProvider.instances[0].conn is not state.conn, "the worker must not reuse the GUI connection"
    assert settings.channel_list.count() == 1
    assert "Threadsafe Studio" in settings.channel_list.item(0).text()
    assert "Threadsafe Studio" in settings.account_status.text(), "the connected channel must stay visible"
    # The worker's connection is closed; the GUI connection still sees the new row.
    assert [row["channel_id"] for row in store.account_rows(state.conn, "youtube")] == ["UC_threadsafe"]


def test_cancel_stops_a_pending_authorization(qapp, settings):
    class SlowProvider(FakeProvider):
        def connect(self, client_path, *, open_browser=None, cancel=None):
            FakeProvider.thread_ids.append(threading.get_ident())
            for _ in range(400):
                if cancel is not None and cancel():
                    raise oauth.OAuthError("Authorization canceled.", "canceled")
                time.sleep(0.01)
            raise AssertionError("cancel was never observed")

    settings_page.youtube.YouTubeProvider = SlowProvider
    settings.connect_youtube()
    assert settings.cancel_button.isVisible() is True or settings.cancel_button.isVisibleTo(settings)
    settings.cancel_connection()
    assert pump(qapp, lambda: settings._task is None, timeout=8)
    assert "Failed" in settings.account_status.text()
    assert "cancel" in settings.account_status.text().lower()
    assert settings.channel_list.count() == 0


def test_account_buttons_are_disabled_while_working(qapp, settings):
    class BlockingProvider(FakeProvider):
        def connect(self, client_path, *, open_browser=None, cancel=None):
            while cancel is not None and not cancel():
                time.sleep(0.01)
            raise oauth.OAuthError("Authorization canceled.", "canceled")

    settings_page.youtube.YouTubeProvider = BlockingProvider
    settings.connect_youtube()
    assert settings.connect_button.isEnabled() is False
    assert settings.test_button.isEnabled() is False
    assert settings.cancel_button.isVisibleTo(settings) is True
    settings.cancel_connection()
    assert pump(qapp, lambda: settings._task is None, timeout=8)
    assert settings.connect_button.isEnabled() is True


# ---------------------------------------------------------------------- oauth cancellation
def test_loopback_wait_can_be_canceled_without_waiting_for_the_timeout():
    receiver = oauth.LoopbackReceiver()
    started = time.time()
    try:
        with pytest.raises(oauth.OAuthError) as caught:
            receiver.wait(timeout=30, cancel=lambda: True)
    finally:
        receiver.close()
    assert caught.value.kind == "canceled"
    assert time.time() - started < 2.0
