"""The publishing-provider seam.

A provider owns exactly one destination platform: it authorizes an account, stores tokens
through the credential store, uploads a rendered file and reports remote status. YouTube is
the only registered provider today; the interface exists so TikTok, Instagram or Facebook can
be added without touching the queue, the database or the UI. Unimplemented platforms are
deliberately *not* registered — nothing here pretends to work.
"""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from .types import Channel, PublishError, UploadMetadata, UploadOutcome


class ProviderUnavailable(PublishError):
    def __init__(self, slug: str) -> None:
        super().__init__(
            f"No publishing provider is registered for {slug!r}. Only {', '.join(available_providers())} is available.",
        )


class PublishingProvider(ABC):
    """One destination platform."""

    slug: str = ""
    display_name: str = ""
    scopes: tuple[str, ...] = ()
    #: Whether the platform accepts a custom cover image for an upload.
    supports_thumbnails: bool = False

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------ accounts
    @abstractmethod
    def connect(self, client_config_path: Path | str, **kwargs: Any) -> Channel:
        """Run the authorization flow and store credentials for the chosen channel."""

    @abstractmethod
    def accounts(self) -> list[Channel]:
        """Every stored account, including ones whose credentials went stale."""

    @abstractmethod
    def disconnect(self, account_id: str, *, revoke_remote: bool = True) -> None: ...

    @abstractmethod
    def test_connection(self, account_id: str) -> Channel:
        """Round-trip a cheap API call and report the account status."""

    # ------------------------------------------------------------------ uploads
    @abstractmethod
    def upload(
        self,
        job: dict[str, Any] | sqlite3.Row,
        *,
        metadata: UploadMetadata | None = None,
        chunk_size: int | None = None,
        on_progress: Callable[[Any], None] | None = None,
        on_session: Callable[[str, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> UploadOutcome: ...

    @abstractmethod
    def video_status(self, account_id: str, video_id: str) -> dict[str, Any]: ...

    # ------------------------------------------------------------------ helpers
    def watch_url(self, video_id: str) -> str:
        return f"https://youtu.be/{video_id}" if video_id else ""

    def studio_url(self, video_id: str) -> str:
        return f"https://studio.youtube.com/video/{video_id}/edit" if video_id else ""

    def describe(self) -> str:
        return f"{self.display_name or self.slug} ({', '.join(self.scopes) or 'no scopes'})"


_FACTORIES: dict[str, Callable[[sqlite3.Connection], PublishingProvider]] = {}


def register(slug: str, factory: Callable[[sqlite3.Connection], PublishingProvider]) -> None:
    _FACTORIES[slug] = factory


def available_providers() -> list[str]:
    return sorted(_FACTORIES)


def provider(conn: sqlite3.Connection, slug: str = "youtube") -> PublishingProvider:
    factory = _FACTORIES.get(slug)
    if factory is None:
        raise ProviderUnavailable(slug)
    return factory(conn)


def _register_builtin() -> None:
    from .youtube import YouTubeProvider

    register(YouTubeProvider.slug, YouTubeProvider)


_register_builtin()
