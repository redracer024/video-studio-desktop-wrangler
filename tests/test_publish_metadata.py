from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from videostudio.publish import types
from videostudio.publish.types import (
    AUTH_EXPIRED,
    PERMANENT,
    QUOTA,
    TRANSIENT,
    VALIDATION,
    PublishError,
    ProgressTracker,
    UploadMetadata,
    backoff_delay,
    can_transition,
    classify_http_error,
    dedupe_tags,
    parse_publish_at,
)


# ---------------------------------------------------------------------- metadata
def test_minimal_metadata_is_valid():
    metadata = UploadMetadata(title="Boundary Less One — Chapter 1", tags=["shorts", "bodysignal"])
    assert metadata.validate() == []


def test_title_is_required_and_bounded():
    assert "Title is required." in UploadMetadata(title="   ").validate()
    problems = UploadMetadata(title="x" * 101).validate()
    assert any("100" in problem and "Title" in problem for problem in problems)


def test_angle_brackets_are_rejected_everywhere():
    problems = UploadMetadata(title="a <b> c").validate()
    assert any("angle brackets" in problem for problem in problems)
    problems = UploadMetadata(title="ok", tags=["fine", "<bad>"]).validate()
    assert any("angle brackets" in problem for problem in problems)


def test_description_and_tag_limits():
    assert any("5000" in p for p in UploadMetadata(title="t", description="d" * 5001).validate())
    problems = UploadMetadata(title="t", tags=[f"tag{i}" for i in range(60)] + ["x" * 400]).validate()
    assert problems  # 500 character ceiling across all tags


def test_visibility_and_category_are_validated():
    assert any("Visibility" in p for p in UploadMetadata(title="t", visibility="secret").validate())
    assert any("category" in p.lower() for p in UploadMetadata(title="t", category_id="99").validate())


def test_schedule_must_be_future_and_timezone_aware():
    naive = UploadMetadata(title="t", publish_at="2030-01-01T10:00:00")
    assert any("ISO-8601" in p for p in naive.validate())
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    assert any("future" in p for p in UploadMetadata(title="t", publish_at=past).validate())
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds")
    assert UploadMetadata(title="t", publish_at=future).validate() == []
    # YouTube requires the video to stay private while a publishAt is set.
    scheduled_public = UploadMetadata(title="t", publish_at=future, visibility="public")
    assert any("private" in problem for problem in scheduled_public.validate())
    assert parse_publish_at("2030-01-01T10:00:00Z") is not None


def test_require_valid_raises_a_validation_error():
    with pytest.raises(PublishError) as caught:
        UploadMetadata(title="").require_valid()
    assert caught.value.kind == VALIDATION
    assert caught.value.retryable is False


def test_api_body_always_private_by_default_and_flags_disclosure():
    body = UploadMetadata(title="  Hello  ", tags=["a", "a"], visibility="private").to_api_body()
    assert body["snippet"]["title"] == "Hello"
    assert body["snippet"]["tags"] == ["a"]
    assert body["status"]["privacyStatus"] == "private"
    assert body["status"]["selfDeclaredMadeForKids"] is False
    assert body["status"]["containsSyntheticMedia"] is True
    assert "publishAt" not in body["status"]

    quiet = UploadMetadata(title="Hello", synthetic_disclosure=False)
    assert "containsSyntheticMedia" not in quiet.to_api_body()["status"]


def test_api_body_carries_schedule_and_kids_flag():
    body = UploadMetadata(
        title="Scheduled",
        visibility="private",
        made_for_kids=True,
        publish_at="2030-05-01T12:00:00+00:00",
    ).to_api_body()
    assert body["status"]["publishAt"] == "2030-05-01T12:00:00+00:00"
    assert body["status"]["selfDeclaredMadeForKids"] is True


def test_metadata_round_trip():
    original = UploadMetadata(title="t", description="d", tags=["a", "b"], visibility="unlisted")
    assert UploadMetadata.from_dict(original.to_dict()) == original


def test_thumbnail_is_optional_and_validated(tmp_path):
    missing = UploadMetadata(title="t", thumbnail_path=str(tmp_path / "nope.jpg"))
    assert any("does not exist" in problem for problem in missing.validate())

    wrong_type = tmp_path / "cover.gif"
    wrong_type.write_bytes(b"GIF89a")
    assert any("JPEG or PNG" in p for p in UploadMetadata(title="t", thumbnail_path=str(wrong_type)).validate())

    oversized = tmp_path / "big.jpg"
    oversized.write_bytes(b"0" * (types.MAX_THUMBNAIL_BYTES + 1))
    problems = UploadMetadata(title="t", thumbnail_path=str(oversized)).validate()
    assert any("at most" in problem for problem in problems)

    good = tmp_path / "cover.png"
    good.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 128)
    assert UploadMetadata(title="t", thumbnail_path=str(good)).validate() == []
    assert types.thumbnail_mimetype(good) == "image/png"
    assert types.thumbnail_mimetype("poster.JPEG") == "image/jpeg"
    # No thumbnail is a valid choice: the video simply keeps a generated frame.
    assert UploadMetadata(title="t").validate() == []


def test_metadata_round_trip_keeps_the_thumbnail(tmp_path):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
    original = UploadMetadata(title="t", thumbnail_path=str(cover))
    restored = UploadMetadata.from_dict(original.to_dict())
    assert restored.thumbnail_path == str(cover)
    # The thumbnail is sent with a separate call, never inside videos.insert.
    assert "thumbnail" not in str(original.to_api_body())


def test_dedupe_tags_is_case_insensitive_and_trims():
    assert dedupe_tags(["  Shorts ", "shorts", "BodySignal", ""]) == ["Shorts", "BodySignal"]


# ---------------------------------------------------------------------- error classification
@pytest.mark.parametrize(
    "status,payload,kind,retryable",
    [
        (401, {"error": {"message": "Invalid Credentials"}}, AUTH_EXPIRED, False),
        (403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}, QUOTA, False),
        (403, {"error": {"errors": [{"reason": "uploadLimitExceeded"}]}}, QUOTA, False),
        (400, {"error": {"errors": [{"reason": "invalidTitle"}]}}, VALIDATION, False),
        (503, {"error": {"message": "backend down"}}, TRANSIENT, True),
        (429, {}, TRANSIENT, True),
        (500, {}, TRANSIENT, True),
        (404, {"error": {"message": "not found"}}, PERMANENT, False),
    ],
)
def test_classify_http_error(status, payload, kind, retryable):
    error = classify_http_error(status, payload)
    assert error.kind == kind
    assert error.retryable is retryable
    assert error.status_code == status
    assert str(error)


def test_classify_handles_bytes_and_plain_text():
    raw = b'{"error": {"message": "quota", "errors": [{"reason": "quotaExceeded"}]}}'
    assert classify_http_error(403, raw).kind == QUOTA
    assert classify_http_error(403, b"daily limit exceeded").kind == QUOTA


def test_backoff_is_bounded_and_monotonic():
    delays = [backoff_delay(attempt) for attempt in range(1, 9)]
    assert delays[0] == 1.0
    assert delays[:6] == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0]
    assert all(later >= earlier for earlier, later in zip(delays, delays[1:]))
    assert max(delays) == 32.0


# ---------------------------------------------------------------------- progress
def test_progress_tracker_reports_speed_and_eta():
    now = [1000.0]
    tracker = ProgressTracker(1_000_000, clock=lambda: now[0])
    first = tracker.update(0)
    assert first.fraction == 0.0
    now[0] += 10.0
    second = tracker.update(400_000)
    assert second.bytes_sent == 400_000
    assert second.speed_bps > 0
    assert 0 < second.fraction < 1
    assert second.eta_s is not None and second.eta_s > 0
    now[0] += 15.0
    done = tracker.update(1_000_000)
    assert done.fraction == 1.0
    assert done.eta_s == 0.0
    assert "100.0%" in done.describe()


def test_progress_tracker_handles_unknown_total():
    tracker = ProgressTracker(0, clock=lambda: 5.0)
    snapshot = tracker.update(1234)
    assert snapshot.fraction == 0.0
    assert snapshot.eta_s is None


# ---------------------------------------------------------------------- status machine
def test_status_machine_blocks_shortcuts():
    assert can_transition("pending", "uploading")
    assert can_transition("uploading", "published")
    assert can_transition("failed", "pending")
    assert can_transition("canceled", "pending")
    assert not can_transition("published", "pending")
    assert not can_transition("pending", "published")
    for status in types.STATUSES:
        assert can_transition(status, status)
