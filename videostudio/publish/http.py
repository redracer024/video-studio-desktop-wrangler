"""Minimal HTTP transport used by the publishing providers.

The transport is an injection seam: production code uses :class:`UrllibTransport`, and tests
substitute a fake so the OAuth and resumable-upload state machines can be exercised without a
network. ``urllib`` is used deliberately — the uploads themselves must not depend on a third
party HTTP stack being installed.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol


class TransportError(RuntimeError):
    """Raised for connection-level failures (DNS, TLS, timeouts)."""


@dataclass
class HttpResponse:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    url: str = ""

    def json(self) -> Any:
        if not self.body:
            return {}
        try:
            return json.loads(self.body.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return {}

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def header(self, name: str) -> str:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return ""


class Transport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 120.0,
    ) -> HttpResponse: ...


class UrllibTransport:
    """``urllib`` transport that returns error responses instead of raising them."""

    name = "urllib"

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 120.0,
    ) -> HttpResponse:
        request = urllib.request.Request(url, data=body, method=method.upper())
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https endpoints only
                payload = response.read()
                return HttpResponse(
                    status=int(response.status),
                    body=payload,
                    headers=dict(response.headers.items()),
                    url=response.geturl(),
                )
        except urllib.error.HTTPError as exc:  # 4xx/5xx still carry a body we must classify
            payload = b""
            try:
                payload = exc.read()
            except Exception:  # noqa: BLE001 - best effort
                payload = b""
            return HttpResponse(
                status=int(exc.code),
                body=payload,
                headers=dict(exc.headers.items()) if exc.headers else {},
                url=url,
            )
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            raise TransportError(f"{method} {url} failed: {exc}") from exc


_TRANSPORT: Transport | None = None


def default_transport() -> Transport:
    global _TRANSPORT
    if _TRANSPORT is None:
        _TRANSPORT = UrllibTransport()
    return _TRANSPORT


def set_transport(replacement: Transport | None) -> None:
    """Test hook: install a fake transport for every provider call."""
    global _TRANSPORT
    _TRANSPORT = replacement
