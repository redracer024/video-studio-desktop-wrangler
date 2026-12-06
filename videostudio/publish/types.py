"""Provider-neutral publishing vocabulary: metadata, progress, errors and status machine.

Everything here is pure data plus validation, so it can be unit-tested without a network,
a GUI or Google's libraries. Provider modules translate these structures into API payloads.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# YouTube hard limits (https://developers.google.com/youtube/v3/docs/videos#resource).
MAX_TITLE_CHARS = 100
MAX_DESCRIPTION_CHARS = 5000
MAX_TAG_TOTAL_CHARS = 500
MAX_TAGS = 500

#: ``thumbnails.set`` accepts JPEG or PNG up to 2 MB (1280x720 recommended).
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024
THUMBNAIL_SUFFIXES = (".jpg", ".jpeg", ".png")
THUMBNAIL_MIMETYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}

VISIBILITIES = ("private", "unlisted", "public")

#: Category ids accepted by ``videos.insert`` with ``part=snippet``.
CATEGORIES: dict[str, str] = {
    "1": "Film & Animation",
    "2": "Autos & Vehicles",
    "10": "Music",
    "15": "Pets & Animals",
    "17": "Sports",
    "19": "Travel & Events",
    "20": "Gaming",
    "22": "People & Blogs",
    "23": "Comedy",
    "24": "Entertainment",
    "25": "News & Politics",
    "26": "Howto & Style",
    "27": "Education",
    "28": "Science & Technology",
}
DEFAULT_CATEGORY = "22"

#: YouTube Data API quota, checked against developers.google.com/youtube/data/determine_quota_cost
#: and the revision history (2026): ``videos.insert`` is billed in its own “Video Uploads” bucket at
#: 1 unit per call with a default of 100 calls per day, while other endpoints share a 10,000 unit
#: per-day project quota and ``thumbnails.set`` costs 50 units from that shared bucket.
UPLOAD_QUOTA_COST = 1
DEFAULT_DAILY_QUOTA = 10_000
DEFAULT_DAILY_UPLOAD_LIMIT = 100
THUMBNAIL_QUOTA_COST = 50

#: Job lifecycle. Every transition is declared in :data:`TRANSITIONS` so an accidental
#: shortcut (for example pending -> published) fails loudly instead of corrupting history.
STATUSES = (
    "pending",
    "uploading",
    "processing",
    "published",
    "failed",
    "unverified",
    "needs_auth",
    "blocked_quota",
    "canceled",
)

TRANSITIONS: dict[str, tuple[str, ...]] = {
    "pending": ("uploading", "canceled", "failed", "needs_auth", "blocked_quota"),
    "uploading": (
        "processing",
        "published",
        "failed",
        "unverified",
        "needs_auth",
        "blocked_quota",
        "canceled",
    ),
    "processing": ("published", "failed", "unverified", "canceled"),
    "published": (),
    "failed": ("pending", "canceled"),
    "unverified": ("pending", "published", "canceled"),
    "needs_auth": ("pending", "canceled"),
    "blocked_quota": ("pending", "canceled"),
    "canceled": ("pending",),
}

#: A published job is final: uploading the same clip again is a deliberate user action.
TERMINAL_STATUSES = ("published",)

#: Error taxonomies. ``retryable`` drives automatic retries; auth/quota/validation never
#: retry without human action.
TRANSIENT = "transient"
AUTH_EXPIRED = "auth_expired"
QUOTA = "quota"
VALIDATION = "validation"
PERMANENT = "permanent"
CANCELED = "canceled"
SESSION_EXPIRED = "session_expired"
UNCERTAIN = "uncertain"

ERROR_KINDS = (TRANSIENT, AUTH_EXPIRED, QUOTA, VALIDATION, PERMANENT, CANCELED, SESSION_EXPIRED, UNCERTAIN)
RETRYABLE_KINDS = (TRANSIENT,)


class PublishError(Exception):
    """A classified failure. ``retryable`` means "same request may succeed again"."""

    def __init__(
        self,
        message: str,
        kind: str = PERMANENT,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        reason: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.retryable = retryable
        self.status_code = status_code
        self.reason = reason
        self.detail = detail or {}

    def __str__(self) -> str:  # noqa: D105
        return self.message

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "message": self.message, "status": self.status_code, "reason": self.reason}


class UploadCanceled(PublishError):
    def __init__(self, message: str = "Upload canceled") -> None:
        super().__init__(message, CANCELED, retryable=False)


class SessionExpired(PublishError):
    """The resumable session URI is gone; a new session must be created."""

    def __init__(self, message: str = "Resumable upload session expired") -> None:
        super().__init__(message, SESSION_EXPIRED, retryable=False)


def can_transition(current: str, target: str) -> bool:
    if current == target:
        return True
    return target in TRANSITIONS.get(current, ())


@dataclass
class Channel:
    """An authorized publishing destination."""

    channel_id: str
    title: str = ""
    handle: str = ""
    provider: str = "youtube"
    account_id: str = ""
    status: str = "connected"
    detail: str = ""

    @property
    def label(self) -> str:
        name = self.title or self.channel_id
        return f"{name} ({self.channel_id})" if self.title and self.channel_id else name


@dataclass
class UploadMetadata:
    """Everything the user can edit before an upload."""

    title: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    category_id: str = DEFAULT_CATEGORY
    visibility: str = "private"
    made_for_kids: bool = False
    synthetic_disclosure: bool = True
    publish_at: str = ""
    thumbnail_path: str = ""

    # ------------------------------------------------------------------ validation
    def validate(self) -> list[str]:
        problems: list[str] = []
        title = self.title.strip()
        if not title:
            problems.append("Title is required.")
        elif len(title) > MAX_TITLE_CHARS:
            problems.append(f"Title is {len(title)} characters; YouTube allows {MAX_TITLE_CHARS}.")
        if "<" in title or ">" in title:
            problems.append("Title cannot contain angle brackets.")
        if len(self.description) > MAX_DESCRIPTION_CHARS:
            problems.append(
                f"Description is {len(self.description)} characters; YouTube allows {MAX_DESCRIPTION_CHARS}."
            )
        if self.visibility not in VISIBILITIES:
            problems.append(f"Visibility must be one of {', '.join(VISIBILITIES)}.")
        if self.category_id not in CATEGORIES:
            problems.append("Choose a YouTube category.")
        if len(self.tags) > MAX_TAGS:
            problems.append(f"Too many tags ({len(self.tags)}); YouTube allows {MAX_TAGS}.")
        total = len(",".join(self.tags))
        if total > MAX_TAG_TOTAL_CHARS:
            problems.append(f"Tags total {total} characters; YouTube allows {MAX_TAG_TOTAL_CHARS}.")
        for tag in self.tags:
            if "<" in tag or ">" in tag:
                problems.append(f"Tag {tag!r} cannot contain angle brackets.")
                break
        if self.publish_at:
            when = parse_publish_at(self.publish_at)
            if when is None:
                problems.append("Scheduled time must be an ISO-8601 timestamp with a timezone.")
            elif when <= datetime.now(timezone.utc):
                problems.append("Scheduled time must be in the future.")
            if self.visibility != "private":
                # YouTube requires privacyStatus=private while publishAt is set.
                problems.append("YouTube only accepts a scheduled time while the video is private.")
        if self.thumbnail_path:
            problem = thumbnail_problem(self.thumbnail_path)
            if problem:
                problems.append(problem)
        return problems

    def require_valid(self) -> None:
        problems = self.validate()
        if problems:
            raise PublishError(" ".join(problems), VALIDATION, retryable=False)

    # ------------------------------------------------------------------ payloads
    def to_api_body(self) -> dict[str, Any]:
        """Body for ``videos.insert`` (``part=snippet,status``)."""
        snippet: dict[str, Any] = {
            "title": self.title.strip(),
            "description": self.description,
            "categoryId": self.category_id,
        }
        tags = dedupe_tags(self.tags)
        if tags:
            snippet["tags"] = tags
        status: dict[str, Any] = {
            "privacyStatus": self.visibility,
            "selfDeclaredMadeForKids": bool(self.made_for_kids),
        }
        if self.publish_at:
            status["publishAt"] = self.publish_at
        if self.synthetic_disclosure:
            # Only sent when the user asked for it; Google ignores it on older API revisions.
            status["containsSyntheticMedia"] = True
        return {"snippet": snippet, "status": status}

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "description": self.description,
            "tags": list(self.tags),
            "category_id": self.category_id,
            "visibility": self.visibility,
            "made_for_kids": self.made_for_kids,
            "synthetic_disclosure": self.synthetic_disclosure,
            "publish_at": self.publish_at,
            "thumbnail_path": self.thumbnail_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UploadMetadata":
        return cls(
            title=str(data.get("title") or ""),
            description=str(data.get("description") or ""),
            tags=[str(tag) for tag in data.get("tags") or []],
            category_id=str(data.get("category_id") or DEFAULT_CATEGORY),
            visibility=str(data.get("visibility") or "private"),
            made_for_kids=bool(data.get("made_for_kids")),
            synthetic_disclosure=bool(data.get("synthetic_disclosure", True)),
            publish_at=str(data.get("publish_at") or ""),
            thumbnail_path=str(data.get("thumbnail_path") or ""),
        )


def thumbnail_mimetype(path: Path | str) -> str:
    return THUMBNAIL_MIMETYPES.get(Path(path).suffix.lower(), "image/jpeg")


def thumbnail_problem(value: str | Path) -> str:
    """Why ``thumbnails.set`` would reject this file, or "" when it looks acceptable."""
    path = Path(value)
    if not path.is_file():
        return f"Thumbnail file does not exist: {path}"
    if path.suffix.lower() not in THUMBNAIL_SUFFIXES:
        return f"Thumbnail must be a JPEG or PNG image, not {path.suffix or 'a file with no extension'}."
    try:
        size = path.stat().st_size
    except OSError as exc:
        return f"Cannot read the thumbnail: {exc}"
    if size <= 0:
        return f"Thumbnail {path.name} is empty."
    if size > MAX_THUMBNAIL_BYTES:
        return (
            f"Thumbnail is {format_bytes(size)}; YouTube allows at most "
            f"{format_bytes(MAX_THUMBNAIL_BYTES)}."
        )
    return ""


def parse_publish_at(value: str) -> datetime | None:
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(timezone.utc)


@dataclass
class UploadProgress:
    """A snapshot for the UI: percentage, bytes, speed and remaining time."""

    bytes_sent: int = 0
    bytes_total: int = 0
    fraction: float = 0.0
    speed_bps: float = 0.0
    eta_s: float | None = None
    elapsed_s: float = 0.0
    status: str = "uploading"
    attempt: int = 0

    @property
    def percent(self) -> float:
        return round(self.fraction * 100, 1)

    def describe(self) -> str:
        bits = [f"{self.percent:.1f}%", f"{format_bytes(self.bytes_sent)} / {format_bytes(self.bytes_total)}"]
        if self.speed_bps:
            bits.append(f"{format_bytes(int(self.speed_bps))}/s")
        if self.eta_s is not None:
            bits.append(f"{format_duration(self.eta_s)} left")
        if self.attempt > 1:
            bits.append(f"attempt {self.attempt}")
        return " · ".join(bits)


@dataclass
class UploadOutcome:
    """Result of a successful (or reconciled) upload."""

    video_id: str = ""
    url: str = ""
    status: str = "processing"
    response: dict[str, Any] = field(default_factory=dict)
    bytes_sent: int = 0
    #: ``""`` when no thumbnail was requested, ``"set"`` or ``"failed"`` otherwise.
    thumbnail_status: str = ""
    thumbnail_error: str = ""


def format_bytes(value: int | float) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"  # pragma: no cover - unreachable


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


class ProgressTracker:
    """Converts raw byte counts into speed/ETA using a smoothed (EMA) rate."""

    def __init__(self, total_bytes: int, *, clock=None, smoothing: float = 0.35) -> None:
        self.bytes_total = max(0, int(total_bytes))
        self._clock = clock or (lambda: datetime.now(timezone.utc).timestamp())
        self._smoothing = smoothing
        self._started = self._clock()
        self._last_at = self._started
        self._last_bytes = 0
        self._speed = 0.0

    def update(self, bytes_sent: int, status: str = "uploading", attempt: int = 0) -> UploadProgress:
        now = self._clock()
        sent = max(0, int(bytes_sent))
        elapsed = max(1e-6, now - self._last_at)
        if sent > self._last_bytes:
            instant = (sent - self._last_bytes) / elapsed
            self._speed = instant if self._speed <= 0 else (
                self._speed * (1 - self._smoothing) + instant * self._smoothing
            )
            self._last_at = now
            self._last_bytes = sent
        fraction = (sent / self.bytes_total) if self.bytes_total else 0.0
        remaining = max(0, self.bytes_total - sent)
        if self.bytes_total <= 0:
            eta: float | None = None
        elif remaining == 0:
            eta = 0.0
        else:
            eta = (remaining / self._speed) if self._speed > 0 else None
        return UploadProgress(
            bytes_sent=sent,
            bytes_total=self.bytes_total,
            fraction=min(1.0, fraction),
            speed_bps=self._speed,
            eta_s=eta,
            elapsed_s=max(0.0, now - self._started),
            status=status,
            attempt=attempt,
        )


# ---------------------------------------------------------------------- error mapping
_REASON_HINTS: dict[str, tuple[str, bool]] = {
    "quotaExceeded": (QUOTA, False),
    "dailyLimitExceeded": (QUOTA, False),
    "uploadLimitExceeded": (QUOTA, False),
    "youtubeSignupRequired": (AUTH_EXPIRED, False),
    "authError": (AUTH_EXPIRED, False),
    "forbidden": (AUTH_EXPIRED, False),
    "invalid_grant": (AUTH_EXPIRED, False),
    "invalidCredentials": (AUTH_EXPIRED, False),
    "invalidTitle": (VALIDATION, False),
    "invalidDescription": (VALIDATION, False),
    "invalidTags": (VALIDATION, False),
    "invalidCategoryId": (VALIDATION, False),
    "invalidPublishAt": (VALIDATION, False),
    "invalidVideoMetadata": (VALIDATION, False),
    "badRequest": (VALIDATION, False),
    "mediaBodyRequired": (VALIDATION, False),
    "rateLimitExceeded": (TRANSIENT, True),
    "userRateLimitExceeded": (TRANSIENT, True),
    "backendError": (TRANSIENT, True),
    "internalError": (TRANSIENT, True),
    "serviceUnavailable": (TRANSIENT, True),
}

_QUOTA_TEXT = re.compile(r"quota|daily limit|upload limit", re.IGNORECASE)
_AUTH_TEXT = re.compile(r"unauthor|invalid_grant|token.*(expired|revoked)|401", re.IGNORECASE)
_VALIDATION_TEXT = re.compile(r"invalid|required|too long|malformed", re.IGNORECASE)


def classify_http_error(status: int, body: Any = None, *, context: str = "") -> PublishError:
    """Map an HTTP status + Google error payload onto a :class:`PublishError`.

    ``body`` may be a dict, bytes or str; Google nests ``error.errors[].reason``.
    """
    payload = _as_dict(body)
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    reasons = [str(item.get("reason", "")) for item in (error.get("errors") or []) if isinstance(item, dict)]
    message = str(error.get("message") or payload.get("error_description") or payload.get("message") or "").strip()
    text = " ".join(filter(None, [context, message, " ".join(reasons)]))
    if status in (401,) or "invalid_grant" in reasons:
        return PublishError(
            message or "Authorization expired; reconnect the YouTube account.",
            AUTH_EXPIRED,
            status_code=status,
            reason=reasons[0] if reasons else "",
        )
    for reason in reasons:
        kind, retryable = _REASON_HINTS.get(reason, ("", False))
        if kind:
            return PublishError(
                message or f"YouTube rejected the upload ({reason}).",
                kind,
                retryable=retryable,
                status_code=status,
                reason=reason,
            )
    if status == 403 and _QUOTA_TEXT.search(text):
        return PublishError(
            message or "YouTube daily upload quota is exhausted.", QUOTA, status_code=status
        )
    if status == 403 and _AUTH_TEXT.search(text):
        return PublishError(message or "Not authorized to upload.", AUTH_EXPIRED, status_code=status)
    if status in (408, 429) or status >= 500:
        return PublishError(
            message or f"YouTube was unavailable (HTTP {status}); retrying.",
            TRANSIENT,
            retryable=True,
            status_code=status,
        )
    if status >= 400:
        kind = VALIDATION if (400 <= status < 500 and _VALIDATION_TEXT.search(text)) else PERMANENT
        return PublishError(message or f"YouTube rejected the request (HTTP {status}).", kind, status_code=status)
    return PublishError(message or f"Unexpected response (HTTP {status}).", PERMANENT, status_code=status)


def _as_dict(body: Any) -> dict[str, Any]:
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        text = body.decode("utf-8", "replace")
        try:
            import json

            loaded = json.loads(text or "{}")
            return loaded if isinstance(loaded, dict) else {}
        except Exception:  # noqa: BLE001 - best-effort parsing of an error body
            return {"message": text.strip()[:500]} if text.strip() else {}
    if isinstance(body, str) and body.strip().startswith("{"):
        import json

        try:
            loaded = json.loads(body)
            return loaded if isinstance(loaded, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def backoff_delay(attempt: int, *, base: float = 1.0, cap: float = 32.0) -> float:
    """Bounded exponential backoff: 1, 2, 4, 8, 16, 32, 32 …

    Jitter is applied by the caller so tests can assert exact, deterministic delays.
    """
    if attempt < 1:
        return 0.0
    return min(cap, base * (2 ** (attempt - 1)))


def dedupe_tags(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        tag = " ".join(str(value).split())
        key = tag.casefold()
        if tag and key not in seen:
            seen.add(key)
            out.append(tag)
    return out
