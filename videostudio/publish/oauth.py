"""Google OAuth 2.0 for desktop apps: loopback redirect + PKCE + refresh.

Implements the flow described in Google's "OAuth 2.0 for Mobile & Desktop Apps" guide:

* the client is an *installed application* client (``installed`` key in the downloaded JSON);
* authorization happens in the user's browser, redirecting back to a loopback listener on
  ``127.0.0.1`` on an ephemeral port;
* PKCE (``S256``) protects the code exchange and a random ``state`` protects the redirect;
* ``access_type=offline`` + ``prompt=consent`` yield a refresh token, so the app can keep a
  connection alive without asking the user to sign in again.

Only :mod:`urllib` is used, so the flow works before any optional dependency is installed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

from .http import HttpResponse, Transport, default_transport
from .types import AUTH_EXPIRED, CANCELED, PublishError, VALIDATION

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"

#: Uploading plus read-only channel/status inspection. Nothing else is requested.
YOUTUBE_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)

_SUCCESS_HTML = """<!doctype html><html><head><meta charset="utf-8">
<title>Video Studio connected</title>
<style>body{font-family:system-ui,sans-serif;background:#11131a;color:#e6e9f2;display:grid;
place-items:center;height:100vh;margin:0}div{text-align:center}h1{font-size:20px}
p{color:#98a0b8}</style></head><body><div><h1>Authorization received</h1>
<p>You can close this window and return to Video Studio.</p></div></body></html>"""

_ERROR_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Video Studio</title>
<style>body{font-family:system-ui,sans-serif;background:#11131a;color:#e6e9f2;display:grid;
place-items:center;height:100vh;margin:0}div{text-align:center}h1{font-size:20px;color:#f2777a}
p{color:#98a0b8}</style></head><body><div><h1>Authorization failed</h1>
<p>%(message)s</p><p>Return to Video Studio for details.</p></div></body></html>"""


class OAuthError(PublishError):
    def __init__(self, message: str, kind: str = AUTH_EXPIRED, **kwargs: Any) -> None:
        super().__init__(message, kind, **kwargs)


class ClientConfigError(OAuthError):
    def __init__(self, message: str) -> None:
        super().__init__(message, VALIDATION)


@dataclass
class DesktopClientConfig:
    """The downloaded OAuth client JSON for an *installed* application."""

    client_id: str
    client_secret: str = ""
    project_id: str = ""
    auth_uri: str = AUTH_ENDPOINT
    token_uri: str = TOKEN_ENDPOINT
    redirect_uris: list[str] = field(default_factory=list)
    source_path: str = ""

    @classmethod
    def from_file(cls, path: Path | str) -> "DesktopClientConfig":
        target = Path(path).expanduser()
        if not target.is_file():
            raise ClientConfigError(f"No client secret file at {target}.")
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ClientConfigError(f"{target.name} is not valid JSON: {exc}") from exc
        return cls.from_dict(data, source_path=str(target))

    @classmethod
    def from_dict(cls, data: dict[str, Any], source_path: str = "") -> "DesktopClientConfig":
        block = data.get("installed")
        if not isinstance(block, dict):
            if isinstance(data.get("web"), dict):
                raise ClientConfigError(
                    "This is a Web-application client. In Google Cloud create an OAuth client of "
                    "type 'Desktop app' and download that JSON instead."
                )
            raise ClientConfigError("Missing the 'installed' section; download a Desktop-app client JSON.")
        client_id = str(block.get("client_id") or "").strip()
        if not client_id:
            raise ClientConfigError("The client JSON has no client_id.")
        if not client_id.endswith(".apps.googleusercontent.com"):
            raise ClientConfigError(f"{client_id!r} does not look like a Google OAuth client id.")
        return cls(
            client_id=client_id,
            client_secret=str(block.get("client_secret") or ""),
            project_id=str(block.get("project_id") or ""),
            auth_uri=str(block.get("auth_uri") or AUTH_ENDPOINT),
            token_uri=str(block.get("token_uri") or TOKEN_ENDPOINT),
            redirect_uris=[str(uri) for uri in block.get("redirect_uris") or []],
            source_path=source_path,
        )

    def describe(self) -> str:
        suffix = self.client_id.split("-")[0]
        return f"client …{suffix} ({self.project_id or 'no project id'})"


@dataclass
class TokenSet:
    access_token: str = ""
    refresh_token: str = ""
    expires_at: float = 0.0
    scopes: list[str] = field(default_factory=list)
    token_type: str = "Bearer"
    client_id: str = ""
    client_secret: str = ""
    token_uri: str = TOKEN_ENDPOINT

    def expired(self, leeway: float = 120.0) -> bool:
        if not self.expires_at:
            return False
        return time.time() >= (self.expires_at - leeway)

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "scopes": list(self.scopes),
            "token_type": self.token_type,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "token_uri": self.token_uri,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TokenSet":
        return cls(
            access_token=str(data.get("access_token") or ""),
            refresh_token=str(data.get("refresh_token") or ""),
            expires_at=float(data.get("expires_at") or 0.0),
            scopes=[str(scope) for scope in data.get("scopes") or []],
            token_type=str(data.get("token_type") or "Bearer"),
            client_id=str(data.get("client_id") or ""),
            client_secret=str(data.get("client_secret") or ""),
            token_uri=str(data.get("token_uri") or TOKEN_ENDPOINT),
        )

    def redacted(self) -> dict[str, Any]:
        """Safe for diagnostics and log lines: no secret material."""
        from .secrets import redact

        return {
            "access_token": redact(self.access_token),
            "refresh_token": "present" if self.refresh_token else "missing",
            "expires_in_s": max(0, int(self.expires_at - time.time())) if self.expires_at else None,
            "scopes": list(self.scopes),
            "client_id": self.client_id,
            "token_uri": self.token_uri,
        }


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorization_url(
    config: DesktopClientConfig,
    scopes: tuple[str, ...] | list[str],
    *,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    access_type: str = "offline",
    prompt: str = "consent select_account",
    login_hint: str = "",
) -> str:
    params = {
        "client_id": config.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": access_type,
        "prompt": prompt,
        "include_granted_scopes": "true",
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{config.auth_uri}?{urllib.parse.urlencode(params)}"


class LoopbackReceiver:
    """A one-shot HTTP listener on 127.0.0.1 that captures the OAuth redirect."""

    def __init__(self, path: str = "/") -> None:
        self.path = path
        self.result: dict[str, str] = {}
        self._ready = threading.Event()
        self._done = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path not in (outer.path, "", "/"):
                    self.send_response(404)
                    self.end_headers()
                    return
                outer.result = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items()}
                ok = "code" in outer.result and "error" not in outer.result
                page = _SUCCESS_HTML if ok else _ERROR_HTML % {
                    "message": outer.result.get("error_description") or outer.result.get("error") or "Unknown error"
                }
                payload = page.encode("utf-8")
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass
                outer._done.set()

            def log_message(self, *_args: Any) -> None:  # silence the default stderr logger
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._server.timeout = 1.0
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._serve, name="oauth-loopback", daemon=True)

    def _serve(self) -> None:
        self._ready.set()
        while not self._done.is_set():
            self._server.handle_request()
        self._server.server_close()

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}{self.path}"

    def start(self) -> "LoopbackReceiver":
        self._thread.start()
        self._ready.wait(timeout=5)
        return self

    def wait(
        self,
        timeout: float = 240.0,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, str]:
        """Block until the browser hits the loopback redirect, the timeout, or ``cancel``."""
        deadline = time.monotonic() + max(0.0, timeout)
        while not self._done.wait(timeout=0.2):
            if cancel is not None and cancel():
                raise OAuthError("Authorization canceled.", CANCELED)
            if time.monotonic() >= deadline:
                raise OAuthError("Timed out waiting for Google authorization in the browser.", AUTH_EXPIRED)
        return dict(self.result)

    def close(self) -> None:
        self._done.set()
        try:
            self._server.handle_request()  # unblock the loop
        except Exception:  # noqa: BLE001 - shutting down
            pass
        try:
            self._server.server_close()
        except Exception:  # noqa: BLE001
            pass


def exchange_code(
    config: DesktopClientConfig,
    code: str,
    *,
    code_verifier: str,
    redirect_uri: str,
    transport: Transport | None = None,
) -> TokenSet:
    body = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    ).encode("ascii")
    response = (transport or default_transport()).request(
        "POST",
        config.token_uri,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        body=body,
    )
    return _token_from_response(response, config.client_id, config.client_secret, config.token_uri)


def refresh_tokens(tokens: TokenSet, *, transport: Transport | None = None) -> TokenSet:
    """Exchange the refresh token for a fresh access token, preserving the refresh token."""
    if not tokens.refresh_token:
        raise OAuthError("No refresh token stored; reconnect the account.", AUTH_EXPIRED)
    body = urllib.parse.urlencode(
        {
            "client_id": tokens.client_id,
            "client_secret": tokens.client_secret,
            "refresh_token": tokens.refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("ascii")
    response = (transport or default_transport()).request(
        "POST",
        tokens.token_uri,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        body=body,
    )
    refreshed = _token_from_response(response, tokens.client_id, tokens.client_secret, tokens.token_uri)
    if not refreshed.refresh_token:
        refreshed.refresh_token = tokens.refresh_token
    if not refreshed.scopes:
        refreshed.scopes = list(tokens.scopes)
    return refreshed


def revoke(tokens: TokenSet, *, transport: Transport | None = None) -> bool:
    """Best-effort revocation; Google returns 200 even for unknown tokens."""
    token = tokens.refresh_token or tokens.access_token
    if not token:
        return False
    response = (transport or default_transport()).request(
        "POST",
        REVOKE_ENDPOINT,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=urllib.parse.urlencode({"token": token}).encode("ascii"),
    )
    return response.status == 200


def authorize(
    config: DesktopClientConfig,
    scopes: tuple[str, ...] | list[str] = YOUTUBE_SCOPES,
    *,
    transport: Transport | None = None,
    open_browser: Callable[[str], bool] = webbrowser.open,
    timeout: float = 240.0,
    login_hint: str = "",
    state: str | None = None,
    code_verifier: str | None = None,
    receiver_factory: Callable[[], LoopbackReceiver] = LoopbackReceiver,
    cancel: Callable[[], bool] | None = None,
) -> TokenSet:
    """Run the full installed-app flow and return a token set.

    ``state`` and ``code_verifier`` are injectable so the state machine can be tested
    deterministically; in production they are freshly generated for every attempt.
    """
    verifier = code_verifier or pkce_pair()[0]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    expected_state = state or secrets.token_urlsafe(32)
    receiver = receiver_factory().start()
    try:
        url = build_authorization_url(
            config,
            scopes,
            redirect_uri=receiver.redirect_uri,
            state=expected_state,
            code_challenge=challenge,
            login_hint=login_hint,
        )
        if not open_browser(url):
            raise OAuthError(
                "Could not open a browser. Open this URL manually to authorize:\n" + url, AUTH_EXPIRED
            )
        params = receiver.wait(timeout=timeout, cancel=cancel)
    finally:
        receiver.close()

    if params.get("error"):
        description = params.get("error_description") or params["error"]
        raise OAuthError(f"Google authorization failed: {description}", AUTH_EXPIRED)
    returned_state = params.get("state", "")
    if not hmac.compare_digest(returned_state, expected_state):
        raise OAuthError("Authorization state mismatch; the redirect did not belong to this request.", AUTH_EXPIRED)
    code = params.get("code", "")
    if not code:
        raise OAuthError("Google did not return an authorization code.", AUTH_EXPIRED)
    tokens = exchange_code(
        config,
        code,
        code_verifier=verifier,
        redirect_uri=receiver.redirect_uri,
        transport=transport,
    )
    tokens.scopes = list(scopes)
    return tokens


def _token_from_response(
    response: HttpResponse,
    client_id: str,
    client_secret: str,
    token_uri: str,
) -> TokenSet:
    payload = response.json()
    if response.status != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("error_description") or payload.get("error") or "")
        kind = AUTH_EXPIRED if response.status in (400, 401) else VALIDATION
        raise OAuthError(
            f"Google token exchange failed (HTTP {response.status}){': ' + message if message else ''}",
            kind,
            status_code=response.status,
        )
    expires_in = payload.get("expires_in")
    try:
        expires_at = time.time() + float(expires_in)
    except (TypeError, ValueError):
        expires_at = 0.0
    scopes = payload.get("scope")
    scope_list = scopes.split() if isinstance(scopes, str) else [str(s) for s in scopes or []]
    return TokenSet(
        access_token=str(payload["access_token"]),
        refresh_token=str(payload.get("refresh_token") or ""),
        expires_at=expires_at,
        scopes=scope_list,
        token_type=str(payload.get("token_type") or "Bearer"),
        client_id=client_id,
        client_secret=client_secret,
        token_uri=token_uri,
    )
