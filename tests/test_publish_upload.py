from __future__ import annotations

import json
from pathlib import Path

import pytest

from videostudio.publish.types import (
    AUTH_EXPIRED,
    QUOTA,
    TRANSIENT,
    VALIDATION,
    PublishError,
    SessionExpired,
    UploadCanceled,
    ProgressTracker,
)
from videostudio.publish import types
from videostudio.publish.uploader import (
    DEFAULT_CHUNK_SIZE,
    MIN_CHUNK_SIZE,
    HttpUploadSession,
    initiate_session,
    normalize_chunk_size,
    resume_session,
    upload_with_retries,
)

from fake_publish import FakeUploadServer, FakeTransport, json_response

CHUNK = 256 * 1024


def make_file(tmp_path: Path, size: int = 700_000) -> Path:
    target = tmp_path / "clip.mp4"
    target.write_bytes(bytes(range(256)) * (size // 256) + b"\0" * (size % 256))
    return target


def session_for(server: FakeUploadServer, path: Path, token: str = "token-1", **kwargs) -> HttpUploadSession:
    return resume_session(
        server.session_uri,
        path,
        access_token=token,
        bytes_total=server.total,
        transport=FakeTransport(server.handler),
        chunk_size=kwargs.pop("chunk_size", CHUNK),
        **kwargs,
    )


def test_normalize_chunk_size_respects_protocol_quantum():
    assert normalize_chunk_size(None) == DEFAULT_CHUNK_SIZE
    assert normalize_chunk_size(1) == MIN_CHUNK_SIZE
    assert normalize_chunk_size(MIN_CHUNK_SIZE + 100) == MIN_CHUNK_SIZE
    assert normalize_chunk_size(10_000_000) % (256 * 1024) == 0
    assert normalize_chunk_size(10**12) == 64 * 1024 * 1024


def test_full_upload_sends_every_byte_and_reports_progress(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    session = session_for(server, path)
    progress = []
    outcome = upload_with_retries(
        session,
        tracker=ProgressTracker(server.total),
        on_progress=lambda update: progress.append(update),
        sleep=lambda seconds: None,
    )
    assert outcome.video_id == server.video_id
    assert outcome.url.endswith(server.video_id)
    assert server.received == server.total
    assert progress
    assert progress[-1].fraction == 1.0
    assert progress[0].fraction < 0.5
    assert [p.bytes_sent for p in progress] == sorted(p.bytes_sent for p in progress)
    assert any(0 < p.fraction < 1 for p in progress)


def test_resume_continues_from_the_server_offset(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    server.received = 300_000  # simulate a session that already uploaded part of the file
    session = session_for(server, path)
    outcome = upload_with_retries(session, sleep=lambda seconds: None)
    assert outcome.video_id == server.video_id
    assert server.received == server.total
    first_put = [r for r in server.requests if r["method"] == "PUT"][0]
    assert first_put["headers"]["Content-Range"] == f"bytes */{server.total}"


def test_resuming_a_finished_session_yields_the_existing_video(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    server.received = server.total
    outcome = upload_with_retries(session_for(server, path), sleep=lambda seconds: None)
    assert outcome.video_id == server.video_id


def test_unknown_session_raises_session_expired(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size, session_found=False)
    with pytest.raises(SessionExpired):
        upload_with_retries(session_for(server, path), sleep=lambda seconds: None)


def test_401_refreshes_the_access_token_and_continues(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size, fail_first_put_with_401=True)
    tokens = iter(["token-2", "token-3", "token-4"])
    session = session_for(server, path, token_refresh=lambda: next(tokens))
    outcome = upload_with_retries(session, sleep=lambda seconds: None)
    assert outcome.video_id == server.video_id
    auth_headers = [r["headers"].get("Authorization") for r in server.requests if r["method"] == "PUT"]
    assert "Bearer token-2" in auth_headers


def test_transient_errors_are_retried_with_increasing_delays(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size, failures=[503, 500])
    sleeps: list[float] = []
    outcome = upload_with_retries(
        session_for(server, path), sleep=sleeps.append, jitter=0.0, base_delay=1.0
    )
    assert outcome.video_id == server.video_id
    assert len(sleeps) == 2
    assert sleeps[0] <= sleeps[1]


def test_retries_are_bounded(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size, failures=[503] * 10)
    with pytest.raises(PublishError) as caught:
        upload_with_retries(
            session_for(server, path), sleep=lambda seconds: None, max_attempts=2, jitter=0.0
        )
    assert caught.value.kind == TRANSIENT
    assert caught.value.retryable is True
    assert server.puts == 3  # initial attempt + two retries


def test_quota_errors_are_never_retried(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size, failures=[403])
    sleeps: list[float] = []
    with pytest.raises(PublishError) as caught:
        upload_with_retries(session_for(server, path), sleep=sleeps.append)
    assert caught.value.kind == QUOTA
    assert caught.value.retryable is False
    assert sleeps == []


def test_validation_errors_are_never_retried(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size, failures=[400])
    sleeps: list[float] = []
    with pytest.raises(PublishError) as caught:
        upload_with_retries(session_for(server, path), sleep=sleeps.append)
    assert caught.value.kind == VALIDATION
    assert sleeps == []


def test_cancel_stops_before_the_first_chunk(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    with pytest.raises(UploadCanceled):
        upload_with_retries(session_for(server, path), cancel=lambda: True, sleep=lambda seconds: None)
    assert server.received == 0


def test_cancel_between_chunks_leaves_a_resumable_session(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    seen: list[int] = []

    def cancel() -> bool:
        seen.append(server.received)
        return len([value for value in seen if value > 0]) >= 1

    with pytest.raises(UploadCanceled):
        upload_with_retries(session_for(server, path), cancel=cancel, sleep=lambda seconds: None)
    assert 0 < server.received < server.total


def test_session_uri_is_persisted_as_it_arrives(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    saved: list[tuple[str, int]] = []
    upload_with_retries(
        session_for(server, path),
        on_session=lambda uri, sent: saved.append((uri, sent)),
        sleep=lambda seconds: None,
    )
    assert saved and all(uri == server.session_uri for uri, _sent in saved)


def test_initiate_session_posts_insert_request(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    session = initiate_session(
        {"snippet": {"title": "T"}, "status": {"privacyStatus": "private"}},
        path,
        access_token="token-1",
        transport=FakeTransport(server.handler),
        chunk_size=CHUNK,
    )
    assert session.session_uri == server.session_uri
    assert session.bytes_total == server.total
    initiation = server.requests[0]
    assert initiation["method"] == "POST"
    assert "uploadType=resumable" in initiation["url"]
    assert "part=snippet,status" in initiation["url"]
    assert json.loads(initiation["body"])["status"]["privacyStatus"] == "private"


def test_disclosure_field_is_dropped_when_the_api_rejects_it(tmp_path):
    path = make_file(tmp_path)
    server = FakeUploadServer(path.stat().st_size)
    calls: list[dict] = []

    def handler(method: str, url: str, headers: dict, body: bytes):
        if method == "POST" and "/upload/" in url:
            payload = json.loads(body)
            calls.append(payload)
            if "containsSyntheticMedia" in payload.get("status", {}):
                return json_response(400, {"error": {"message": "Invalid value for: containsSyntheticMedia"}})
        return server.handler(method, url, headers, body)

    session = initiate_session(
        {"snippet": {"title": "T"}, "status": {"privacyStatus": "private", "containsSyntheticMedia": True}},
        path,
        access_token="t",
        transport=FakeTransport(handler),
        chunk_size=CHUNK,
    )
    assert session.session_uri == server.session_uri
    assert len(calls) == 2
    assert "containsSyntheticMedia" not in calls[1]["status"]


def test_rest_api_sets_a_custom_thumbnail(tmp_path):
    from videostudio.publish.youtube import RestYouTubeApi

    image = tmp_path / "cover.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    transport = FakeTransport(lambda *args: json_response(200, {"items": [{"default": "https://x"}]}))
    api = RestYouTubeApi("token-1", transport=transport)
    api.set_thumbnail("VID123abc", image)

    call = transport.requests[0]
    assert call["method"] == "POST"
    assert "thumbnails/set" in call["url"]
    assert "uploadType=media" in call["url"]
    assert "videoId=VID123abc" in call["url"]
    assert call["headers"]["Authorization"] == "Bearer token-1"
    assert call["headers"]["Content-Type"] == "image/png"
    assert call["body"] == image.read_bytes()


def test_rest_api_refuses_an_unsupported_thumbnail(tmp_path):
    from videostudio.publish.youtube import RestYouTubeApi

    image = tmp_path / "cover.jpg"
    image.write_bytes(b"0" * (types.MAX_THUMBNAIL_BYTES + 1))
    transport = FakeTransport(lambda *args: json_response(200, {}))
    with pytest.raises(PublishError) as caught:
        RestYouTubeApi("t", transport=transport).set_thumbnail("VID1", image)
    assert caught.value.kind == VALIDATION
    assert transport.requests == [], "an oversized image must never be sent"


def test_missing_session_uri_is_a_retryable_error(tmp_path):
    path = make_file(tmp_path)
    transport = FakeTransport(lambda *args: json_response(200, {}))
    with pytest.raises(PublishError) as caught:
        initiate_session({"snippet": {"title": "T"}}, path, access_token="t", transport=transport)
    assert caught.value.retryable is True
