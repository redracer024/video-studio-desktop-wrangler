"""Publishing: provider interface, YouTube integration, queue and persistence.

Only YouTube is registered as a provider: it is the one platform this app talks to with its own
OAuth flow and resumable upload. Other platforms go through :mod:`videostudio.publish.zernio`,
a hosted API that owns the account connections and the per-platform upload — a different model,
so it is exposed as its own client and history table rather than faked as a provider.
"""

from __future__ import annotations

from . import oauth, queue, secrets, settings, store, types, youtube, zernio, zernio_store
from .base import (
    ProviderUnavailable,
    PublishingProvider,
    available_providers,
    provider,
    register,
)
from .queue import PublishQueue, QueueOptions, QueueSnapshot, queue_summary
from .types import (
    CATEGORIES,
    Channel,
    PublishError,
    UploadMetadata,
    UploadOutcome,
    UploadProgress,
)

__all__ = [
    "CATEGORIES",
    "Channel",
    "ProviderUnavailable",
    "PublishError",
    "PublishQueue",
    "PublishingProvider",
    "QueueOptions",
    "QueueSnapshot",
    "UploadMetadata",
    "UploadOutcome",
    "UploadProgress",
    "available_providers",
    "oauth",
    "provider",
    "queue",
    "queue_summary",
    "register",
    "secrets",
    "settings",
    "store",
    "types",
    "youtube",
    "zernio",
    "zernio_store",
]
