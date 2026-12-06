from __future__ import annotations

import functools
import json
from pathlib import Path

import pytest

from videostudio import db
from videostudio.publish import store, youtube
from videostudio.publish.oauth import TokenSet
from videostudio.publish.types import (
    AUTH_EXPIRED,
    QUOTA,
    UNCERTAIN,
    VALIDATION,
    PublishError,
    UploadMetadata,
)
from fake_publish import (
    FakeUploadServer,
    FakeYouTubeTransport,
    MemoryCredentialStore,
    json_response,
    make_asset,
)

CLIENT_JSON = {
    "installed": {
        "client_id": "1234567890-abcdef.apps.googleusercontent.com",
        "project_id": "video-studio-test",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_secret": "s3cret",
    }
}


def rest_api_factory(tokens, **kwargs):
    return youtube.build_api(tokens, prefer_google=False, **kwargs)


def make_provider(conn, transport, credentials, authorizer=None):
    return youtube.YouTubeProvider(
        conn,
        transport=transport,
        credential_store=credentials,
        api_factory=rest_api_factory,
        authorizer=authorizer,
    )


@pytest.fixture()
def clip(tmp_path, clip_factory) -> Path:
    target = tmp_path / "published.mp4"
    target.write_bytes(clip_factory("publish_source", 1.0).read_bytes())
    return target


def connected_provider(conn, clip: Path, *, video_id: str = "VID123abc"):
    upload = FakeUploadServer(clip.stat().st_size, video_id=video_id)
    transport = FakeYouTubeTransport(upload)
    credentials = MemoryCredentialStore()

    def authorizer(config, scopes, **kwargs):
        return TokenSet(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=0.0,
            scopes=list(scopes),
            client_id=config.client_id,
            client_secret=config.client_secret,
            token_uri=config.token_uri,
        )

    provider = make_provider(conn, transport, credentials, authorizer)
    return provider, upload, transport, credentials


def write_client(tmp_path: Path) -> Path:
    target = tmp_path / "client.json"
    target.write_text(json.dumps(CLIENT_JSON), encoding="utf-8")
    return target


def job_for(conn, asset_id: str, account, clip: Path, **overrides):
    from videostudio.publish.store import TargetFile

    target = TargetFile(path=clip, kind="original", asset_id=asset_id, size_bytes=clip.stat().st_size)
    metadata = UploadMetadata(
        title=overrides.pop("title", "Boundary Less One — Chapter 1"),
        description="A BodySignal short.",
        tags=["shorts"],
        **overrides,
    )
    return store.create_job(conn, provider="youtube", account=account, target=target, metadata=metadata, asset_id=asset_id)


# ---------------------------------------------------------------------- connection
def test_connect_stores_the_account_and_credentials(conn, tmp_path, clip):
    provider, _upload, transport, credentials = connected_provider(conn, clip)
    channel = provider.connect(write_client(tmp_path))
    assert channel.channel_id == "UC_test_channel"
    assert channel.title == "BodySignal Studio"
    assert credentials.data["youtube:UC_test_channel"]["refresh_token"] == "refresh-1"
    row = store.account_for_channel(conn, "youtube", "UC_test_channel")
    assert row is not None and row["status"] == "connected"
    assert row["channel_handle"] == "@bodysignal"
    # Only upload + readonly scopes are requested and stored.
    assert sorted(row["scopes"].split()) == sorted(youtube.YOUTUBE_SCOPES)
    # A channel lookup happened exactly once during connect.
    assert len([r for r in transport.requests if "/channels" in r["url"]]) == 1


def test_connect_requires_a_channel(conn, tmp_path, clip):
    upload = FakeUploadServer(clip.stat().st_size)
    transport = FakeYouTubeTransport(upload, has_channel=False)
    credentials = MemoryCredentialStore()

    def authorizer(config, scopes, **kwargs):
        return TokenSet(access_token="a", refresh_token="r", client_id=config.client_id)

    provider = make_provider(conn, transport, credentials, authorizer)
    with pytest.raises(PublishError) as caught:
        provider.connect(write_client(tmp_path))
    assert "no YouTube channel" in str(caught.value)
    assert credentials.data == {}, "a failed connection must not store credentials"


def test_accounts_and_test_connection(conn, tmp_path, clip):
    provider, _upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    accounts = provider.accounts()
    assert len(accounts) == 1
    assert accounts[0].label == "BodySignal Studio (UC_test_channel)"
    channel = provider.test_connection(accounts[0].account_id)
    assert channel.status == "connected"


def test_disconnect_revokes_and_forgets(conn, tmp_path, clip):
    provider, _upload, transport, credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    provider.disconnect(account["id"])
    assert store.account_rows(conn) == []
    assert credentials.data == {}
    assert any("revoke" in request["url"] for request in transport.requests)


def test_expired_token_is_refreshed_before_upload(conn, tmp_path, clip):
    provider, upload, transport, credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    stored = credentials.data["youtube:UC_test_channel"]
    stored["expires_at"] = 1.0  # long past
    credentials.save("youtube:UC_test_channel", stored)
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    provider.upload(job, chunk_size=256 * 1024)
    assert transport.refreshes == 1
    assert credentials.data["youtube:UC_test_channel"]["access_token"].startswith("access-refreshed")


def test_revoked_credentials_mark_the_account(conn, tmp_path, clip):
    provider, _upload, _transport, credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    credentials.delete("youtube:UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    with pytest.raises(PublishError) as caught:
        provider.upload(job, chunk_size=256 * 1024)
    assert caught.value.kind == AUTH_EXPIRED
    assert store.account(conn, account["id"])["status"] == "revoked"


# ---------------------------------------------------------------------- uploads
def test_upload_streams_the_exact_file(conn, tmp_path, clip):
    provider, upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    before = (clip.stat().st_size, clip.stat().st_mtime_ns, clip.read_bytes())

    progress = []
    outcome = provider.upload(job, chunk_size=256 * 1024, on_progress=progress.append)

    assert outcome.video_id == "VID123abc"
    assert outcome.url == "https://youtu.be/VID123abc"
    assert upload.received == clip.stat().st_size
    assert upload.metadata["snippet"]["title"] == "Boundary Less One — Chapter 1"
    assert upload.metadata["status"]["privacyStatus"] == "private"
    assert upload.metadata["status"]["containsSyntheticMedia"] is True
    assert progress and progress[-1].fraction == 1.0
    after = (clip.stat().st_size, clip.stat().st_mtime_ns, clip.read_bytes())
    assert before == after, "publishing must never modify the source file"


def test_custom_thumbnail_is_sent_after_the_video(conn, tmp_path, clip):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff" + b"0" * 256)
    provider, _upload, transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip, thumbnail_path=str(cover))

    outcome = provider.upload(store.job(conn, job["id"]), chunk_size=256 * 1024)

    assert outcome.video_id == "VID123abc"
    assert outcome.thumbnail_status == "set"
    assert len(transport.thumbnails) == 1
    sent = transport.thumbnails[0]
    assert sent["method"] == "POST"
    assert "videoId=VID123abc" in sent["url"]
    assert "uploadType=media" in sent["url"]
    assert sent["headers"]["Content-Type"] == "image/jpeg"
    assert sent["body"] == cover.read_bytes()
    kinds = [event["kind"] for event in store.events(conn, job["id"])]
    assert "thumbnail.set" in kinds
    assert cover.read_bytes() == sent["body"], "the image is read, never rewritten"


def test_a_rejected_thumbnail_never_invalidates_the_published_video(conn, tmp_path, clip):
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 256)
    provider, _upload, transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip, thumbnail_path=str(cover))
    transport.thumbnail_status = 403  # channel not phone-verified, for example

    outcome = provider.upload(store.job(conn, job["id"]), chunk_size=256 * 1024)

    assert outcome.video_id == "VID123abc", "the video itself uploaded fine"
    assert outcome.thumbnail_status == "failed"
    assert "custom thumbnails" in outcome.thumbnail_error
    kinds = [event["kind"] for event in store.events(conn, job["id"])]
    assert "thumbnail.failed" in kinds


def test_official_client_builds_a_thumbnails_set_request(tmp_path):
    """The dependency-backed path really has ``thumbnails().set`` (constructed, never sent)."""
    pytest.importorskip("googleapiclient")
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    image = tmp_path / "cover.jpg"
    image.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
    service = build(
        "youtube",
        "v3",
        credentials=Credentials(
            token="t", client_id="c", client_secret="s", token_uri="https://oauth2.googleapis.com/token"
        ),
        cache_discovery=False,
        static_discovery=True,
    )
    request = service.thumbnails().set(
        videoId="VID123", media_body=MediaFileUpload(str(image), mimetype="image/jpeg", resumable=False)
    )
    assert request.method == "POST"
    assert "thumbnails/set" in request.uri
    assert "videoId=VID123" in request.uri and "uploadType=media" in request.uri


def test_upload_rejects_invalid_metadata_before_any_request(conn, tmp_path, clip):
    provider, _upload, transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    store.update_job(conn, job["id"], title="")  # the user cleared the title afterwards
    job = store.job(conn, job["id"])
    before = len(transport.requests)
    with pytest.raises(PublishError) as caught:
        provider.upload(job, chunk_size=256 * 1024)
    assert caught.value.kind == VALIDATION
    assert len(transport.requests) == before


def test_upload_rejects_a_missing_file(conn, tmp_path, clip):
    provider, _upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    clip.unlink()
    with pytest.raises(PublishError) as caught:
        provider.upload(job, chunk_size=256 * 1024)
    assert caught.value.kind == VALIDATION


def test_upload_resumes_a_stored_session(conn, tmp_path, clip):
    provider, upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    upload.received = upload.total // 2  # a previous process uploaded half the file
    store.update_job(conn, job["id"], session_uri=upload.session_uri, bytes_sent=upload.received)
    fresh = store.job(conn, job["id"])
    saved: list[tuple[str, int]] = []
    outcome = provider.upload(fresh, chunk_size=256 * 1024, on_session=lambda uri, sent: saved.append((uri, sent)))
    assert outcome.video_id == "VID123abc"
    assert upload.sessions == 0, "resuming must not open a second upload session"
    assert upload.received == upload.total
    assert saved and saved[0][1] >= upload.total // 2


def test_expired_session_falls_back_to_a_new_upload(conn, tmp_path, clip):
    provider, upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    store.update_job(conn, job["id"], session_uri="https://upload.example/dead-session")
    upload.session_found = False
    fresh = store.job(conn, job["id"])
    upload.session_found = True

    def handler(method, url, headers, body):
        if "dead-session" in url:
            return json_response(404, {"error": {"message": "gone"}})
        return upload.handler(method, url, headers, body)

    provider.transport.request = handler  # type: ignore[method-assign]
    outcome = provider.upload(fresh, chunk_size=256 * 1024)
    assert outcome.video_id == "VID123abc"
    assert upload.sessions == 1


def test_uncertain_result_is_reconciled_not_duplicated(conn, tmp_path, clip):
    provider, upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)

    attempts = {"count": 0}
    original = upload.handler

    def flaky(method, url, headers, body):
        response = original(method, url, headers, body)
        if method == "PUT" and response.status == 200 and attempts["count"] == 0:
            attempts["count"] += 1
            return json_response(503, {"error": {"message": "backend hiccup"}})
        return response

    provider.transport.request = flaky  # type: ignore[method-assign]
    outcome = provider.upload(job, chunk_size=256 * 1024)
    # The retry inside the upload loop succeeded; no second video was created.
    assert outcome.video_id == "VID123abc"
    assert upload.sessions == 1


def test_reconcile_finds_a_video_from_an_interrupted_session(conn, tmp_path, clip):
    provider, upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    upload.received = upload.total  # the server already has everything
    found = provider.reconcile(account["id"], upload.session_uri, str(clip), upload.total)
    assert found is not None and found["id"] == "VID123abc"


def test_quota_errors_surface_without_creating_a_second_session(conn, tmp_path, clip):
    provider, upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    asset_id = make_asset(conn, clip)
    job = job_for(conn, asset_id, account, clip)
    upload.failures = [403]
    with pytest.raises(PublishError) as caught:
        provider.upload(job, chunk_size=256 * 1024)
    assert caught.value.kind == QUOTA


def test_video_status_maps_the_api_response(conn, tmp_path, clip):
    provider, _upload, _transport, _credentials = connected_provider(conn, clip)
    provider.connect(write_client(tmp_path))
    account = store.account_for_channel(conn, "youtube", "UC_test_channel")
    status = provider.video_status(account["id"], "VID123abc")
    assert status["id"] == "VID123abc"
    assert status["processing_status"] == "processing"
    assert status["privacy"] == "private"


def test_official_client_builds_a_resumable_insert_session(clip, tmp_path):
    """The google-api-python-client path wires `videos.insert` + MediaFileUpload without network."""
    pytest.importorskip("googleapiclient", reason="the publish extra is not installed")
    api = youtube.GoogleClientYouTubeApi(
        TokenSet(access_token="fake", refresh_token="r", client_id="c.apps.googleusercontent.com", client_secret="s"),
        chunk_size=256 * 1024,
    )
    session = api.start_session(
        {"snippet": {"title": "T"}, "status": {"privacyStatus": "private"}}, clip, 256 * 1024
    )
    assert session.bytes_total == clip.stat().st_size
    assert session.bytes_sent == 0
    assert hasattr(session, "next_chunk")
    request = api._service.videos().insert(part="snippet,status", body={"snippet": {"title": "T"}})
    assert "youtube/v3/videos" in request.uri and "part=snippet%2Cstatus" in request.uri


def test_watch_and_studio_urls():
    provider = object.__new__(youtube.YouTubeProvider)
    assert provider.watch_url("abc") == "https://www.youtube.com/watch?v=abc"
    assert provider.studio_url("abc") == "https://studio.youtube.com/video/abc/edit"
    assert provider.watch_url("") == ""
