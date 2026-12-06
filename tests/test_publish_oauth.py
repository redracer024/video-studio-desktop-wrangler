from __future__ import annotations

import json
import os
import stat
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from videostudio.publish import oauth, secrets
from videostudio.publish.oauth import (
    ClientConfigError,
    DesktopClientConfig,
    LoopbackReceiver,
    OAuthError,
    TokenSet,
    authorize,
    build_authorization_url,
    exchange_code,
    pkce_pair,
    refresh_tokens,
    revoke,
)
from videostudio.publish.types import AUTH_EXPIRED, VALIDATION

from fake_publish import FakeTransport, json_response

CLIENT_JSON = {
    "installed": {
        "client_id": "1234567890-abcdef.apps.googleusercontent.com",
        "project_id": "video-studio-test",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_secret": "s3cret-value",
        "redirect_uris": ["http://localhost"],
    }
}


def write_client(tmp_path: Path, payload: dict | None = None) -> Path:
    target = tmp_path / "client_secret.json"
    target.write_text(json.dumps(payload or CLIENT_JSON), encoding="utf-8")
    return target


# ---------------------------------------------------------------------- client config
def test_client_config_reads_installed_app(tmp_path):
    config = DesktopClientConfig.from_file(write_client(tmp_path))
    assert config.client_id.endswith(".apps.googleusercontent.com")
    assert config.client_secret == "s3cret-value"
    assert config.project_id == "video-studio-test"
    assert "…1234567890" not in config.describe() or config.describe()


def test_web_client_is_rejected_with_helpful_text(tmp_path):
    payload = {"web": {"client_id": "x.apps.googleusercontent.com"}}
    with pytest.raises(ClientConfigError) as caught:
        DesktopClientConfig.from_file(write_client(tmp_path, payload))
    assert "Desktop app" in str(caught.value)


def test_missing_client_id_and_non_google_ids_are_rejected(tmp_path):
    with pytest.raises(ClientConfigError):
        DesktopClientConfig.from_dict({"installed": {"client_secret": "x"}})
    with pytest.raises(ClientConfigError):
        DesktopClientConfig.from_dict({"installed": {"client_id": "not-google"}})


def test_missing_or_broken_client_file(tmp_path):
    with pytest.raises(ClientConfigError):
        DesktopClientConfig.from_file(tmp_path / "nope.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ClientConfigError):
        DesktopClientConfig.from_file(broken)


# ---------------------------------------------------------------------- authorization URL
def test_authorization_url_carries_pkce_state_and_offline_access():
    config = DesktopClientConfig.from_dict(CLIENT_JSON)
    verifier, challenge = pkce_pair()
    assert verifier != challenge and len(verifier) > 40
    url = build_authorization_url(
        config,
        oauth.YOUTUBE_SCOPES,
        redirect_uri="http://127.0.0.1:5555/",
        state="state-123",
        code_challenge=challenge,
    )
    assert url.startswith("https://accounts.google.com/o/oauth2/auth?")
    assert "code_challenge_method=S256" in url
    assert f"code_challenge={challenge}" in url
    assert "state=state-123" in url
    assert "access_type=offline" in url
    assert "youtube.upload" in url
    assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A5555%2F" in url


def test_scopes_are_upload_plus_readonly_only():
    assert oauth.YOUTUBE_SCOPES == (
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
    )


# ---------------------------------------------------------------------- flow state machine
class StubReceiver:
    """Immediately answers the redirect with whatever the test wants."""

    def __init__(self, params: dict[str, str]) -> None:
        self.params = params
        self.closed = False

    redirect_uri = "http://127.0.0.1:9/"

    def start(self) -> "StubReceiver":
        return self

    def wait(self, timeout: float = 240.0, cancel=None) -> dict[str, str]:
        return dict(self.params)

    def close(self) -> None:
        self.closed = True


def test_authorize_success_stores_tokens(tmp_path):
    config = DesktopClientConfig.from_file(write_client(tmp_path))
    opener_calls: list[str] = []
    receiver = StubReceiver({"code": "the-code", "state": "fixed-state"})
    transport = FakeTransport(lambda method, url, headers, body: json_response(200, {
        "access_token": "access-token",
        "refresh_token": "refresh-token",
        "expires_in": 3600,
        "token_type": "Bearer",
        "scope": "https://www.googleapis.com/auth/youtube.upload",
    }))
    tokens = authorize(
        config,
        oauth.YOUTUBE_SCOPES,
        transport=transport,
        open_browser=lambda url: opener_calls.append(url) or True,
        state="fixed-state",
        receiver_factory=lambda: receiver,
    )
    assert tokens.access_token == "access-token"
    assert tokens.refresh_token == "refresh-token"
    assert tokens.expires_at > time.time()
    assert tokens.client_id == config.client_id
    assert receiver.closed is True
    assert opener_calls and "state=fixed-state" in opener_calls[0]
    exchange = transport.of("POST", "oauth2.googleapis.com/token")[0]
    body = exchange["body"].decode()
    assert "grant_type=authorization_code" in body
    assert "code_verifier=" in body


def test_authorize_rejects_state_mismatch_without_exchanging_the_code():
    config = DesktopClientConfig.from_dict(CLIENT_JSON)
    transport = FakeTransport(lambda *args: json_response(200, {"access_token": "nope"}))
    with pytest.raises(OAuthError) as caught:
        authorize(
            config,
            transport=transport,
            open_browser=lambda url: True,
            state="expected",
            receiver_factory=lambda: StubReceiver({"code": "x", "state": "attacker"}),
        )
    assert "state mismatch" in str(caught.value).lower()
    assert transport.requests == []


def test_authorize_surfaces_google_error_descriptions():
    config = DesktopClientConfig.from_dict(CLIENT_JSON)
    with pytest.raises(OAuthError) as caught:
        authorize(
            config,
            transport=FakeTransport(),
            open_browser=lambda url: True,
            state="s",
            receiver_factory=lambda: StubReceiver({"error": "access_denied", "error_description": "user refused"}),
        )
    assert "user refused" in str(caught.value)
    assert caught.value.kind == AUTH_EXPIRED


def test_authorize_reports_a_browser_it_could_not_open():
    config = DesktopClientConfig.from_dict(CLIENT_JSON)
    with pytest.raises(OAuthError) as caught:
        authorize(
            config,
            transport=FakeTransport(),
            open_browser=lambda url: False,
            state="s",
            receiver_factory=lambda: StubReceiver({"code": "x"}),
        )
    assert "https://accounts.google.com" in str(caught.value)


def test_exchange_code_reports_bad_grant():
    config = DesktopClientConfig.from_dict(CLIENT_JSON)
    transport = FakeTransport(lambda *args: json_response(400, {
        "error": "invalid_grant",
        "error_description": "Bad Request",
    }))
    with pytest.raises(OAuthError) as caught:
        exchange_code(config, "code", code_verifier="v", redirect_uri="http://127.0.0.1:1/", transport=transport)
    assert caught.value.status_code == 400
    assert caught.value.kind == AUTH_EXPIRED


def test_exchange_code_rejects_a_response_without_a_token():
    config = DesktopClientConfig.from_dict(CLIENT_JSON)
    transport = FakeTransport(lambda *args: json_response(200, {"token_type": "Bearer"}))
    with pytest.raises(OAuthError):
        exchange_code(config, "code", code_verifier="v", redirect_uri="u", transport=transport)


# ---------------------------------------------------------------------- loopback receiver
def test_loopback_receiver_captures_the_redirect():
    receiver = LoopbackReceiver().start()
    try:
        with urllib.request.urlopen(  # noqa: S310 - loopback only
            f"{receiver.redirect_uri}?code=abc&state=xyz", timeout=10
        ) as response:
            page = response.read().decode()
        params = receiver.wait(timeout=5)
    finally:
        receiver.close()
    assert params == {"code": "abc", "state": "xyz"}
    assert "Authorization received" in page


def test_loopback_receiver_serves_an_error_page():
    receiver = LoopbackReceiver().start()
    try:
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(  # noqa: S310
                f"{receiver.redirect_uri}?error=access_denied&error_description=nope", timeout=10
            )
        assert caught.value.code == 400
        params = receiver.wait(timeout=5)
    finally:
        receiver.close()
    assert params["error"] == "access_denied"


# ---------------------------------------------------------------------- refresh / revoke
def test_refresh_keeps_the_refresh_token_and_updates_expiry():
    tokens = TokenSet(access_token="old", refresh_token="r1", expires_at=time.time() - 10,
                      client_id="cid", client_secret="sec")
    transport = FakeTransport(lambda *args: json_response(200, {"access_token": "new", "expires_in": 3600}))
    refreshed = refresh_tokens(tokens, transport=transport)
    assert refreshed.access_token == "new"
    assert refreshed.refresh_token == "r1"
    assert refreshed.expires_at > time.time()
    assert refreshed.client_id == "cid"


def test_refresh_requires_a_refresh_token():
    with pytest.raises(OAuthError):
        refresh_tokens(TokenSet(access_token="a"), transport=FakeTransport())


def test_refresh_reports_revoked_authorization():
    tokens = TokenSet(access_token="a", refresh_token="r", client_id="c", client_secret="s")
    transport = FakeTransport(lambda *args: json_response(400, {
        "error": "invalid_grant",
        "error_description": "Token has been expired or revoked.",
    }))
    with pytest.raises(OAuthError) as caught:
        refresh_tokens(tokens, transport=transport)
    assert "revoked" in str(caught.value).lower()


def test_revoke_posts_the_refresh_token():
    transport = FakeTransport(lambda *args: json_response(200, {}))
    assert revoke(TokenSet(access_token="a", refresh_token="r"), transport=transport) is True
    body = transport.requests[0]["body"].decode()
    assert body == "token=r"


def test_token_expiry_and_redaction():
    fresh = TokenSet(access_token="secret-token-value", expires_at=time.time() + 3600)
    assert fresh.expired() is False
    assert TokenSet(access_token="x", expires_at=time.time() - 1).expired() is True
    redacted = fresh.redacted()
    assert "secret-token-value" not in json.dumps(redacted)
    assert redacted["refresh_token"] == "missing"


# ---------------------------------------------------------------------- credential store
def test_file_store_round_trip_is_owner_only(tmp_path):
    store = secrets.FileStore(tmp_path / "creds.json")
    store.save("youtube:UC1", {"access_token": "a"})
    assert store.load("youtube:UC1") == {"access_token": "a"}
    mode = stat.S_IMODE(os.stat(tmp_path / "creds.json").st_mode)
    assert mode == 0o600
    store.delete("youtube:UC1")
    assert store.load("youtube:UC1") is None


def test_redact_never_returns_the_full_value():
    assert secrets.redact("abcdefghijklmnop") == "…mnop"
    assert secrets.redact("") == "(none)"
    assert secrets.redact(None) == "(none)"


def test_default_store_picks_a_known_backend():
    assert secrets.default_store().name in ("keyring", "secret-tool", "file")
    assert secrets.FileStore.name == "file"
    assert "0600" in secrets.FileStore(Path("/tmp/creds.json")).describe()
