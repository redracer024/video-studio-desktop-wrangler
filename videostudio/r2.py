"""Cloudflare R2 storage integration for Video Studio.

Uses Cloudflare's S3-compatible API (via boto3, imported lazily so the app still
runs without it) to browse, upload to and download from the ``bodysignal-media``
bucket — in particular the ``video/handbooks/`` prefix that feeds the BodySignal
website's Brutal / Recovery handbook chapters.

Filename convention (see BodySignal ``src/lib/media/handbookVideoSync.ts``)::

    [generation-metadata__]pattern-slug-{b|r}{chapter}[-v{version}].mp4

``b`` = Brutal handbook, ``r`` = Recovery handbook. The ``batch4__prompt-090__``
prefix is generation metadata, never a chapter number, and Brutal and Recovery
clips must never be interchanged.

Everything remote is read-only unless the user explicitly starts an upload, and
uploads never delete, rename or re-encode the originals on either side.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import db
from .publish import secrets

R2_SECRET_KEY = "r2:default"

DEFAULT_BUCKET = "bodysignal-media"
DEFAULT_PREFIX = "video/handbooks/"
DEFAULT_PUBLIC_BASE = "https://pub-61a6f2a3fc254836a9d34227d4473a6c.r2.dev"

# ``slug-b04-v01.mp4`` / ``slug-r12.mp4``, optionally prefixed with generation
# metadata such as ``batch4__prompt-090__``. The slug itself may contain ``-b``
# (``boundary-less-one-b01``), so the mode+chapter anchor is the *last* one.
HANDBOOK_NAME_RE = re.compile(
    r"^(?:.*__)?(?P<slug>[a-z0-9][a-z0-9-]*)?-?(?P<mode>[br])(?P<chapter>\d{1,3})"
    r"(?:-p\d+[a-z]?)?(?:-v(?P<version>\d+))?\.mp4$",
    re.IGNORECASE,
)

# Container formats the studio can play back locally. Only ``.mp4`` carries the handbook
# filename convention today; anything else is inventoried honestly as unrecognised.
VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm", ".m4v")

R2_TRANSFER_STATES = ("pending", "running", "done", "failed", "canceled")
R2_LINK_STATES = ("local-only", "uploading", "uploaded", "failed")
WEBSITE_STATES = ("unlinked", "linked", "published", "unpublished")
REVIEW_OK_STATES = ("approved",)


@dataclass(frozen=True)
class HandbookRef:
    """Verified destination of one handbook clip."""

    pattern_slug: str
    handbook: str  # "brutal" | "recovery"
    chapter: int
    version: int | None


@dataclass(frozen=True)
class R2Object:
    key: str
    size_bytes: int = 0
    etag: str = ""
    last_modified: str = ""
    ref: HandbookRef | None = None


@dataclass
class R2Settings:
    account_id: str = ""
    access_key_id: str = ""
    bucket: str = DEFAULT_BUCKET
    endpoint_url: str = ""
    public_base: str = DEFAULT_PUBLIC_BASE
    concurrency: int = 4
    multipart_threshold_mb: int = 64
    backend_url: str = ""
    backend_token_key: str = "bodysignal-backend"

    @property
    def resolved_endpoint(self) -> str:
        if self.endpoint_url.strip():
            return self.endpoint_url.strip().rstrip("/")
        if self.account_id.strip():
            return f"https://{self.account_id.strip()}.r2.cloudflarestorage.com"
        return ""


def parse_handbook_filename(filename: str) -> HandbookRef | None:
    """Extract the handbook destination from an R2 object filename.

    Returns ``None`` for anything that does not unambiguously carry a
    ``{slug}-{b|r}{chapter}[-v{version}]`` trailer — those objects are reported
    as unmatched, never guessed.
    """
    name = Path(filename).name
    match = HANDBOOK_NAME_RE.match(name)
    if not match:
        return None
    slug = (match.group("slug") or "").strip("-").lower()
    if not slug:
        return None
    try:
        chapter = int(match.group("chapter"))
    except (TypeError, ValueError):
        return None
    if chapter < 1:
        return None
    version_text = match.group("version")
    return HandbookRef(
        pattern_slug=slug,
        handbook="brutal" if match.group("mode").lower() == "b" else "recovery",
        chapter=chapter,
        version=int(version_text) if version_text else None,
    )


def canonical_key(ref: HandbookRef, *, version: int | None = None, prefix: str = DEFAULT_PREFIX) -> str:
    """Destination key for uploading a verified handbook clip.

    ``prefix`` is the project's R2 prefix (e.g. ``video/handbooks/`` for BodySignal,
    ``video/comedy/`` for a comedy project); it namespaces keys so projects never collide.
    """
    mode = "b" if ref.handbook == "brutal" else "r"
    ver = version if version is not None else (ref.version or 1)
    clean = (prefix or DEFAULT_PREFIX).strip() or DEFAULT_PREFIX
    if not clean.endswith("/"):
        clean += "/"
    return f"{clean}{ref.pattern_slug}/{ref.pattern_slug}-{mode}{ref.chapter:02d}-v{ver:02d}.mp4"


def public_url(public_base: str, key: str) -> str:
    from urllib.parse import quote

    return f"{public_base.rstrip('/')}/{quote(key, safe='/')}"


def is_api_host(url_or_host: str) -> bool:
    """True for Cloudflare's management/S3 endpoints, which never serve media.

    ``api.cloudflare.com`` answers the REST API and the ``*.r2.cloudflarestorage.com`` host is the
    authenticated S3 endpoint; both reject a plain browser GET, which is exactly why a preview
    built on top of them fails with “Could not open file”.
    """
    from urllib.parse import urlparse

    text = (url_or_host or "").strip()
    if not text:
        return False
    host = urlparse(text).hostname if "://" in text else text
    host = (host or "").lower()
    if not host:
        return False
    return (
        host == "api.cloudflare.com"
        or host == "dash.cloudflare.com"
        or host.endswith(".r2.cloudflarestorage.com")
        or host.endswith(".cloudflare.com") and host.startswith("api.")
    )


# ------------------------------------------------------------------ listing / navigation
@dataclass
class ObjectListing:
    """One prefix listing, with enough metadata to be honest about its scope.

    ``partial`` is true when the listing stopped early (an error after some pages, or an explicit
    page cap). Callers must never present a partial or prefix-limited listing as the complete
    bucket inventory.
    """

    bucket: str = ""
    prefix: str = ""
    objects: list[dict[str, Any]] = field(default_factory=list)
    common_prefixes: list[str] = field(default_factory=list)
    pages: int = 0
    truncated: bool = False
    error: str = ""

    @property
    def partial(self) -> bool:
        return bool(self.error) or self.truncated

    @property
    def total_bytes(self) -> int:
        return sum(int(obj.get("Size") or 0) for obj in self.objects)


@dataclass
class PrefixStat:
    """Counts under one prefix, built from a scan of its objects."""

    prefix: str
    direct_objects: int = 0
    direct_bytes: int = 0
    descendant_objects: int = 0
    descendant_bytes: int = 0
    children: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        clean = self.prefix.rstrip("/")
        return clean.rsplit("/", 1)[-1] if clean else "(bucket root)"


@dataclass
class BucketScan:
    """A recursive scan of one prefix: the inventory the tree and search work from."""

    bucket: str = ""
    root_prefix: str = ""
    objects: list[dict[str, Any]] = field(default_factory=list)
    pages: int = 0
    truncated: bool = False
    error: str = ""

    @property
    def partial(self) -> bool:
        return bool(self.error) or self.truncated

    @property
    def total_bytes(self) -> int:
        return sum(int(obj.get("Size") or 0) for obj in self.objects)


def _normalise_prefix(prefix: str) -> str:
    clean = (prefix or "").strip()
    if clean and not clean.endswith("/"):
        clean += "/"
    return clean


def build_prefix_tree(objects: Iterable[dict[str, Any]], *, root: str = "") -> dict[str, PrefixStat]:
    """Group flat keys into prefixes, computing direct and recursive counts.

    Every ancestor of every key is present, so an empty-looking folder only appears when it really
    holds no object (S3 has no empty folders). Keys outside ``root`` are ignored, which keeps a
    scoped scan from claiming objects it never listed.
    """
    root = _normalise_prefix(root)
    tree: dict[str, PrefixStat] = {root: PrefixStat(prefix=root)}
    for obj in objects:
        key = str(obj.get("Key") or "")
        if not key or (root and not key.startswith(root)):
            continue
        size = int(obj.get("Size") or 0)
        relative = key[len(root):] if root else key
        parts = [part for part in relative.split("/") if part or not root]
        if len(parts) <= 1:
            node = tree.setdefault(root, PrefixStat(prefix=root))
            node.direct_objects += 1
            node.direct_bytes += size
            node.descendant_objects += 1
            node.descendant_bytes += size
            continue
        parent = root
        for part in parts[:-1]:
            child = f"{parent}{part}/"
            node = tree.setdefault(child, PrefixStat(prefix=child))
            node.descendant_objects += 1
            node.descendant_bytes += size
            if child not in tree[parent].children:
                tree[parent].children.append(child)
            parent = child
        node = tree.setdefault(parent, PrefixStat(prefix=parent))
        node.direct_objects += 1
        node.direct_bytes += size
    if root:
        # A scoped scan must not invent ancestors above its root (listing
        # ``video/handbooks/`` says nothing about ``video/`` as a whole).
        tree = {prefix: node for prefix, node in tree.items() if prefix == root or prefix.startswith(root)}
        for node in tree.values():
            node.children = [child for child in node.children if child in tree]
    for node in tree.values():
        node.children.sort()
    return tree


# ------------------------------------------------------------------ playback URLs
@dataclass(frozen=True)
class PlaybackSource:
    """How one remote object can be played back right now."""

    url: str
    kind: str  # "public" | "presigned"
    expires_s: int = 0
    key: str = ""
    warning: str = ""

    @property
    def label(self) -> str:
        if self.kind == "presigned":
            minutes = max(1, int(self.expires_s // 60))
            return f"presigned GET (private bucket, valid {minutes} min)"
        return "public delivery domain"


# ------------------------------------------------------------------ settings

_SETTING_KEYS = ("account_id", "bucket", "endpoint_url", "public_base", "concurrency",
                 "multipart_threshold_mb", "backend_url", "backend_token_key")


def load_settings(conn) -> R2Settings:
    values: dict[str, str] = {}
    try:
        rows = conn.execute("SELECT key, value FROM app_setting WHERE key LIKE 'r2.%'").fetchall()
        for row in rows:
            values[row["key"][3:]] = row["value"]
    except Exception:  # noqa: BLE001 - table may not exist on old databases
        pass
    creds = _load_credentials()
    settings = R2Settings(
        account_id=values.get("account_id", ""),
        access_key_id=values.get("access_key_id", "") or creds.get("access_key_id", ""),
        bucket=values.get("bucket", DEFAULT_BUCKET),
        endpoint_url=values.get("endpoint_url", ""),
        public_base=values.get("public_base", DEFAULT_PUBLIC_BASE),
        backend_url=values.get("backend_url", ""),
        backend_token_key=values.get("backend_token_key", "bodysignal-backend"),
    )
    try:
        settings.concurrency = max(1, min(16, int(values.get("concurrency", "4"))))
    except ValueError:
        settings.concurrency = 4
    try:
        settings.multipart_threshold_mb = max(8, int(values.get("multipart_threshold_mb", "64")))
    except ValueError:
        settings.multipart_threshold_mb = 64
    return settings


def settings_for_project(conn, project_id: str) -> tuple[R2Settings, str]:
    """Effective R2 (settings, prefix) for one project.

    Credentials and endpoint stay global (they identify the Cloudflare account, not the
    project); the bucket and key prefix come from the project's destination so one
    project's uploads can never land in another project's folder without an explicit
    assignment. Empty project fields fall back to the global settings.
    """
    settings = load_settings(conn)
    prefix = DEFAULT_PREFIX
    if project_id:
        try:
            row = conn.execute(
                "SELECT bucket, prefix FROM project_destination WHERE project_id = ? AND provider = 'r2'",
                (project_id,),
            ).fetchone()
        except Exception:  # noqa: BLE001 - pre-migration databases have no destinations
            row = None
        if row:
            if (row["bucket"] or "").strip():
                settings.bucket = row["bucket"].strip()
            if (row["prefix"] or "").strip():
                prefix = row["prefix"].strip()
    if not prefix.endswith("/"):
        prefix += "/"
    return settings, prefix


def save_settings(conn, settings: R2Settings, *, secret_access_key: str = "", backend_token: str = "") -> None:
    with db.transaction(conn):
        for key in _SETTING_KEYS:
            value = getattr(settings, key)
            conn.execute(
                "INSERT INTO app_setting (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (f"r2.{key}", str(value)),
            )
        # The access key id is not a secret, but keep it next to the secret so a
        # copied database never leaks half of the credentials.
        conn.execute(
            "INSERT INTO app_setting (key, value) VALUES ('r2.access_key_id', '') "
            "ON CONFLICT (key) DO NOTHING",
        )
    creds: dict[str, Any] = {"access_key_id": settings.access_key_id}
    if secret_access_key:
        creds["secret_access_key"] = secret_access_key
    else:
        existing = _load_credentials()
        if existing.get("secret_access_key"):
            creds["secret_access_key"] = existing["secret_access_key"]
    secrets.store().save(R2_SECRET_KEY, creds)
    if backend_token:
        secrets.store().save(f"backend:{settings.backend_token_key}", {"token": backend_token})


def _load_credentials() -> dict[str, Any]:
    try:
        data = secrets.store().load(R2_SECRET_KEY)
    except Exception:  # noqa: BLE001 - diagnostics must never crash on a broken store
        return {}
    return data if isinstance(data, dict) else {}


def load_secret() -> str:
    return str(_load_credentials().get("secret_access_key", ""))


def load_backend_token(conn) -> str:
    settings = load_settings(conn)
    try:
        data = secrets.store().load(f"backend:{settings.backend_token_key}")
    except Exception:  # noqa: BLE001
        return ""
    return str((data or {}).get("token", ""))


def diagnostics_hint(settings: R2Settings) -> list[str]:
    lines = [
        f"bucket              {settings.bucket or '(none)'}",
        f"endpoint            {settings.resolved_endpoint or '(missing account id and endpoint URL)'}",
        f"public base         {settings.public_base or '(none)'}",
        f"access key id       {secrets.redact(settings.access_key_id)}",
        f"secret access key   {'set' if load_secret() else 'missing'}",
        f"backend url         {settings.backend_url or '(none)'}",
        f"backend token       {'set' if _backend_token_present(settings) else 'missing'}",
        f"credential store    {_describe_store()}",
        f"concurrency         {settings.concurrency}",
        f"multipart from      {settings.multipart_threshold_mb} MiB",
    ]
    return lines


def _backend_token_present(settings: R2Settings) -> bool:
    try:
        data = secrets.store().load(f"backend:{settings.backend_token_key}")
    except Exception:  # noqa: BLE001
        return False
    return bool((data or {}).get("token"))


def _describe_store() -> str:
    try:
        return secrets.store().describe()
    except Exception:  # noqa: BLE001
        return "unavailable"


# ------------------------------------------------------------------ S3 client

def _require_boto3():
    try:
        import boto3  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(
            "boto3 is not installed. Install the R2 extra: pip install 'video-studio[r2]'."
        ) from exc
    return boto3


class R2Client:
    """Thin wrapper over boto3 for one configured bucket."""

    def __init__(self, settings: R2Settings, *, secret: str = "") -> None:
        self.settings = settings
        self._secret = secret or load_secret()
        self._client = None

    def _boto(self):
        if self._client is None:
            boto3 = _require_boto3()
            from botocore.config import Config  # noqa: PLC0415

            if not self.settings.access_key_id or not self._secret:
                raise RuntimeError("R2 credentials are missing. Fill them in under Settings → Cloudflare R2.")
            if not self.settings.resolved_endpoint:
                raise RuntimeError("R2 endpoint is missing. Set the account ID or an explicit endpoint URL.")
            self._client = boto3.client(
                "s3",
                endpoint_url=self.settings.resolved_endpoint,
                aws_access_key_id=self.settings.access_key_id,
                aws_secret_access_key=self._secret,
                region_name="auto",
                config=Config(retries={"max_attempts": 5, "mode": "standard"}),
            )
        return self._client

    # -- reads ------------------------------------------------------
    def test_connection(self) -> dict[str, Any]:
        """Head the bucket with a single cheap call. Never exposes secrets."""
        started = time.monotonic()
        self._boto().head_bucket(Bucket=self.settings.bucket)
        return {"bucket": self.settings.bucket, "latency_ms": int((time.monotonic() - started) * 1000)}

    def list_objects(
        self,
        prefix: str = DEFAULT_PREFIX,
        *,
        limit: int | None = None,
    ) -> Iterable[dict[str, Any]]:
        """Yield raw object dicts (Key, Size, ETag, LastModified), paginated."""
        client = self._boto()
        paginator = client.get_paginator("list_objects_v2")
        yielded = 0
        for page in paginator.paginate(Bucket=self.settings.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                yield {"Key": obj["Key"], "Size": obj.get("Size", 0),
                       "ETag": (obj.get("ETag") or "").strip('"'),
                       "LastModified": str(obj.get("LastModified", ""))}
                yielded += 1
                if limit is not None and yielded >= limit:
                    return

    def list_buckets(self) -> list[str]:
        """Buckets the configured credentials can see. Raises when the call itself fails."""
        response = self._boto().list_buckets()
        return sorted({str(entry.get("Name") or "") for entry in response.get("Buckets", []) if entry.get("Name")})

    def list_prefix(
        self,
        prefix: str = "",
        *,
        delimiter: str = "/",
        max_pages: int | None = None,
    ) -> ObjectListing:
        """List one prefix folder-style, following S3 continuation tokens explicitly.

        Unlike :meth:`list_objects` this never raises mid-way: an error (or a ``max_pages`` cap)
        yields a listing flagged ``partial`` with the objects fetched so far, so the UI can say
        “partial” instead of silently pretending the folder is complete.
        """
        listing = ObjectListing(bucket=self.settings.bucket, prefix=prefix)
        token = ""
        try:
            client = self._boto()
            while True:
                kwargs: dict[str, Any] = {
                    "Bucket": self.settings.bucket,
                    "Prefix": prefix or "",
                    "MaxKeys": 1000,
                }
                if delimiter:
                    kwargs["Delimiter"] = delimiter
                if token:
                    kwargs["ContinuationToken"] = token
                page = client.list_objects_v2(**kwargs)
                listing.pages += 1
                for obj in page.get("Contents", []):
                    listing.objects.append({
                        "Key": obj["Key"],
                        "Size": int(obj.get("Size") or 0),
                        "ETag": (obj.get("ETag") or "").strip('"'),
                        "LastModified": str(obj.get("LastModified", "")),
                    })
                for entry in page.get("CommonPrefixes", []):
                    child = str(entry.get("Prefix") or "")
                    if child and child not in listing.common_prefixes:
                        listing.common_prefixes.append(child)
                if not page.get("IsTruncated"):
                    break
                token = str(page.get("NextContinuationToken") or "")
                if not token:
                    # Truncated without a token: the listing cannot be continued and is partial.
                    listing.truncated = True
                    listing.error = "the service reported more objects but returned no continuation token"
                    break
                if max_pages is not None and listing.pages >= max_pages:
                    listing.truncated = True
                    break
        except Exception as exc:  # noqa: BLE001 - surface a partial, never a silent success
            listing.error = f"{type(exc).__name__}: {exc}"[:400]
        listing.common_prefixes.sort()
        return listing

    def scan_prefix(self, prefix: str = "", *, max_pages: int | None = None) -> BucketScan:
        """Recursively list every object under ``prefix`` (every page, continuation tokens)."""
        scan = BucketScan(bucket=self.settings.bucket, root_prefix=prefix or "")
        listing = self.list_prefix(prefix, delimiter="", max_pages=max_pages)
        scan.objects = listing.objects
        scan.pages = listing.pages
        scan.truncated = listing.truncated
        scan.error = listing.error
        return scan

    def presigned_get_url(self, key: str, *, expires_s: int = 900) -> str:
        """Short-lived signed GET for a private object. Never logs or returns credentials."""
        if not key:
            raise ValueError("an object key is required")
        return self._boto().generate_presigned_url(
            "get_object",
            Params={"Bucket": self.settings.bucket, "Key": key},
            ExpiresIn=max(60, int(expires_s)),
        )

    def list_handbook_objects(self, prefix: str = DEFAULT_PREFIX) -> list[R2Object]:
        out: list[R2Object] = []
        for raw in self.list_objects(prefix or DEFAULT_PREFIX):
            key = raw["Key"]
            if not key.lower().endswith(VIDEO_EXTENSIONS):
                continue
            out.append(R2Object(key=key, size_bytes=raw["Size"], etag=raw["ETag"],
                                last_modified=raw["LastModified"],
                                ref=parse_handbook_filename(key)))
        return out

    def head_size(self, key: str) -> int | None:
        """Remote size in bytes, or None when the object is missing/unreadable."""
        try:
            head = self._boto().head_object(Bucket=self.settings.bucket, Key=key)
            return int(head.get("ContentLength", -1))
        except Exception:  # noqa: BLE001 - callers treat None as unknown
            return None

    # -- writes -----------------------------------------------------
    def upload_file(
        self,
        local_path: Path | str,
        key: str,
        *,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> None:
        from boto3.s3.transfer import TransferConfig  # noqa: PLC0415

        total = Path(local_path).stat().st_size
        seen = 0

        def callback(n: int) -> None:
            nonlocal seen
            seen += n
            if cancel and cancel():
                raise CanceledError("canceled by user")
            if progress:
                progress(seen, total)

        config = TransferConfig(
            multipart_threshold=self.settings.multipart_threshold_mb * 1024 * 1024,
            max_concurrency=self.settings.concurrency,
            use_threads=True,
        )
        self._boto().upload_file(
            str(local_path), self.settings.bucket, key,
            Config=config, Callback=callback,
            ExtraArgs={"ContentType": "video/mp4"},
        )

    def download_file(
        self,
        key: str,
        local_path: Path | str,
        *,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> None:
        total = 0
        try:
            head = self._boto().head_object(Bucket=self.settings.bucket, Key=key)
            total = int(head.get("ContentLength", 0))
        except Exception:  # noqa: BLE001 - size is advisory only
            pass
        seen = 0

        def callback(n: int) -> None:
            nonlocal seen
            seen += n
            if cancel and cancel():
                raise CanceledError("canceled by user")
            if progress:
                progress(seen, total)

        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        self._boto().download_file(str(self.settings.bucket), key, str(local_path), Callback=callback)


class CanceledError(RuntimeError):
    pass


# ------------------------------------------------------------------ reconcile

@dataclass
class ReconcileReport:
    total: int = 0
    matched: int = 0
    unmatched: list[dict[str, str]] = field(default_factory=list)
    ambiguous: list[dict[str, str]] = field(default_factory=list)
    conflicts: int = 0
    chapters_without_video: int = 0
    # Remote objects with a verified handbook identity but no local clip. These are valid
    # candidates for a chapter; they are *not* missing media.
    remote_only: list[dict[str, str]] = field(default_factory=list)
    recorded: int = 0


def _asset_handbook_identity(row) -> tuple[str, str, str]:
    """(pattern, guide, chapter) normalized for matching, from any asset row."""
    try:
        pattern = (row["pattern"] or "").strip().lower()
        guide = (row["guide"] or "").strip().lower()
        chapter = (row["chapter"] or "").strip()
    except (KeyError, TypeError, IndexError):
        return "", "", ""
    return pattern, guide, chapter


def _pattern_key(name: str) -> str:
    """Compare pattern names the way the real catalogue writes them.

    The catalogue stores "The Self-Righteous One" while the object keys use
    ``self-righteous-one``; a leading article must not defeat an otherwise exact match.
    """
    slug = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return slug[3:] if slug.startswith("the") else slug


def _chapter_number(chapter_text: str) -> int | None:
    match = re.search(r"(?:ch\.?\s*|chapter\s*)?(\d{1,3})", chapter_text or "", re.IGNORECASE)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def reconcile_objects(
    conn,
    objects: list[R2Object],
    *,
    bucket: str = "",
    project_id: str = "",
) -> ReconcileReport:
    """Match remote objects against *one project's* local catalogue.

    Match precedence: exact recorded ``r2_key`` → verified ``(pattern, guide, chapter)``
    metadata. Ambiguous or unparseable objects are recorded for manual review, never
    guessed. Idempotent: keyed by ``(project_id, object key)``, so re-running only
    refreshes rows and never touches another project's inventory or decisions.
    """
    report = ReconcileReport(total=len(objects))
    now = db.utc_now()
    # Assets whose key was filled in during *this* run. Metadata matching may only ever link a
    # clip that has no key yet, and among competing versions the highest one wins. Without this,
    # listing an older version after a newer one would silently repoint an approved clip.
    assigned: dict[str, tuple[str, int]] = {}
    with db.transaction(conn):
        for obj in objects:
            matched_id: str | None = None
            method = ""
            confidence: float | None = None
            if obj.key:
                if project_id:
                    row = conn.execute(
                        "SELECT id FROM asset WHERE r2_key = ? AND project_id = ?",
                        (obj.key, project_id),
                    ).fetchone()
                else:
                    row = conn.execute("SELECT id FROM asset WHERE r2_key = ?", (obj.key,)).fetchone()
                if row:
                    matched_id, method, confidence = row["id"], "exact-r2-key", 1.0
            if not matched_id and obj.ref is not None:
                guide = "brutal" if obj.ref.handbook == "brutal" else "recovery"
                slug_norm = _pattern_key(obj.ref.pattern_slug)
                if project_id:
                    candidates = conn.execute(
                        "SELECT id, pattern, guide, chapter, prompt_record_id, r2_key FROM asset"
                        " WHERE project_id = ?",
                        (project_id,),
                    ).fetchall()
                else:
                    candidates = conn.execute(
                        "SELECT id, pattern, guide, chapter, prompt_record_id, r2_key FROM asset"
                    ).fetchall()
                hits = []
                for cand in candidates:
                    pattern, cand_guide, chapter_text = _asset_handbook_identity(cand)
                    if _pattern_key(pattern) != slug_norm:
                        continue
                    if guide not in cand_guide:
                        continue
                    if _chapter_number(chapter_text) != obj.ref.chapter:
                        continue
                    existing_key = str(cand["r2_key"] or "") if "r2_key" in cand.keys() else ""
                    if existing_key and existing_key != obj.key:
                        # Already linked to a different object; never repoint it implicitly.
                        continue
                    claimed = assigned.get(str(cand["id"]))
                    if claimed and claimed[0] != obj.key:
                        if (obj.ref.version or 0) <= claimed[1]:
                            continue
                    hits.append(cand)
                if len(hits) == 1:
                    matched_id, method, confidence = hits[0]["id"], "handbook-metadata", 0.8
                    assigned[str(hits[0]["id"])] = (obj.key, obj.ref.version or 0)
                elif len(hits) > 1:
                    report.ambiguous.append({
                        "key": obj.key, "reason": "multiple-local-candidates",
                        "detail": f"{len(hits)} local clips share {obj.ref.pattern_slug} / {guide} / ch.{obj.ref.chapter}",
                    })
                    report.conflicts += 1
            if matched_id:
                report.matched += 1
                conn.execute(
                    "UPDATE asset SET r2_key = ?, r2_status = CASE WHEN r2_status = 'failed' THEN 'failed' ELSE 'uploaded' END,"
                    " r2_error = '', updated_at = ? WHERE id = ?",
                    (obj.key, now, matched_id),
                )
            elif obj.ref is None:
                report.unmatched.append({"key": obj.key, "reason": "unrecognized-filename", "detail": "cannot be placed"})
            elif obj.ref is not None:
                entry = {
                    "key": obj.key, "reason": "no-local-clip",
                    "detail": f"remote only: {obj.ref.pattern_slug} / {obj.ref.handbook} / ch.{obj.ref.chapter}",
                }
                report.remote_only.append(entry)
                if not any(a["key"] == obj.key for a in report.ambiguous):
                    report.unmatched.append(entry)
            conn.execute(
                "INSERT INTO r2_object (project_id, key, bucket, size_bytes, etag, last_modified,"
                " pattern_slug, handbook, chapter, version, matched_asset_id, match_method,"
                " match_confidence, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (project_id, key) DO UPDATE SET bucket = excluded.bucket,"
                " size_bytes = excluded.size_bytes, etag = excluded.etag,"
                " last_modified = excluded.last_modified, pattern_slug = excluded.pattern_slug,"
                " handbook = excluded.handbook, chapter = excluded.chapter, version = excluded.version,"
                " matched_asset_id = excluded.matched_asset_id, match_method = excluded.match_method,"
                " match_confidence = excluded.match_confidence, updated_at = excluded.updated_at",
                (
                    project_id, obj.key, bucket, obj.size_bytes, obj.etag, obj.last_modified,
                    obj.ref.pattern_slug if obj.ref else "", obj.ref.handbook if obj.ref else "",
                    obj.ref.chapter if obj.ref else None, obj.ref.version if obj.ref else None,
                    matched_id, method, confidence, now,
                ),
            )
            report.recorded += 1
        for entry in report.unmatched:
            db.audit(conn, "r2.unmatched", entry["key"], {"reason": entry["reason"]})
        for entry in report.ambiguous:
            conn.execute(
                "INSERT INTO conflict (id, kind, severity, summary, detail, created_at)"
                " VALUES (?, 'r2_ambiguous', 'warning', ?, ?, ?)",
                (db.new_id(), f"Ambiguous R2 object: {entry['key']}", entry["detail"], now),
            )
    return report


def remote_only_keys(conn, local_paths: Iterable[str]) -> list[str]:
    """Keys recorded in the catalogue whose local file is gone (informational)."""
    missing = []
    for row in conn.execute("SELECT r2_key FROM asset WHERE r2_key <> ''").fetchall():
        if row["r2_key"] not in local_paths:
            missing.append(row["r2_key"])
    return missing


def transfer_log(conn, transfer_id: str, status: str, *, progress: float = 0.0,
                 bytes_sent: int = 0, bytes_total: int = 0, error: str = "") -> None:
    conn.execute(
        "UPDATE r2_transfer SET status = ?, progress = ?, bytes_sent = ?, bytes_total = ?,"
        " error = ?, updated_at = ? WHERE id = ?",
        (status, progress, bytes_sent, bytes_total, error, db.utc_now(), transfer_id),
    )
