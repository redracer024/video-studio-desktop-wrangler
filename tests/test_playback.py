"""Remote playback resolution: never build a media URL from an API host."""

from __future__ import annotations

from urllib.error import HTTPError, URLError

import pytest

from videostudio import playback, r2

PUBLIC = "https://pub-61a6f2a3fc254836a9d34227d4473a6c.r2.dev"
API = "https://api.cloudflare.com/client/v4"
ENDPOINT = "https://0123456789abcdef.r2.cloudflarestorage.com"


@pytest.mark.parametrize("base", [API, API + "/accounts/x/r2/buckets/b", ENDPOINT])
def test_api_and_s3_hosts_are_never_treated_as_media_bases(base: str) -> None:
    assert playback.public_base_problem(base)
    assert playback.normalise_public_base(base) == ""


def test_public_delivery_base_is_accepted() -> None:
    assert playback.public_base_problem(PUBLIC) == ""
    assert playback.normalise_public_base(PUBLIC + "/") == PUBLIC
    assert r2.is_api_host(PUBLIC) is False
    assert r2.is_api_host(API) is True


def test_resolve_uses_a_valid_public_base_without_signing() -> None:
    settings = r2.R2Settings(bucket="bodysignal-media", public_base=PUBLIC)
    source = playback.resolve_playback_source(settings, "video/handbooks/a b.mp4")
    assert source.kind == "public"
    assert source.url == f"{PUBLIC}/video/handbooks/a%20b.mp4"
    assert "presigned" not in source.label


class _Signer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def presigned_get_url(self, key: str, *, expires_s: int = 900) -> str:
        self.calls.append((key, expires_s))
        return f"{ENDPOINT}/bodysignal-media/{key}?X-Amz-Signature=secret&X-Amz-Expires={expires_s}"


def test_resolve_presigns_a_private_object_when_the_base_is_an_api_host() -> None:
    settings = r2.R2Settings(bucket="bodysignal-media", public_base=API)
    signer = _Signer()
    source = playback.resolve_playback_source(settings, "/video/handbooks/x.mp4", client=signer)
    assert signer.calls and signer.calls[0][0] == "video/handbooks/x.mp4"
    assert source.kind == "presigned"
    assert "X-Amz-Signature" in source.url
    assert "secret" not in source.safe_url, "signature material must not be displayed"
    assert source.safe_url.endswith("x.mp4?…")


def test_resolve_reports_missing_credentials_instead_of_a_broken_url(monkeypatch) -> None:
    settings = r2.R2Settings(bucket="bodysignal-media", public_base=API)

    def explode(self, key: str, *, expires_s: int = 900) -> str:
        raise RuntimeError("R2 credentials are missing")

    monkeypatch.setattr(r2.R2Client, "presigned_get_url", explode)
    with pytest.raises(playback.PlaybackError) as excinfo:
        playback.resolve_playback_source(settings, "video/handbooks/x.mp4")
    assert excinfo.value.kind == "no-credentials"
    assert "private bucket" in excinfo.value.message
    assert "credentials" in playback.failure_advice(excinfo.value.kind)


class _Response:
    def __init__(self, status: int = 206, content_type: str = "video/mp4") -> None:
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.closed = False

    def read(self, _size: int = -1) -> bytes:
        return b"\x00\x00"

    def close(self) -> None:
        self.closed = True


def test_probe_accepts_a_video_range_response() -> None:
    result = playback.probe_url("https://example.test/a.mp4", opener=lambda *_a, **_k: _Response())
    assert result.ok and result.status == 206


def test_probe_distinguishes_missing_denied_invalid_and_network() -> None:
    def failing(code: int):
        def opener(request, timeout=0):
            raise HTTPError(request.full_url, code, "nope", {}, None)

        return opener

    missing = playback.probe_url("https://example.test/a.mp4", opener=failing(404))
    denied = playback.probe_url("https://example.test/a.mp4", opener=failing(403))
    bad = playback.probe_url("https://example.test/a.mp4", opener=failing(400))
    assert missing.kind == "missing" and "no longer exists" in missing.message
    assert denied.kind == "access-denied" and "private" in denied.message
    assert bad.kind == "invalid-url"

    def offline(request, timeout=0):
        raise URLError("Name or service not known")

    network = playback.probe_url("https://example.test/a.mp4", opener=offline)
    assert network.kind == "network" and "Could not reach" in network.message


def test_probe_rejects_a_text_response_as_not_a_media_url() -> None:
    result = playback.probe_url(
        "https://api.cloudflare.com/client/v4/x",
        opener=lambda *_a, **_k: _Response(200, "application/json"),
    )
    assert not result.ok
    assert result.kind == "invalid-url"


def test_probe_rejects_unsupported_content_types() -> None:
    result = playback.probe_url(
        "https://example.test/a.bin",
        opener=lambda *_a, **_k: _Response(200, "image/png"),
    )
    assert result.kind == "unsupported"


def test_probe_rejects_a_non_http_url_without_touching_the_network() -> None:
    result = playback.probe_url("video/handbooks/x.mp4")
    assert result.kind == "invalid-url"
    assert not result.ok
