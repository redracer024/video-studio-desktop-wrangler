"""R2 bucket/prefix navigation: real pagination, honest scope, tree counts."""

from __future__ import annotations

from datetime import datetime, timezone

from videostudio import r2


def _object(key: str, size: int = 10) -> dict:
    return {
        "Key": key,
        "Size": size,
        "ETag": '"abc"',
        "LastModified": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }


class FakeS3:
    """Minimal list_objects_v2 that honours ContinuationToken exactly like S3."""

    def __init__(self, pages: list[dict], *, fail_on_page: int | None = None) -> None:
        self.pages = pages
        self.fail_on_page = fail_on_page
        self.tokens: list[str] = []
        self.delimiters: list[str] = []

    def list_objects_v2(self, **kwargs):
        token = kwargs.get("ContinuationToken") or ""
        self.tokens.append(token)
        self.delimiters.append(kwargs.get("Delimiter", ""))
        index = int(token.split(":")[-1]) if token else 0
        if self.fail_on_page is not None and index == self.fail_on_page:
            raise RuntimeError("service exploded mid-listing")
        return self.pages[index]


def _client(fake: FakeS3) -> r2.R2Client:
    client = r2.R2Client(
        r2.R2Settings(account_id="acct", access_key_id="key", bucket="bodysignal-media"),
        secret="secret",
    )
    client._client = fake  # bypass boto3 entirely; the wrapper is what is under test
    return client


def test_list_prefix_follows_every_continuation_token() -> None:
    fake = FakeS3([
        {"Contents": [_object("video/a.mp4")], "CommonPrefixes": [{"Prefix": "video/handbooks/"}],
         "IsTruncated": True, "NextContinuationToken": "page:1"},
        {"Contents": [_object("video/b.mp4")], "IsTruncated": False},
    ])
    listing = _client(fake).list_prefix("video/")
    assert [obj["Key"] for obj in listing.objects] == ["video/a.mp4", "video/b.mp4"]
    assert listing.common_prefixes == ["video/handbooks/"]
    assert listing.pages == 2
    assert fake.tokens == ["", "page:1"]
    assert not listing.partial


def test_a_failed_page_is_reported_as_partial_with_the_objects_already_listed() -> None:
    fake = FakeS3(
        [
            {"Contents": [_object("video/a.mp4")], "IsTruncated": True, "NextContinuationToken": "page:1"},
            {"Contents": [_object("video/b.mp4")], "IsTruncated": False},
        ],
        fail_on_page=1,
    )
    listing = _client(fake).list_prefix("video/")
    assert listing.partial and "exploded" in listing.error
    assert [obj["Key"] for obj in listing.objects] == ["video/a.mp4"]


def test_missing_continuation_token_is_partial_not_complete() -> None:
    fake = FakeS3([{"Contents": [_object("a.mp4")], "IsTruncated": True}])
    listing = _client(fake).list_prefix("")
    assert listing.truncated and listing.partial
    assert "continuation token" in listing.error


def test_scan_prefix_is_recursive_and_never_uses_a_delimiter() -> None:
    fake = FakeS3([{"Contents": [_object("video/handbooks/a/x-b01.mp4")], "IsTruncated": False}])
    scan = _client(fake).scan_prefix("")
    assert scan.root_prefix == ""
    assert fake.delimiters == [""]
    assert len(scan.objects) == 1 and not scan.partial


def test_presigned_url_lifetime_is_clamped_and_uses_the_object() -> None:
    class Signer(FakeS3):
        def __init__(self) -> None:
            super().__init__([])
            self.seen: list[dict] = []

        def generate_presigned_url(self, operation, Params, ExpiresIn):  # noqa: N802
            self.seen.append({"op": operation, "params": Params, "expires": ExpiresIn})
            return "https://example.test/signed"

    signer = Signer()
    client = _client(signer)
    assert client.presigned_get_url("video/x.mp4", expires_s=60) == "https://example.test/signed"
    assert signer.seen[0]["params"] == {"Bucket": "bodysignal-media", "Key": "video/x.mp4"}
    assert signer.seen[0]["expires"] == 60


def test_prefix_tree_counts_direct_and_recursive_objects() -> None:
    objects = [
        {"Key": "video/handbooks/angry-one/angry-one-b01.mp4", "Size": 100},
        {"Key": "video/handbooks/angry-one/angry-one-r01.mp4", "Size": 200},
        {"Key": "video/handbooks/martyr/martyr-b01.mp4", "Size": 300},
        {"Key": "video/outros/logo.mp4", "Size": 50},
    ]
    tree = r2.build_prefix_tree(objects)
    assert tree["video/handbooks/"].descendant_objects == 3
    assert tree["video/handbooks/"].direct_objects == 0
    assert tree["video/handbooks/angry-one/"].direct_objects == 2
    assert tree["video/handbooks/angry-one/"].descendant_bytes == 300
    assert tree["video/"].children == ["video/handbooks/", "video/outros/"]
    assert tree["video/"].descendant_objects == 4


def test_prefix_tree_respects_the_scan_scope() -> None:
    objects = [
        {"Key": "video/handbooks/a.mp4", "Size": 1},
        {"Key": "elsewhere/b.mp4", "Size": 1},
    ]
    tree = r2.build_prefix_tree(objects, root="video/handbooks/")
    assert set(tree) == {"video/handbooks/"}
    assert tree["video/handbooks/"].descendant_objects == 1
