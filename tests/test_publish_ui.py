"""Publishing UI tests, driven through the real widgets with the offscreen Qt platform."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from videostudio import db, importer, library  # noqa: E402
from videostudio.publish import store  # noqa: E402
from videostudio.publish.queue import PublishQueue, QueueOptions  # noqa: E402
from videostudio.publish.types import UploadMetadata  # noqa: E402
from videostudio.ui.state import AppState  # noqa: E402

from fake_publish import FakePublishProvider  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch):
    """Modal message boxes would block an offscreen test run forever; record them instead."""
    seen: list[str] = []

    def record(kind):
        def _dialog(*args, **kwargs):
            seen.append(f"{kind}: {args[2] if len(args) > 2 else ''}")
            return QMessageBox.Yes if kind == "question" else QMessageBox.Ok

        return staticmethod(_dialog)

    for name in ("warning", "critical", "information", "question"):
        monkeypatch.setattr(QMessageBox, name, record(name))
    return seen


@pytest.fixture()
def publish_state(qapp, tmp_path, synthetic_batch, monkeypatch):
    monkeypatch.setenv("VIDEO_STUDIO_CONFIG_DIR", str(tmp_path / "config"))
    conn = db.open_database(tmp_path / "publish-ui.sqlite3")
    project = db.get_or_create_project(conn, "Alpha")
    root = db.add_root(conn, project["id"], synthetic_batch["root"])
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root["id"])
    state = AppState(conn=conn, db_path=tmp_path / "publish-ui.sqlite3")
    state.set_project(project["id"])
    for row in library.query(conn, library.AssetFilter(project_id=project["id"], limit=None)):
        library.update_asset(conn, row["id"], review_status="approved", title=f"Clip {row['filename'][:18]}")
    yield state
    conn.close()


def pump(app, seconds: float = 0.2) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


def make_page(state, provider=None):
    from videostudio.ui.publish_page import PublishPage

    provider = provider or FakePublishProvider(state.conn)
    page = PublishPage(
        state,
        queue_factory=lambda: PublishQueue(
            state.conn,
            provider_factory=lambda conn: provider,
            options=QueueOptions(enforce_quota=False),
            sleep=lambda seconds: None,
        ),
    )
    return page, provider


def approve_account(state, *, assign: bool = True):
    """Connect a channel and, by default, assign it to the project under test.

    Connecting and assigning are separate steps by design: a channel connected for one
    project stays invisible to every other project until it is explicitly assigned.
    """
    account = store.upsert_account(
        state.conn,
        "youtube",
        "UC_test_channel",
        title="BodySignal Studio",
        token_key="youtube:UC_test_channel",
    )
    if assign:
        db.assign_account(state.conn, state.project_id, "youtube", str(account["id"]))
    return account


# ---------------------------------------------------------------------- publish page
def test_publish_page_lists_approved_clips_and_defaults_to_private(qapp, publish_state):
    page, _provider = make_page(publish_state)
    assert page.clip_list.count() >= 4
    assert page.visibility_combo.currentData() == "private"
    page.select_all()
    assert len(page.selected_asset_ids()) == page.clip_list.count()
    # The exact file that will be uploaded is shown together with the destination.
    assert ".mp4" in page.target_label.text()
    assert "PRIVATE" in page.target_label.text().upper()
    page.close()


def test_prefill_prefers_platform_text_then_public_title(qapp, publish_state):
    page, _provider = make_page(publish_state)
    row = page._clip_cache[next(iter(page._clip_cache))]
    asset_id = str(row["id"])
    library.update_asset(
        publish_state.conn,
        asset_id,
        title="internal label",
        public_title="Viewer-facing title",
        caption="A caption used for the platforms.",
    )
    page.reload()
    target = next(
        position
        for position in range(page.clip_list.count())
        if page.clip_list.item(position).data(Qt.UserRole) == asset_id
    )
    page.clip_list.setCurrentRow(target)
    pump(qapp)
    page._fill_form_from_clip()
    assert page.title_edit.text() == "Viewer-facing title"
    assert page.desc_edit.toPlainText() == "A caption used for the platforms."

    library.set_platform_text(
        publish_state.conn, asset_id, "youtube", title="YouTube override", description="YouTube description"
    )
    page._fill_form_from_clip()
    assert page.title_edit.text() == "YouTube override"
    assert page.desc_edit.toPlainText() == "YouTube description"


def test_upload_preview_shows_the_exact_payload(qapp, publish_state):
    from videostudio.ui.publish_page import UploadPreviewDialog

    page, _provider = make_page(publish_state)
    approve_account(publish_state)
    page.reload()
    page.clip_list.setCurrentRow(0)
    pump(qapp)
    page.title_edit.setText("A title for the preview")
    page.desc_edit.setPlainText("Description body")
    page.tags_edit.setText("shorts, knight")
    page.visibility_combo.setCurrentIndex(page.visibility_combo.findData("unlisted"))

    dialog = UploadPreviewDialog(
        files=page._target_files(),
        channel=page.channel_combo.currentText(),
        metadata=page.build_metadata(),
    )
    assert dialog.title_view.text() == "A title for the preview"
    assert dialog.description_view.toPlainText() == "Description body"
    assert dialog.files_list.count() == 1
    expected = page._target_files()[0]
    assert str(expected) in dialog.files_list.item(0).text()
    assert "knight" in dialog.tags_label.text()
    assert "nothing is sent" in dialog.windowTitle().lower()
    assert dialog.title_counter.text() == f"{len(dialog.title_view.text())} / 100"
    dialog.close()


def test_upload_preview_needs_a_clip(qapp, publish_state):
    page, _provider = make_page(publish_state)
    approve_account(publish_state)
    page.reload()
    page.clear_selection()
    page.clip_list.setCurrentRow(-1)
    page.clip_list.clearSelection()
    pump(qapp)
    assert page._target_files() == []
    assert page.preview_upload() is None
    assert "preview" in page.status_label.text().lower()


def test_publish_requires_a_connected_account(qapp, publish_state):
    page, _provider = make_page(publish_state)
    assert page.queue_button.isEnabled() is False
    # A connected channel that this project has not been assigned is still refused, and the
    # badge says which step is missing.
    connected = approve_account(publish_state, assign=False)
    page.reload()
    assert connected["id"]
    assert page.queue_button.isEnabled() is False
    assert page.channel_combo.count() == 0
    assert "assigned" in page.channel_badge.text().lower()
    page.select_all()
    assert page.submit() == []
    assert store.jobs(publish_state.conn) == []
    page.close()


def test_add_to_queue_creates_pending_jobs(qapp, publish_state):
    account = approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.reload()
    assert page.channel_combo.currentData() == account["id"]
    first = page.clip_list.item(0).data(Qt.UserRole)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("Boundary Less One — Chapter 1")
    page.desc_edit.setPlainText("BodySignal short")
    page.tags_edit.setText("shorts, bodysignal")
    page.visibility_combo.setCurrentIndex(page.visibility_combo.findData("unlisted"))
    jobs = page.submit()
    assert len(jobs) == 1
    row = store.job(publish_state.conn, jobs[0])
    assert row["status"] == "pending"
    assert row["title"] == "Boundary Less One — Chapter 1"
    assert row["visibility"] == "unlisted"
    assert row["channel_id"] == "UC_test_channel"
    assert row["asset_id"] == first
    assert Path(row["source_path"]).is_file()
    assert row["synthetic_disclosure"] == 1
    assert page.queue_table.rowCount() == 1
    page.close()


def test_public_upload_needs_explicit_confirmation(qapp, publish_state, monkeypatch):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("Public attempt")
    page.visibility_combo.setCurrentIndex(page.visibility_combo.findData("public"))

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.No))
    assert page.submit() == []
    assert store.jobs(publish_state.conn) == []
    assert "canceled" in page.status_label.text().lower()

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    jobs = page.submit()
    assert len(jobs) == 1
    assert store.job(publish_state.conn, jobs[0])["visibility"] == "public"
    page.close()


def test_invalid_metadata_is_refused_before_a_job_exists(qapp, publish_state):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("")
    assert page.submit() == []
    assert store.jobs(publish_state.conn) == []
    assert "Title is required" in page.status_label.text()
    page.close()


def test_custom_thumbnail_is_validated_and_queued(qapp, publish_state, tmp_path, monkeypatch):
    account = approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("With a cover")

    # A JPEG that would be rejected is refused before any job exists.
    bad = tmp_path / "cover.gif"
    bad.write_bytes(b"GIF89a")
    page.thumbnail_edit.setText(str(bad))
    assert page.submit() == []
    assert "JPEG or PNG" in page.status_label.text()

    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff" + b"0" * 256)
    monkeypatch.setattr(
        "videostudio.ui.publish_page.QFileDialog.getOpenFileName",
        staticmethod(lambda *args, **kwargs: (str(cover), "Images")),
    )
    page._choose_thumbnail()
    assert page.thumbnail_edit.text() == str(cover)

    jobs = page.submit()
    assert len(jobs) == 1
    row = store.job(publish_state.conn, jobs[0])
    assert row["thumbnail_path"] == str(cover)
    assert row["channel_id"] == account["channel_id"]
    assert "cover.jpg" in page.queue_table.item(0, 0).toolTip()
    page.close()


def test_from_clip_extracts_a_real_cover(qapp, publish_state):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.setCurrentRow(0)
    page._thumbnail_from_clip()
    cover = Path(page.thumbnail_edit.text())
    assert cover.is_file()
    assert cover.suffix == ".jpg"
    assert cover.stat().st_size > 0
    from videostudio import media

    info = media.probe(cover)
    assert info.vcodec == "mjpeg" or info.vcodec == "jpeg"
    page.close()


def test_switching_clips_does_not_carry_a_thumbnail_over(qapp, publish_state, tmp_path):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
    page.thumbnail_edit.setText(str(cover))
    page.clip_list.setCurrentRow(1)
    assert page.thumbnail_edit.text() == ""
    page.close()


def test_per_video_editor_keeps_its_own_thumbnail(qapp, publish_state, tmp_path):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("Batch")
    jobs = page.submit()
    cover = tmp_path / "only-this.jpg"
    cover.write_bytes(b"\xff\xd8\xff" + b"0" * 64)

    from videostudio.publish import store as store_module
    from videostudio.ui.publish_page import JobEditDialog

    dialog = JobEditDialog(store_module.job(publish_state.conn, jobs[0]), page)
    dialog.thumbnail_edit.setText(str(cover))
    dialog.title_edit.setText("Edited with cover")
    metadata = dialog.metadata()
    dialog.close()
    assert page.apply_job_edits(jobs[0], metadata) is True
    assert store.job(publish_state.conn, jobs[0])["thumbnail_path"] == str(cover)
    page.close()


def test_duplicate_upload_warns_before_queuing(qapp, publish_state, monkeypatch):
    approve_account(publish_state)
    page, provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("First upload")
    jobs = page.submit()
    page.queue.run_once()
    assert store.job(publish_state.conn, jobs[0])["status"] == "published"

    asked: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: asked.append(f"{args[1]} | {args[2]}") or QMessageBox.No),
    )
    page.title_edit.setText("Second upload")
    assert page.submit() == []
    assert asked and "Already uploaded" in asked[0]
    assert "VID001" in asked[0]
    assert len(store.jobs(publish_state.conn)) == 1
    page.close()


def test_form_is_populated_from_clip_metadata(qapp, publish_state):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.setCurrentRow(1)
    assert page.title_edit.text()
    assert page.desc_edit.toPlainText()
    assert "shorts" in page.tags_edit.text()
    page.close()


def test_render_can_be_selected_as_the_upload_source(qapp, publish_state, clip_factory):
    approve_account(publish_state)
    conn = publish_state.conn
    project_id = publish_state.project_id
    render_path = Path(publish_state.db_path).parent / "render.mp4"
    render_path.write_bytes(clip_factory("ui_render_source", 1.0).read_bytes())
    from videostudio import db as db_module

    render_id = db_module.new_id()
    with db_module.transaction(conn):
        conn.execute(
            "INSERT INTO render (id, project_id, preset, path, status, started_at) VALUES (?, ?, ?, ?, 'ok', ?)",
            (render_id, project_id, "vertical_720", str(render_path), db_module.utc_now()),
        )
    page, _provider = make_page(publish_state)
    page.reload()
    index = page.source_combo.findData(render_id)
    assert index > 0
    page.source_combo.setCurrentIndex(index)
    assert "render.mp4" in page.target_label.text()
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("From render")
    jobs = page.submit()
    assert len(jobs) == 1
    row = store.job(conn, jobs[0])
    assert row["render_id"] == render_id
    assert row["source_kind"] == "render"
    assert Path(row["source_path"]).name == "render.mp4"
    page.close()


def test_queue_callbacks_update_progress_and_status(qapp, publish_state):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    updates: list[float] = []
    page.bridge.progress.connect(lambda _job_id, update: updates.append(update.fraction))
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("Progress run")
    page.submit()
    page.queue.run_once()
    pump(qapp)
    assert page.queue_table.rowCount() == 1
    assert "published" in page.queue_table.item(0, 4).text()
    assert updates and updates[-1] == 1.0
    assert any(0 < value < 1 for value in updates)
    page.close()


def test_bulk_queue_asks_for_confirmation_first(qapp, publish_state, no_modal_dialogs, monkeypatch):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    for index in range(2):
        page.clip_list.item(index).setCheckState(Qt.Checked)
    page.title_edit.setText("Bulk title")
    page.submit()
    assert any("2 clips" in entry for entry in no_modal_dialogs), no_modal_dialogs
    assert len(store.jobs(publish_state.conn)) == 2

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.No))
    page.clear_selection()
    for index in range(2):
        page.clip_list.item(index).setCheckState(Qt.Checked)
    assert page.submit() == []
    assert len(store.jobs(publish_state.conn)) == 2, "a canceled bulk upload must not queue anything"
    assert "canceled" in page.status_label.text().lower()


def test_bulk_queue_keeps_individual_metadata(qapp, publish_state, monkeypatch):
    """A batch shares defaults, but each queued video can be edited on its own."""
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    for index in range(2):
        page.clip_list.item(index).setCheckState(Qt.Checked)
    page.title_edit.setText("Shared title")
    jobs = page.submit()
    assert len(jobs) == 2
    first, second = sorted(jobs)

    edited = UploadMetadata(title="Only the first", description="different", tags=["one"], visibility="unlisted")
    assert page.apply_job_edits(first, edited) is True
    row = store.job(publish_state.conn, first)
    assert row["title"] == "Only the first"
    assert row["visibility"] == "unlisted"
    assert store.job(publish_state.conn, second)["title"] == "Shared title"

    # Going public through the editor still asks for confirmation.
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.No))
    public = UploadMetadata(title="Public later", visibility="public")
    assert page.apply_job_edits(second, public) is False
    assert store.job(publish_state.conn, second)["visibility"] == "private"
    page.close()


def test_job_edit_dialog_prefills_and_validates(qapp, publish_state):
    from videostudio.ui.publish_page import JobEditDialog

    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("Dialog title")
    page.tags_edit.setText("shorts, bodysignal")
    job_id = page.submit()[0]
    row = store.job(publish_state.conn, job_id)

    dialog = JobEditDialog(row)
    assert dialog.title_edit.text() == "Dialog title"
    assert "shorts" in dialog.tags_edit.text()
    assert dialog.visibility_combo.currentData() == "private"
    assert dialog.metadata().title == "Dialog title"
    dialog.title_edit.setText("")
    dialog._accept()
    assert "Title is required" in dialog.problem.text()
    assert dialog.result() != QDialog.Accepted
    dialog.close()
    page.close()


def test_published_jobs_cannot_be_edited(qapp, publish_state):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("Done already")
    job_id = page.submit()[0]
    page.queue.run_once()
    assert store.job(publish_state.conn, job_id)["status"] == "published"
    assert page.apply_job_edits(job_id, UploadMetadata(title="Too late")) is False
    assert store.job(publish_state.conn, job_id)["title"] == "Done already"
    page.close()


def test_cancel_and_retry_buttons_act_on_the_selected_row(qapp, publish_state):
    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("Cancel me")
    jobs = page.submit()
    page.queue_table.selectRow(0)
    page.cancel_selected()
    assert store.job(publish_state.conn, jobs[0])["status"] == "canceled"
    page.queue_table.selectRow(0)
    page.retry_selected()
    assert store.job(publish_state.conn, jobs[0])["status"] == "pending"
    page.close()


# ---------------------------------------------------------------------- library history
def test_library_details_show_publication_history(qapp, publish_state):
    from videostudio.ui.main_window import MainWindow

    approve_account(publish_state)
    page, _provider = make_page(publish_state)
    page.clip_list.item(0).setCheckState(Qt.Checked)
    page.title_edit.setText("History clip")
    jobs = page.submit()
    page.queue.run_once()
    asset_id = store.job(publish_state.conn, jobs[0])["asset_id"]
    page.close()

    window = MainWindow(publish_state)
    library_page = window.library_page
    library_page.reload()
    position = library_page.model.index_of(asset_id)
    assert position >= 0
    library_page.view.setCurrentIndex(library_page.model.index(position, 0))
    pump(qapp)
    assert library_page.publish_list.count() == 1
    assert "published" in library_page.publish_list.item(0).text()
    assert library_page.open_youtube_button.isEnabled()
    assert library_page.copy_url_button.isEnabled()
    assert "already on YouTube" in library_page.publish_hint.text()

    library_page.copy_youtube_url()
    clipboard = QApplication.clipboard().text()
    assert clipboard.startswith("https://youtu.be/")

    # The Publish button routes to the publish page with the clip preselected.
    library_page._request_publish()
    pump(qapp)
    assert window.pages.currentIndex() == 4
    window.close()


# ---------------------------------------------------------------------- settings
def test_settings_connected_accounts_and_diagnostics(qapp, publish_state):
    from videostudio.ui.main_window import MainWindow

    account = approve_account(publish_state)
    window = MainWindow(publish_state)
    window.select_page(7)
    pump(qapp)
    settings = window.settings_page
    assert settings.channel_list.count() == 1
    assert "UC_test_channel" in settings.channel_list.item(0).text()
    assert settings.selected_account_id() == account["id"]
    diagnostics = settings.diagnostics_text()
    assert "youtube.upload" in diagnostics
    assert "credential store" in diagnostics
    assert "chunk size" in diagnostics

    settings.chunk_combo.setCurrentIndex(settings.chunk_combo.findData(16 * 1024 * 1024))
    settings.quota_spin.setValue(16000)
    settings.publish_settings.client_config_path = str(publish_state.db_path)
    settings.save_publishing()
    from videostudio.publish import settings as publish_settings

    saved = publish_settings.load()
    assert saved.chunk_size == 16 * 1024 * 1024
    assert saved.daily_quota_units == 16000
    window.close()


def test_disconnect_removes_the_account(qapp, publish_state, monkeypatch):
    from videostudio.ui.settings_page import SettingsPage

    approve_account(publish_state)
    page = SettingsPage(publish_state)
    page.refresh_accounts()
    assert page.channel_list.count() == 1
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    page.disconnect_youtube()
    # Disconnecting revokes the token over the network, so it runs on a worker thread.
    deadline = time.time() + 10
    while page._task is not None and time.time() < deadline:
        pump(qapp, 0.05)
    assert page.channel_list.count() == 0
    assert store.account_rows(publish_state.conn) == []
    page.close()
