"""Zernio integration tests. Every network call is either a fake transport or a loopback server."""

from __future__ import annotations

import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from videostudio import cli, db
from videostudio.publish import secrets as publish_secrets
from videostudio.publish import zernio, zernio_store
from videostudio.publish.types import AUTH_EXPIRED, TRANSIENT, VALIDATION, PublishError, UploadCanceled

from fake_publish import FakeTransport, MemoryCredentialStore, json_response, make_asset

KEY = "sk_" + "0123456789abcdef" * 2


@pytest.fixture()
def memory_store(monkeypatch):
    store = MemoryCredentialStore()
    publish_secrets.set_store(store)
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    yield store
    publish_secrets.set_store(None)


@pytest.fixture()
def client():
    transport = FakeTransport()
    return zernio.ZernioClient(KEY, transport=transport, sleep=lambda seconds: None), transport


# ---------------------------------------------------------------------- accounts / auth
def test_accounts_are_parsed(client):
    ro, transport = client
    transport.handler = lambda method, url, headers, body: json_response(
        200,
        {
            "accounts": [
                {"_id": "64e1f0a9e2b5af0012ab34cd", "platform": "tiktok", "username": "@studio", "profileId": "p1"},
                {
                    "_id": "66b2e19d8c3f5a7e9d0b1c2d",
                    "platform": "instagram",
                    "displayName": "Studio",
                    "isActive": False,
                    "profileId": {"_id": "prof-1", "name": "Default"},
                },
                {"platform": "broken"},
            ]
        },
    )
    accounts = ro.accounts()
    assert [account.platform for account in accounts] == ["tiktok", "instagram"]
    assert accounts[0].label == "tiktok · @studio"
    assert accounts[1].active is False
    # The real API populates profileId as an object.
    assert (accounts[1].profile_id, accounts[1].profile_name) == ("prof-1", "Default")
    assert transport.requests[0]["url"] == f"{zernio.BASE_URL}/accounts"
    assert transport.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"


def test_missing_api_key_points_at_the_ui(monkeypatch):
    publish_secrets.set_store(MemoryCredentialStore())
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    client = zernio.ZernioClient("", transport=FakeTransport())
    with pytest.raises(zernio.ZernioAuthError) as caught:
        client.accounts()
    assert "No Zernio API key" in str(caught.value)
    assert "Other platforms" in str(caught.value)


def test_invalid_key_401_is_classified_as_authentication(client):
    ro, transport = client

    def reject(*_args):
        return json_response(
            401, {"error": "Invalid, revoked or expired API key.", "type": "authentication_error", "code": "invalid_credentials"}
        )

    transport.handler = reject
    with pytest.raises(zernio.ZernioAuthError) as caught:
        ro.accounts()
    assert caught.value.kind == AUTH_EXPIRED
    assert caught.value.status_code == 401
    assert "revoked or expired" in str(caught.value)
    assert "dashboard" in str(caught.value)
    assert len(transport.requests) == 1, "auth failures must never be retried"


def test_rate_limit_waits_for_retry_after_then_succeeds(monkeypatch):
    transport = FakeTransport()
    sleeps: list[float] = []
    ro = zernio.ZernioClient(KEY, transport=transport, sleep=sleeps.append)
    calls = {"n": 0}

    def handler(*_args):
        calls["n"] += 1
        if calls["n"] == 1:
            return json_response(429, {"error": "Too many requests"}, {"Retry-After": "7"})
        return json_response(200, {"accounts": []})

    transport.handler = handler
    assert ro.accounts() == []
    assert sleeps == [7.0]


def test_server_errors_retry_and_then_report_transient():
    transport = FakeTransport(lambda *_: json_response(503, {"error": "upstream down"}))
    ro = zernio.ZernioClient(KEY, transport=transport, attempts=3, sleep=lambda _s: None)
    with pytest.raises(zernio.ZernioError) as caught:
        ro.accounts()
    assert caught.value.kind == TRANSIENT and caught.value.retryable
    assert len(transport.requests) == 3


def test_connection_failures_are_retried_then_reported(monkeypatch):
    from videostudio.publish.http import TransportError

    class Broken(FakeTransport):
        def request(self, *_args, **_kwargs):
            raise TransportError("dns failure")

    ro = zernio.ZernioClient(KEY, transport=Broken(), attempts=2, sleep=lambda _s: None)
    with pytest.raises(zernio.ZernioError) as caught:
        ro.accounts()
    assert caught.value.retryable and "unreachable" in str(caught.value)


# ---------------------------------------------------------------------- posts
def test_create_post_payload_is_exact(client):
    ro, transport = client
    transport.handler = lambda *_: json_response(
        200, {"post": {"_id": "65f1c0a9e2b5af0012ab34cd", "status": "scheduled"}}
    )
    post = ro.create_post(
        content="Launch day",
        title="Episode 1",
        accounts=[zernio.ZernioAccount(id="acc-1", platform="tiktok")],
        media_url="https://media.zernio.com/temp/x.mp4",
        tags=["#shorts"],
        scheduled_for="2026-12-01T09:00:00Z",
        idempotency_key="vs-1",
    )
    sent = json.loads(transport.requests[0]["body"])
    assert sent == {
        "content": "Launch day",
        "title": "Episode 1",
        "platforms": [{"platform": "tiktok", "accountId": "acc-1"}],
        "mediaItems": [{"type": "video", "url": "https://media.zernio.com/temp/x.mp4"}],
        "tags": ["shorts"],
        "scheduledFor": "2026-12-01T09:00:00Z",
    }
    assert transport.requests[0]["method"] == "POST"
    assert transport.requests[0]["url"].endswith("/posts")
    assert transport.requests[0]["headers"]["Idempotency-Key"] == "vs-1"
    assert post.id == "65f1c0a9e2b5af0012ab34cd"
    assert post.status == "scheduled"


def test_draft_posts_need_a_caption_and_no_accounts(client):
    ro, transport = client
    transport.handler = lambda *_: json_response(200, {"post": {"_id": "p", "status": "draft"}})
    ro.create_post(content="", title="", is_draft=True)
    assert json.loads(transport.requests[0]["body"]) == {"content": "", "platforms": [], "isDraft": True}
    with pytest.raises(zernio.ZernioValidationError):
        ro.create_post(content="   ", title="")


def test_non_draft_posts_require_an_account(client):
    ro, _transport = client
    with pytest.raises(zernio.ZernioValidationError) as caught:
        ro.create_post(content="hello")
    assert "connected Zernio account" in str(caught.value)


def test_publish_now_and_schedule_are_mutually_exclusive(client):
    ro, _transport = client
    with pytest.raises(zernio.ZernioValidationError):
        ro.create_post(
            content="x",
            accounts=[zernio.ZernioAccount(id="a", platform="tiktok")],
            publish_now=True,
            scheduled_for="2026-12-01T09:00:00Z",
        )


def test_duplicate_content_409_is_a_clear_validation_error(client):
    ro, transport = client
    transport.handler = lambda *_: json_response(409, {"error": "Duplicate content", "code": "duplicate_post"})
    with pytest.raises(zernio.ZernioValidationError) as caught:
        ro.create_post(content="same", accounts=[zernio.ZernioAccount(id="a", platform="x")])
    assert "duplicate" in str(caught.value).lower()
    assert caught.value.kind == VALIDATION


def test_post_status_and_retry(client):
    ro, transport = client
    transport.handler = lambda method, url, *_args: json_response(
        200, {"post": {"_id": "p1", "status": "published" if method == "POST" else "scheduled"}}
    )
    assert ro.post("p1").status == "scheduled"
    assert ro.retry_post("p1").status == "published"
    assert [request["url"].split(zernio.BASE_URL)[-1] for request in transport.requests] == [
        "/posts/p1",
        "/posts/p1/retry",
    ]


# ---------------------------------------------------------------------- media upload
class _UploadHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_PUT(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", "0") or 0)
        try:
            body = self.rfile.read(length) if length else b""
        except Exception:  # noqa: BLE001 - a canceled upload closes the socket
            body = b""
        self.server.received = body  # type: ignore[attr-defined]
        self.server.content_type = self.headers.get("Content-Type")  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args) -> None:  # keep pytest output quiet
        return None


@pytest.fixture()
def upload_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _UploadHandler)
    server.received = b""  # type: ignore[attr-defined]
    server.content_type = ""  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_upload_media_streams_the_file_with_real_progress(upload_server, tmp_path):
    payload = b"v" * (3 * 1024 * 1024 + 17)
    file = tmp_path / "clip.mp4"
    file.write_bytes(payload)
    url = f"http://127.0.0.1:{upload_server.server_address[1]}/upload"
    transport = FakeTransport(
        lambda *_: json_response(
            200,
            {
                "uploadUrl": url,
                "publicUrl": "https://media.zernio.com/temp/clip.mp4",
                "key": "temp/clip.mp4",
                "type": "video",
            },
        )
    )
    ro = zernio.ZernioClient(KEY, transport=transport)
    seen: list[tuple[int, int]] = []
    uploaded = ro.upload_media(file, on_progress=lambda sent, total: seen.append((sent, total)))

    assert json.loads(transport.requests[0]["body"]) == {"filename": "clip.mp4", "contentType": "video/mp4"}
    assert upload_server.received == payload  # type: ignore[attr-defined]
    assert upload_server.content_type == "video/mp4"  # type: ignore[attr-defined]
    assert uploaded.public_url == "https://media.zernio.com/temp/clip.mp4"
    assert uploaded.media_type == "video"
    assert uploaded.bytes_sent == len(payload)
    assert seen[0][0] == 1024 * 1024, "progress is reported per chunk, not as a single jump"
    assert seen[-1] == (len(payload), len(payload))
    assert [sent for sent, _total in seen] == sorted(sent for sent, _total in seen)


def test_stream_put_can_be_canceled(upload_server, tmp_path):
    file = tmp_path / "big.mp4"
    file.write_bytes(b"z" * (4 * 1024 * 1024))
    url = f"http://127.0.0.1:{upload_server.server_address[1]}/upload"
    checks = {"n": 0}

    def cancel() -> bool:
        checks["n"] += 1
        return checks["n"] > 1

    with pytest.raises(UploadCanceled):
        zernio.stream_put(url, file, "video/mp4", cancel=cancel, chunk_size=1024 * 1024)


def test_upload_media_rejects_missing_and_empty_files(client, tmp_path):
    ro, _transport = client
    with pytest.raises(zernio.ZernioValidationError):
        ro.upload_media(tmp_path / "nope.mp4")
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(zernio.ZernioValidationError):
        ro.upload_media(empty)


def test_presign_without_urls_fails_loudly(client):
    ro, transport = client
    transport.handler = lambda *_: json_response(200, {"key": "temp/x"})
    with pytest.raises(zernio.ZernioError) as caught:
        ro.presign("x.mp4", "video/mp4")
    assert "presigned" in str(caught.value)


# ---------------------------------------------------------------------- key storage
def test_api_key_is_stored_in_the_credential_store(memory_store):
    assert zernio.api_key() == ""
    zernio.save_api_key(KEY)
    assert memory_store.data["zernio-api-key"] == {"api_key": KEY}
    assert zernio.api_key() == KEY
    assert zernio.masked(KEY).endswith(KEY[-4:]) and KEY not in zernio.masked(KEY)
    assert "in-memory" in zernio.key_source()
    zernio.clear_api_key()
    assert zernio.api_key() == ""


def test_rejected_keys_are_not_saved(memory_store):
    with pytest.raises(zernio.ZernioValidationError):
        zernio.save_api_key("   ")
    with pytest.raises(zernio.ZernioValidationError):
        zernio.save_api_key("not a key")
    assert memory_store.data == {}


def test_environment_variable_wins_over_the_store(memory_store, monkeypatch):
    zernio.save_api_key(KEY)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_env_0123456789abcdef")
    assert zernio.api_key() == "sk_env_0123456789abcdef"
    assert "ZERNIO_API_KEY" in zernio.key_source()


# ---------------------------------------------------------------------- storage
def test_post_roundtrip_and_duplicate_detection(conn, tmp_path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"data")
    account = zernio.ZernioAccount(id="acc-1", platform="tiktok", username="@studio")
    row = zernio_store.create_post(
        conn,
        title="Episode",
        content="caption",
        media_path=str(media),
        accounts=[account],
        status="draft",
    )
    assert row["status"] == "draft"
    assert zernio_store.platforms_label(row) == "tiktok"

    updated = zernio_store.mark_uploaded(
        conn, row["id"], media_url="https://media.zernio.com/temp/x.mp4", remote_id="65f1", status="scheduled"
    )
    assert updated["remote_id"] == "65f1" and updated["media_url"].startswith("https://media.")
    assert zernio_store.recent_posts(conn)[0]["id"] == row["id"]

    assert zernio_store.duplicate_of(conn, str(media), [account]) is not None
    assert zernio_store.duplicate_of(conn, str(media), [zernio.ZernioAccount(id="other", platform="x")]) is None

    failed = zernio_store.mark_failed(conn, row["id"], "boom")
    assert failed["status"] == "failed" and failed["error"] == "boom"
    assert zernio_store.duplicate_of(conn, str(media), [account]) is None, "a failed attempt is not a duplicate"


def test_unknown_fields_and_statuses_are_refused(conn):
    row = zernio_store.create_post(conn, content="x", status="draft")
    with pytest.raises(PublishError):
        zernio_store.update_post(conn, row["id"], status="teleported")
    with pytest.raises(PublishError):
        zernio_store.update_post(conn, row["id"], password="hunter2")


def test_migration_adds_the_zernio_table_to_an_existing_catalogue(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite3"
    with monkeypatch.context() as patch:
        # Simulate a catalogue from before the zernio migration: drop every
        # migration after 3, whatever the current schema version is.
        for version in [v for v in db._MIGRATIONS if v > 3]:
            patch.delitem(db._MIGRATIONS, version)
        conn = db.open_database(path)
        assert db.current_version(conn) == 3
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='zernio_post'").fetchone() is None
        conn.close()
    conn = db.open_database(path)
    assert db.current_version(conn) == db.SCHEMA_VERSION
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(zernio_post)")}
    assert {"id", "media_path", "accounts", "status", "remote_id"} <= columns
    conn.close()


# ---------------------------------------------------------------------- cli
class _FakeClient:
    created: dict = {}
    uploaded: list = []

    def __init__(self, *args, **kwargs):
        pass

    def accounts(self):
        return [
            zernio.ZernioAccount(id="acc-tiktok", platform="tiktok", username="@studio"),
            zernio.ZernioAccount(id="acc-ig", platform="instagram", username="@studio"),
        ]

    def upload_media(self, path, *, on_progress=None, **_kwargs):
        self.uploaded.append(Path(path))
        if on_progress is not None:
            on_progress(5, 10)
            on_progress(10, 10)
        return zernio.PresignedUpload(
            upload_url="https://example.invalid/put",
            public_url="https://media.zernio.com/temp/cli.mp4",
            media_type="video",
            bytes_sent=10,
        )

    def create_post(self, **kwargs):
        type(self).created = kwargs
        return zernio.ZernioPost(id="65f1c0a9e2b5af0012ab34cd", status="draft" if kwargs.get("is_draft") else "scheduled")


@pytest.fixture()
def cli_ready(tmp_path, monkeypatch, memory_store):
    monkeypatch.setattr(zernio, "ZernioClient", _FakeClient)
    database = tmp_path / "zernio-cli.sqlite3"
    conn = db.open_database(database)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"video")
    asset_id = make_asset(conn, clip, title="CLI clip")
    conn.close()
    return {"db": str(database), "clip": clip, "asset": asset_id}


def _run(capsys, *argv: str) -> tuple[int, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_cli_key_status_and_clear(capsys, memory_store, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(KEY + "\n"))
    code, out = _run(capsys, "zernio", "key", "--stdin")
    assert code == 0 and "stored in" in out
    assert zernio.api_key() == KEY
    code, out = _run(capsys, "zernio", "key")
    assert code == 0 and "in-memory" in out and KEY not in out
    code, _out = _run(capsys, "zernio", "key", "--clear")
    assert code == 0 and zernio.api_key() == ""


def test_cli_post_defaults_to_a_draft_and_records_history(capsys, cli_ready):
    code, out = _run(
        capsys,
        "--db",
        cli_ready["db"],
        "zernio",
        "post",
        "--file",
        str(cli_ready["clip"]),
        "--caption",
        "Caption",
        "--account",
        "acc-tiktok",
    )
    assert code == 0, out
    assert _FakeClient.created["is_draft"] is True
    assert _FakeClient.created["publish_now"] is False
    assert _FakeClient.created["idempotency_key"].startswith("vs-")
    conn = db.open_database(cli_ready["db"])
    row = zernio_store.recent_posts(conn)[0]
    assert row["status"] == "draft"
    assert row["remote_id"] == "65f1c0a9e2b5af0012ab34cd"
    assert row["media_url"] == "https://media.zernio.com/temp/cli.mp4"
    assert row["platforms"] == '["tiktok"]'
    conn.close()

    code, out = _run(capsys, "--db", cli_ready["db"], "zernio", "history")
    assert code == 0 and "tiktok" in out


def test_cli_refuses_an_unconfirmed_publish_now(capsys, cli_ready):
    with pytest.raises(SystemExit) as caught:
        _run(
            capsys,
            "--db",
            cli_ready["db"],
            "zernio",
            "post",
            "--file",
            str(cli_ready["clip"]),
            "--caption",
            "Now",
            "--account",
            "acc-ig",
            "--now",
        )
    assert "confirm-publish" in str(caught.value)


def test_cli_schedules_with_the_selected_platform(capsys, cli_ready):
    code, out = _run(
        capsys,
        "--db",
        cli_ready["db"],
        "zernio",
        "post",
        "--file",
        str(cli_ready["clip"]),
        "--caption",
        "Later",
        "--platform",
        "instagram",
        "--schedule",
        "2026-12-01T09:00:00Z",
    )
    assert code == 0, out
    assert _FakeClient.created["scheduled_for"] == "2026-12-01T09:00:00Z"
    assert [account.id for account in _FakeClient.created["accounts"]] == ["acc-ig"]
    conn = db.open_database(cli_ready["db"])
    assert zernio_store.recent_posts(conn)[0]["status"] == "scheduled"
    conn.close()


def test_cli_reports_a_failed_upload_and_keeps_the_attempt(capsys, cli_ready, monkeypatch):
    class Broken(_FakeClient):
        def upload_media(self, path, **_kwargs):
            raise zernio.ZernioError("Zernio refused the media upload (HTTP 500)", TRANSIENT, retryable=True)

    monkeypatch.setattr(zernio, "ZernioClient", Broken)
    with pytest.raises(SystemExit) as caught:
        _run(
            capsys,
            "--db",
            cli_ready["db"],
            "zernio",
            "post",
            "--file",
            str(cli_ready["clip"]),
            "--caption",
            "Boom",
            "--account",
            "acc-ig",
        )
    assert "HTTP 500" in str(caught.value)
    conn = db.open_database(cli_ready["db"])
    row = zernio_store.recent_posts(conn)[0]
    assert row["status"] == "failed" and "HTTP 500" in row["error"]
    conn.close()
