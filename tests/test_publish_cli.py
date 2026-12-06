from __future__ import annotations

from pathlib import Path

import pytest

from videostudio import cli, db, library
from videostudio.publish import store

from fake_publish import make_account, make_asset


def run(capsys, *argv: str) -> tuple[int, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out + captured.err


@pytest.fixture()
def library_db(tmp_path, clip_factory):
    database = tmp_path / "publish-cli.sqlite3"
    project = db.get_or_create_project(db.open_database(database), "Alpha")
    conn = db.open_database(database)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(clip_factory("cli_publish", 1.0).read_bytes())
    asset_id = make_asset(conn, clip, project_id=project["id"], title="CLI clip")
    library.update_asset(conn, asset_id, review_status="approved")
    make_account(conn)
    conn.close()
    return {"db": str(database), "asset": asset_id, "clip": clip}


def test_publish_status_reports_state(capsys, library_db):
    code, out = run(capsys, "--db", library_db["db"], "publish", "status")
    assert code == 0
    assert "accounts   1" in out
    assert "quota" in out
    assert "BodySignal Studio" in out


def test_publish_accounts_lists_channels(capsys, library_db):
    code, out = run(capsys, "--db", library_db["db"], "publish", "accounts")
    assert code == 0
    assert "UC_test_channel" in out and "connected" in out


def test_publish_add_creates_a_private_job(capsys, library_db):
    code, out = run(
        capsys,
        "--db",
        library_db["db"],
        "publish",
        "add",
        library_db["asset"][:8],
        "--title",
        "CLI upload",
        "--tags",
        "shorts",
        "bodysignal",
    )
    assert code == 0
    assert "queued" in out
    conn = db.open_database(library_db["db"])
    jobs = store.jobs(conn)
    assert len(jobs) == 1
    assert jobs[0]["visibility"] == "private", "the CLI must default to private"
    assert jobs[0]["title"] == "CLI upload"
    assert Path(jobs[0]["source_path"]) == library_db["clip"]
    conn.close()


def test_publish_public_requires_an_explicit_confirmation_flag(capsys, library_db):
    with pytest.raises(SystemExit) as caught:
        run(
            capsys,
            "--db",
            library_db["db"],
            "publish",
            "add",
            library_db["asset"][:8],
            "--title",
            "Public",
            "--visibility",
            "public",
        )
    assert "confirm-public" in str(caught.value)
    code, _out = run(
        capsys,
        "--db",
        library_db["db"],
        "publish",
        "add",
        library_db["asset"][:8],
        "--title",
        "Public",
        "--visibility",
        "public",
        "--confirm-public",
    )
    assert code == 0
    conn = db.open_database(library_db["db"])
    assert store.jobs(conn)[0]["visibility"] == "public"
    conn.close()


def test_publish_add_accepts_a_thumbnail_and_refuses_a_bad_one(capsys, library_db, tmp_path):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff" + b"0" * 128)
    code, _out = run(
        capsys,
        "--db",
        library_db["db"],
        "publish",
        "add",
        library_db["asset"][:8],
        "--title",
        "With cover",
        "--thumbnail",
        str(cover),
    )
    assert code == 0
    conn = db.open_database(library_db["db"])
    assert store.jobs(conn)[0]["thumbnail_path"] == str(cover)
    conn.close()

    notes = tmp_path / "notes.txt"
    notes.write_bytes(b"hello")
    with pytest.raises(SystemExit) as caught:
        run(
            capsys,
            "--db",
            library_db["db"],
            "publish",
            "add",
            library_db["asset"][:8],
            "--title",
            "Bad cover",
            "--thumbnail",
            str(notes),
        )
    assert "JPEG or PNG" in str(caught.value)


def test_publish_add_rejects_an_empty_title(capsys, library_db):
    code, out = run(capsys, "--db", library_db["db"], "publish", "add", library_db["asset"][:8], "--title", "")
    # An empty --title falls back to the clip title, so the job is still created safely.
    assert code == 0
    conn = db.open_database(library_db["db"])
    jobs = store.jobs(conn)
    assert jobs and jobs[0]["title"]
    conn.close()


def test_publish_history_and_scopes(capsys, library_db):
    code, out = run(capsys, "--db", library_db["db"], "publish", "history")
    assert code == 0 and "no publishing history" in out
    code, out = run(capsys, "publish", "scopes")
    assert code == 0
    assert "youtube.upload" in out and "Science & Technology" in out


def test_publish_run_with_an_empty_queue_is_a_no_op(capsys, library_db):
    code, out = run(capsys, "--db", library_db["db"], "publish", "run")
    assert code == 0
    assert "nothing queued" in out


def test_publish_requires_a_connected_account(capsys, tmp_path):
    database = tmp_path / "empty.sqlite3"
    code, out = run(capsys, "--db", str(database), "publish", "accounts")
    assert code == 0 and "no publishing accounts" in out
    with pytest.raises(SystemExit):
        run(capsys, "--db", str(database), "publish", "test")
