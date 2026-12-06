from __future__ import annotations

import time
from pathlib import Path

import pytest

from videostudio import db, library
from videostudio.publish import store
from videostudio.publish.queue import PublishQueue, QueueOptions, queue_summary
from videostudio.publish.types import (
    AUTH_EXPIRED,
    PERMANENT,
    QUOTA,
    UNCERTAIN,
    VALIDATION,
    PublishError,
    UploadMetadata,
)
from videostudio.publish.uploader import GoogleUploadSession

from fake_publish import FakePublishProvider, make_account, make_asset


@pytest.fixture()
def world(tmp_path, conn):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\0" * 4096)
    project = db.get_or_create_project(conn, "Publish Tests")
    asset_id = make_asset(conn, clip, project_id=project["id"])
    account = make_account(conn)
    return {"clip": clip, "asset_id": asset_id, "account": account, "project": project, "conn": conn}


def make_job(world, *, title: str = "Boundary Less One — Chapter 1", visibility: str = "private"):
    from videostudio.publish.store import TargetFile

    target = TargetFile(
        path=world["clip"],
        kind="original",
        asset_id=world["asset_id"],
        size_bytes=world["clip"].stat().st_size,
    )
    metadata = UploadMetadata(
        title=title,
        description="BodySignal short",
        tags=["shorts"],
        visibility=visibility,
        synthetic_disclosure=True,
    )
    return store.create_job(
        world["conn"],
        provider="youtube",
        account=world["account"],
        target=target,
        metadata=metadata,
        asset_id=world["asset_id"],
    )


def build_queue(world, provider, **options):
    return PublishQueue(
        world["conn"],
        provider_factory=lambda conn: provider,
        options=QueueOptions(enforce_quota=options.pop("enforce_quota", False), **options),
        sleep=lambda seconds: None,
    )


# ---------------------------------------------------------------------- happy path
def test_queue_publishes_and_records_history(world):
    job = make_job(world)
    provider = FakePublishProvider(world["conn"])
    seen: list[str] = []
    updates: list[tuple[str, float]] = []
    queue = PublishQueue(
        world["conn"],
        provider_factory=lambda conn: provider,
        options=QueueOptions(enforce_quota=False),
        sleep=lambda seconds: None,
        on_job=seen.append,
        on_progress=lambda job_id, update: updates.append((job_id, update.fraction)),
    )
    assert queue.run_once() == [job["id"]]

    row = store.job(world["conn"], job["id"])
    assert row["status"] == "published"
    assert row["remote_video_id"] == "VID001"
    assert row["remote_url"] == "https://youtu.be/VID001"
    assert row["processing_status"] == "processing"
    assert row["progress"] == 1.0
    assert row["finished_at"]
    assert updates and updates[-1][1] == 1.0
    # on_job fires when the upload starts and again when it settles.
    assert seen == [job["id"], job["id"]]
    assert provider.status_checks == ["VID001"]
    # The clip is marked published once YouTube has it.
    assert library.get_asset(world["conn"], world["asset_id"])["review_status"] == "published"
    kinds = [event["kind"] for event in store.events(world["conn"], job["id"])]
    assert "upload.started" in kinds and "status.published" in kinds


def test_thumbnail_outcome_is_recorded_and_a_rejection_is_only_a_warning(world):
    job = make_job(world)
    provider = FakePublishProvider(world["conn"])
    provider.thumbnail_status = "failed"
    provider.thumbnail_error = "The user is not allowed to upload custom thumbnails for this channel."
    logs: list[str] = []
    queue = PublishQueue(
        world["conn"],
        provider_factory=lambda conn: provider,
        options=QueueOptions(enforce_quota=False),
        sleep=lambda seconds: None,
        on_log=logs.append,
    )
    queue.run_once()

    row = store.job(world["conn"], job["id"])
    assert row["status"] == "published"
    assert row["thumbnail_status"] == "failed"
    assert any("thumbnail" in message for message in logs)


def test_jobs_run_sequentially_in_creation_order(world):
    first = make_job(world, title="First")
    second = make_job(world, title="Second")
    provider = FakePublishProvider(world["conn"])
    build_queue(world, provider).run_once()
    assert [entry["job_id"] for entry in provider.uploads] == [first["id"], second["id"]]


# ---------------------------------------------------------------------- failure taxonomy
@pytest.mark.parametrize(
    "kind,expected_status",
    [
        (AUTH_EXPIRED, "needs_auth"),
        (QUOTA, "blocked_quota"),
        (UNCERTAIN, "unverified"),
        (VALIDATION, "failed"),
        (PERMANENT, "failed"),
    ],
)
def test_failures_map_to_the_right_status(world, kind, expected_status):
    job = make_job(world)
    provider = FakePublishProvider(world["conn"], fail_with=PublishError("boom", kind))
    build_queue(world, provider).run_once()
    row = store.job(world["conn"], job["id"])
    assert row["status"] == expected_status
    assert row["error_kind"] == kind
    assert "boom" in row["error_message"]
    assert store.error_history(world["conn"], job["id"])[0]["kind"] == kind


def test_auth_failure_marks_the_account_revoked(world):
    job = make_job(world)
    provider = FakePublishProvider(world["conn"], fail_with=PublishError("expired", AUTH_EXPIRED))
    build_queue(world, provider).run_once()
    assert store.account(world["conn"], world["account"]["id"])["status"] == "revoked"
    assert store.job(world["conn"], job["id"])["status"] == "needs_auth"


def test_permanent_failures_are_not_retried_automatically(world):
    job = make_job(world)
    provider = FakePublishProvider(world["conn"], fail_with=PublishError("bad", VALIDATION))
    queue = build_queue(world, provider)
    queue.run_once()
    assert store.job(world["conn"], job["id"])["status"] == "failed"
    # A second drain does nothing: the job is not pending any more.
    assert queue.run_once() == []
    assert len(provider.uploads) == 1


# ---------------------------------------------------------------------- quota guard
# Current YouTube model: videos.insert is 1 unit in its own bucket with 100 calls/day by default,
# thumbnails.set costs 50 units from the shared 10,000 unit/day project quota.
def test_upload_limit_blocks_the_second_upload(world):
    make_job(world, title="One")
    second = make_job(world, title="Two")
    provider = FakePublishProvider(world["conn"])
    queue = build_queue(
        world,
        provider,
        enforce_quota=True,
        daily_upload_limit=1,
        daily_quota_units=10_000,
        poll_processing=False,
    )
    queue.run_once()
    assert len(provider.uploads) == 1
    row = store.job(world["conn"], second["id"])
    assert row["status"] == "blocked_quota"
    assert "upload limit" in row["error_message"].lower()


def test_shared_quota_guard_blocks_when_units_run_out(world):
    make_job(world, title="One")
    second = make_job(world, title="Two")
    provider = FakePublishProvider(world["conn"])
    queue = build_queue(world, provider, enforce_quota=True, daily_quota_units=1, poll_processing=False)
    queue.run_once()
    assert len(provider.uploads) == 1
    row = store.job(world["conn"], second["id"])
    assert row["status"] == "blocked_quota"
    assert "quota" in row["error_message"].lower()


def test_quota_usage_counts_uploads_and_thumbnails(world):
    make_job(world)
    build_queue(world, FakePublishProvider(world["conn"]), enforce_quota=False).run_once()
    assert store.uploads_started(world["conn"]) == 1
    assert store.quota_units_used(world["conn"]) == 1, "an upload alone is one unit"
    allowed, reason = store.can_upload_now(world["conn"], 1)
    assert allowed is False and "quota" in reason.lower()
    assert store.can_upload_now(world["conn"], 10_000)[0] is True
    # A thumbnail is only charged when the job actually has one.
    assert store.can_upload_now(world["conn"], 1, thumbnail=True)[0] is False

    # A custom thumbnail adds 50 units to the shared bucket.
    row = store.jobs(world["conn"], limit=1)[0]
    store.update_job(world["conn"], row["id"], thumbnail_path="/tmp/cover.jpg")
    assert store.quota_units_used(world["conn"]) == 51
    assert store.can_upload_now(world["conn"], 50)[0] is False
    assert store.can_upload_now(world["conn"], 10_000)[0] is True


def test_upload_limit_defaults_match_the_documented_bucket(world):
    from videostudio.publish import types

    assert types.UPLOAD_QUOTA_COST == 1
    assert types.THUMBNAIL_QUOTA_COST == 50
    assert types.DEFAULT_DAILY_UPLOAD_LIMIT == 100
    assert store.can_upload_now(world["conn"], types.DEFAULT_DAILY_QUOTA) == (True, "")


# ---------------------------------------------------------------------- cancel / retry
def test_pending_jobs_can_be_canceled(world):
    job = make_job(world)
    provider = FakePublishProvider(world["conn"])
    queue = build_queue(world, provider)
    assert queue.cancel(job["id"]) == "canceled"
    assert store.job(world["conn"], job["id"])["status"] == "canceled"
    assert queue.run_once() == []
    assert provider.uploads == []


def test_canceled_job_can_be_requeued(world):
    job = make_job(world)
    provider = FakePublishProvider(world["conn"])
    queue = build_queue(world, provider)
    queue.cancel(job["id"])
    assert queue.retry(job["id"]) == "pending"
    queue.run_once()
    assert store.job(world["conn"], job["id"])["status"] == "published"


def test_retry_refuses_permanent_failures_until_forced(world):
    job = make_job(world)
    store.set_status(world["conn"], job["id"], "failed", error_kind=VALIDATION, error_message="bad title")
    queue = build_queue(world, FakePublishProvider(world["conn"]))
    with pytest.raises(PublishError) as caught:
        queue.retry(job["id"])
    assert "will not fix itself" in str(caught.value)
    assert queue.retry(job["id"], force=True) == "pending"


def test_retry_after_transient_failure_keeps_resume_point(world):
    job = make_job(world)
    store.update_job(
        world["conn"], job["id"], status="failed", error_kind="transient",
        error_message="network", session_uri="https://upload.example/s", bytes_sent=2048, progress=0.5,
    )
    queue = build_queue(world, FakePublishProvider(world["conn"]))
    queue.retry(job["id"])
    row = store.job(world["conn"], job["id"])
    assert row["status"] == "pending"
    assert row["session_uri"] == "https://upload.example/s"
    assert row["bytes_sent"] == 2048


def test_retry_after_metadata_failure_starts_clean(world):
    job = make_job(world)
    store.update_job(
        world["conn"], job["id"], status="failed", error_kind=VALIDATION,
        error_message="bad", session_uri="https://upload.example/s", bytes_sent=99,
    )
    queue = build_queue(world, FakePublishProvider(world["conn"]))
    queue.retry(job["id"], force=True)
    row = store.job(world["conn"], job["id"])
    assert row["session_uri"] == "" and row["bytes_sent"] == 0


def test_retrying_a_published_job_is_refused(world):
    job = make_job(world)
    store.set_status(world["conn"], job["id"], "uploading")
    store.update_job(world["conn"], job["id"], status="processing")
    store.set_status(world["conn"], job["id"], "published", remote_video_id="VID1")
    queue = build_queue(world, FakePublishProvider(world["conn"]))
    with pytest.raises(PublishError):
        queue.retry(job["id"])


def test_illegal_transitions_are_rejected(world):
    job = make_job(world)
    with pytest.raises(ValueError):
        store.update_job(world["conn"], job["id"], status="published")


# ---------------------------------------------------------------------- history helpers
def test_history_and_duplicate_warning(world):
    job = make_job(world)
    build_queue(world, FakePublishProvider(world["conn"]), enforce_quota=False).run_once()
    history = store.history_for_asset(world["conn"], world["asset_id"])
    assert history and history[0]["id"] == job["id"]
    assert history[0]["remote_url"].startswith("https://youtu.be/")
    warning = store.duplicate_warning(world["conn"], world["asset_id"])
    assert "already on YouTube" in warning and "VID001" in warning
    assert store.duplicate_warning(world["conn"], world["asset_id"], "UC_other") == ""
    assert store.published_for_asset(world["conn"], world["asset_id"])[0]["remote_video_id"] == "VID001"


def test_queue_summary_counts_statuses(world):
    make_job(world, title="a")
    make_job(world, title="b")
    build_queue(world, FakePublishProvider(world["conn"]), enforce_quota=False).run_once(limit=1)
    summary = queue_summary(world["conn"])
    assert summary.published == 1
    assert summary.pending == 1
    assert "1 published" in summary.describe()
    statuses = sorted(row["status"] for row in store.jobs(world["conn"]))
    assert statuses == ["pending", "published"]


def test_background_queue_requires_its_own_connection(world):
    queue = build_queue(world, FakePublishProvider(world["conn"]))
    with pytest.raises(RuntimeError):
        queue.start()


def test_background_thread_drains_the_queue(world):
    """The real runtime path: a worker thread with its own SQLite connection."""
    database = world["conn"].execute("PRAGMA database_list").fetchone()["file"]
    job = make_job(world)
    queue = PublishQueue(
        world["conn"],
        db_path=database,
        provider_factory=lambda conn: FakePublishProvider(conn),
        options=QueueOptions(enforce_quota=False),
        sleep=lambda seconds: None,
    )
    queue.start()
    deadline = time.time() + 20
    try:
        while time.time() < deadline:
            if store.job(world["conn"], job["id"])["status"] == "published":
                break
            time.sleep(0.05)
    finally:
        queue.stop()
    assert store.job(world["conn"], job["id"])["status"] == "published"


def test_pause_flag_is_reported(world):
    queue = build_queue(world, FakePublishProvider(world["conn"]))
    queue.pause()
    assert queue.paused is True
    assert queue.snapshot().paused is True
    queue.resume()
    assert queue.paused is False


# ---------------------------------------------------------------------- official client adapter
class _FakeProgress:
    def __init__(self, resumable_progress: int, total_size: int) -> None:
        self.resumable_progress = resumable_progress
        self.total_size = total_size

    def progress(self) -> float:
        return self.resumable_progress / self.total_size


class _FakeRequest:
    def __init__(self, script) -> None:
        self.script = list(script)
        self.resumable = type("R", (), {"_resumable_uri": "https://upload.example/session", "size": lambda self: 100})()

    def next_chunk(self, num_retries: int = 0):
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_google_upload_session_reports_progress_and_result():
    request = _FakeRequest([( _FakeProgress(50, 100), None), (None, {"id": "VID9"})])
    session = GoogleUploadSession(request)
    fraction, resource = session.next_chunk()
    assert 0.4 < fraction < 1.0 and resource is None
    assert session.bytes_sent == 50
    assert session.session_uri == "https://upload.example/session"
    fraction, resource = session.next_chunk()
    assert fraction == 1.0 and resource == {"id": "VID9"}
    assert session.bytes_sent == 100


def test_google_upload_session_translates_http_errors():
    class HttpError(Exception):
        def __init__(self) -> None:
            super().__init__("401")
            self.resp = type("Resp", (), {"status": 401})()
            self.content = b'{"error": {"message": "Invalid Credentials"}}'

    session = GoogleUploadSession(_FakeRequest([HttpError()]))
    with pytest.raises(PublishError) as caught:
        session.next_chunk()
    assert caught.value.kind == AUTH_EXPIRED
