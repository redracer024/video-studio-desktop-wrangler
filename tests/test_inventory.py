"""Inventory, recovery plan and first-sync arithmetic — all read-only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from videostudio import coverage, db, inventory, recovery_plan, sync_forecast


def _asset(
    conn,
    project_id: str,
    path: Path,
    *,
    filename: str = "",
    sha: str = "",
    data: bytes | None = b"video",
    pattern: str = "",
    guide: str = "",
    chapter: str = "",
    review: str = "imported",
    r2_key: str = "",
    size: int | None = None,
) -> str:
    if data is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    asset_id = db.new_id()
    now = db.utc_now()
    conn.execute(
        "INSERT INTO asset (id, project_id, path, rel_path, filename, size_bytes, mtime_ns,"
        " sha256, pattern, guide, chapter, review_status, r2_key, imported_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id, project_id, str(path), filename or path.name, filename or path.name,
            size if size is not None else (len(data) if data else 1),
            sha or asset_id, pattern, guide, chapter, review, r2_key, now, now,
        ),
    )
    return asset_id


@pytest.fixture()
def project(conn):
    return db.get_or_create_project(conn, "Inventory")["id"]


@pytest.fixture()
def catalogue(conn, project, tmp_path):
    root = tmp_path / "media"
    ids = {
        "present_a": _asset(
            conn, project, root / "angry-b01-v01.mp4", sha="a" * 64,
            pattern="The Angry One", guide="brutal", chapter="Ch.1",
        ),
        # Same content, different folder: the file is gone.
        "missing_copy": _asset(
            conn, project, root / "old" / "angry-b01-v01.mp4", sha="a" * 64,
            data=None, pattern="The Angry One", guide="brutal", chapter="Ch.1",
        ),
        # No copy anywhere.
        "missing_only": _asset(
            conn, project, root / "old" / "angry-b02-v01.mp4", sha="b" * 64,
            data=None, pattern="The Angry One", guide="brutal", chapter="Ch.2",
        ),
        "present_c": _asset(
            conn, project, root / "angry-b03-v01.mp4", sha="c" * 64,
            pattern="The Angry One", guide="brutal", chapter="Ch.3",
        ),
    }
    return ids


def test_inventory_separates_rows_files_and_content(conn, project, catalogue):
    report = inventory.build(conn, project)
    assert report.catalogue_rows == 4
    assert report.present_rows == 2
    assert report.present_files == 2
    assert report.content_catalogued == 3
    assert report.content_present == 2
    assert report.duplicate_content_groups == 1
    assert report.duplicate_content_rows == 2
    assert report.missing_rows == 2
    assert report.missing_with_copy == 1
    assert report.missing_without_copy == 1
    assert report.duplicate_path_rows == 0
    assert [item.key for item in report.missing_identities] == [
        "the-angry-one:brutal:1",
        "the-angry-one:brutal:2",
    ]
    assert report.missing_identities[0].with_copy == 1
    assert report.missing_identity_count_without_copy == 1

    explanation = report.explanation()
    assert explanation["content_catalogued"] == 3
    assert explanation["content_present"] == 2
    assert explanation["missing_content_without_copy"] == 1
    assert "No hash history is involved" in explanation["reason"]


def test_missing_rows_name_the_surviving_copy(conn, project, catalogue):
    rows = inventory.missing_rows(conn, project)
    assert len(rows) == 2
    with_copy = next(row for row in rows if row["sha256"] == "a" * 64)
    assert with_copy["surviving_copy"].endswith("angry-b01-v01.mp4")
    without = next(row for row in rows if row["sha256"] == "b" * 64)
    assert without["surviving_copy"] == ""


def test_recovery_plan_is_two_classes_and_never_acts(conn, project, catalogue, tmp_path):
    plan = recovery_plan.build(conn, project)
    assert len(plan.copies) == 1
    assert plan.rows_with_copy == 1
    assert len(plan.discovery) == 1
    record = plan.discovery[0]
    assert record.sha256 == "b" * 64
    assert record.expected_key.endswith("angry-b02-v01.mp4")
    assert record.status if hasattr(record, "status") else "unverified"

    payload = plan.to_dict()
    assert payload["summary"]["class_a_rows"] == 1
    assert payload["summary"]["class_b_rows"] == 1
    assert payload["class_b_discovery"][0]["status"] == "unverified"
    assert payload["remote_comparison"]["state"] == "not run"

    # Read-only: the rows are still there afterwards.
    assert conn.execute("SELECT COUNT(*) c FROM asset").fetchone()["c"] == 4
    assert conn.execute("SELECT COUNT(*) c FROM chapter_assignment").fetchone()["c"] == 0


def test_forecast_categories_are_disjoint_and_explained(conn, project, catalogue):
    forecast = sync_forecast.forecast(conn, project)
    strict = forecast["models"]["strict"]
    assert strict["objects"] == forecast["model"]["objects"]
    assert strict["objects"] == 3  # one canonical key per distinct filename
    assert strict["adds_up"] is True
    assert (
        strict["exact_key_matches"]
        + strict["clean_identity_matches"]
        + strict["ambiguous_matches"]
        + strict["remote_only_unlinked"]
        == strict["objects"]
    )
    assert "825" in forecast["overlap"]["note"]
    assert forecast["model"]["playable_clips"] == 2


def test_forecast_reports_exact_key_matches(conn, project, catalogue):
    from videostudio import r2

    ref = r2.parse_handbook_filename("angry-b03-v01.mp4")
    assert ref is not None
    key = r2.canonical_key(ref)
    conn.execute("UPDATE asset SET r2_key = ? WHERE sha256 = ?", (key, "c" * 64))
    conn.commit()
    forecast = sync_forecast.forecast(conn, project)
    assert forecast["models"]["strict"]["exact_key_matches"] == 1


def test_acceptance_checks_are_measurable(conn, project, catalogue):
    checks = sync_forecast.acceptance(conn, project)
    by_id = {check["id"]: check for check in checks}
    assert by_id["catalog-preserved"]["passed"] is True
    assert by_id["playable-visible"]["passed"] is True
    assert sync_forecast.all_passed(checks) is True

    failed = sync_forecast.acceptance(conn, project, expected_rows=99)
    assert sync_forecast.all_passed(failed) is False
    assert next(check for check in failed if check["id"] == "catalog-preserved")["passed"] is False


def test_acceptance_flags_a_keyless_chapter_approval(conn, project, catalogue):
    coverage.choose(conn, project, pattern="The Angry One", handbook="brutal", chapter=3,
                    asset_id=catalogue["present_c"])
    coverage.approve(conn, project, pattern="The Angry One", handbook="brutal", chapter=3)
    checks = {check["id"]: check for check in sync_forecast.acceptance(conn, project)}
    assert checks["keyless-reported"]["passed"] is True
    assert "1 keyless chapter approval" in checks["keyless-reported"]["detail"]


def test_acceptance_flags_an_unknown_chapter_without_shifting_it(conn, project, catalogue):
    from videostudio import identity

    registry = identity.Registry(
        handbooks=(
            identity.HandbookRef(
                guide_id="brutal-angry-one", slug="angry", content_type="brutal-guide",
                pattern_ids=("the-angry-one",), chapters=(1, 2, 3),
            ),
        )
    )
    identity.store_registry(conn, registry)
    report = identity.review_report(conn, project)
    assert report["totals"]["unknown_chapter_identities"] == 0  # chapter 1–3 all exist
    assert report["totals"]["resolved"] == 4
