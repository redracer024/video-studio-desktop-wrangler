"""Opt-in integration tests against a real YouTube account.

These are skipped unless the operator deliberately enables them, because they talk to Google and
one of them uploads. Nothing here runs an upload without **both** ``VIDEO_STUDIO_YOUTUBE_IT=1``
and ``VIDEO_STUDIO_YOUTUBE_IT_CONFIRM=upload-private``, and the upload is always private.

Environment:
    VIDEO_STUDIO_YOUTUBE_IT=1                 enable the read-only checks
    VIDEO_STUDIO_YOUTUBE_IT_CONFIRM           "upload-private" to allow the upload test
    VIDEO_STUDIO_YOUTUBE_IT_FILE              path of the clip to upload (required for upload)
    VIDEO_STUDIO_DB                           catalogue database with a connected account
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from videostudio import db
from videostudio.paths import default_db_path
from videostudio.publish import store, youtube
from videostudio.publish.types import UploadMetadata


pytestmark = pytest.mark.youtube_it


def _enabled() -> bool:
    return os.environ.get("VIDEO_STUDIO_YOUTUBE_IT") == "1"


def _database() -> Path:
    return Path(os.environ.get("VIDEO_STUDIO_DB") or default_db_path()).expanduser()


@pytest.fixture()
def real_provider():
    if not _enabled():
        pytest.skip("set VIDEO_STUDIO_YOUTUBE_IT=1 to run the YouTube integration tests")
    conn = db.open_database(_database())
    provider = youtube.YouTubeProvider(conn)
    if not store.account_rows(conn, "youtube"):
        pytest.skip("no connected YouTube account in the catalogue; run `video-studio publish connect`")
    yield provider, conn
    conn.close()


def test_account_round_trip(real_provider):
    provider, conn = real_provider
    for row in store.account_rows(conn, "youtube"):
        channel = provider.test_connection(row["id"])
        assert channel.channel_id
        assert channel.status == "connected"


def test_private_upload_end_to_end(real_provider):
    provider, conn = real_provider
    if os.environ.get("VIDEO_STUDIO_YOUTUBE_IT_CONFIRM") != "upload-private":
        pytest.skip("set VIDEO_STUDIO_YOUTUBE_IT_CONFIRM=upload-private to allow one private upload")
    source = os.environ.get("VIDEO_STUDIO_YOUTUBE_IT_FILE", "")
    if not source or not Path(source).is_file():
        pytest.skip("set VIDEO_STUDIO_YOUTUBE_IT_FILE to a clip you are willing to publish")

    account = store.account_rows(conn, "youtube")[0]
    target = store.validate_target(source, kind="original")
    metadata = UploadMetadata(
        title="Video Studio private test upload",
        description="Automated private upload created by Video Studio's integration test.",
        tags=["video-studio-test"],
        visibility="private",
        synthetic_disclosure=True,
    )
    job = store.create_job(conn, provider="youtube", account=account, target=target, metadata=metadata)
    assert job["visibility"] == "private"

    progress: list[str] = []
    outcome = provider.upload(
        store.job(conn, job["id"]),
        chunk_size=1024 * 1024,
        on_progress=lambda update: progress.append(update.describe()),
    )
    assert outcome.video_id, "YouTube did not return a video id"
    assert progress

    status = provider.video_status(account["id"], outcome.video_id)
    assert status["privacy"] == "private"
    assert status["processing_status"] in ("processing", "succeeded", "uploaded", "")

    store.update_job(
        conn,
        job["id"],
        status="uploading",
        remote_video_id=outcome.video_id,
        remote_url=provider.watch_url(outcome.video_id),
    )
    store.set_status(conn, job["id"], "processing")
    store.set_status(conn, job["id"], "published", processing_status=status["processing_status"])

    print(f"\nprivate test upload: {provider.watch_url(outcome.video_id)}")
    print(f"YouTube Studio:      {provider.studio_url(outcome.video_id)}")
    print("Verify title, description and privacy in Studio, then delete it there if unwanted.")
