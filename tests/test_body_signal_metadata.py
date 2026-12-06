from __future__ import annotations

import json
from pathlib import Path

import pytest

from videostudio import agnes, db, importer, library

REAL_PROMPT = (
    "[boundary-less-one-b01-p01-v03] Pattern: Boundary Less One | Guide: Brutal | "
    "Chapter 1: The Unfinished-Question Yes (The Receptionist) | Part 1. Labels are production "
    'metadata. Create one 10-second animated video with synchronized English audio. Visual '
    'direction: A hare begins "Would you be willing to—" and the retriever answers "Absolutely!".'
)


def test_structured_fields_are_extracted() -> None:
    meta = agnes.parse_prompt_metadata(REAL_PROMPT)
    assert meta["pattern"] == "Boundary Less One"
    assert meta["guide"] == "Brutal"
    assert meta["chapter"] == "Ch.1 The Unfinished-Question Yes (The Receptionist)"
    assert meta["part"] == "1"


def test_title_prefers_chapter_over_metadata_header() -> None:
    entry = agnes.PromptEntry(prompt_text=REAL_PROMPT, bracketed_id="boundary-less-one-b01-p01-v03")
    agnes.apply_metadata(entry)
    assert entry.title == "Ch.1 The Unfinished-Question Yes (The Receptionist) · Part 1"
    assert entry.pattern == "Boundary Less One"
    assert entry.guide == "Brutal"
    assert "Pattern:" not in entry.title


BLOB_PROMPT = (
    "[hypervigilant-one-b01-v01] Handbook: BodySignal — The Hypervigilant One; Brutal: The Radar "
    "That Reports Everything; Chapter 1: Audit the Room Instead of Attending It. Standalone "
    "fictional cartoon scene; physically include Klaxon, a fictional meerkat. Video: A person "
    "enters a quiet party. Audio: Speak the attributed dialogue with synchronized mouth movement."
)


def test_inline_blob_metadata_is_extracted() -> None:
    meta = agnes.parse_prompt_metadata(BLOB_PROMPT)
    assert meta["pattern"] == "Hypervigilant One"
    assert meta["guide"] == "Brutal"
    assert meta["chapter"] == "Ch.1 Audit the Room Instead of Attending It"

    entry = agnes.PromptEntry(prompt_text=BLOB_PROMPT)
    agnes.apply_metadata(entry)
    assert entry.bracketed_id == "hypervigilant-one-b01-v01"
    assert entry.title == "Ch.1 Audit the Room Instead of Attending It"


def test_recovery_blob_guide_is_detected() -> None:
    text = BLOB_PROMPT.replace("Brutal:", "Recovery:").replace("Chapter 1:", "Chapter 4:")
    entry = agnes.PromptEntry(prompt_text=text)
    agnes.apply_metadata(entry)
    assert entry.guide == "Recovery"
    assert entry.title.startswith("Ch.4 ")


def test_prompt_text_is_preserved_verbatim() -> None:
    entries, _ = agnes.parse_batch_state(json.dumps({"1": {"prompt": REAL_PROMPT}}))
    assert entries[0].prompt_text == REAL_PROMPT
    assert entries[0].pattern == "Boundary Less One"


def test_recovery_guide_and_missing_metadata() -> None:
    entry = agnes.PromptEntry(
        prompt_text="[x-01] Pattern: Hypervigilant One | Guide: Recovery | Chapter 2: The Radar That Reports Everything | Part 3",
        bracketed_id="x-01",
    )
    agnes.apply_metadata(entry)
    assert entry.guide == "Recovery"
    assert entry.title.startswith("Ch.2 The Radar")

    plain = agnes.PromptEntry(prompt_text="COVID-01 SIX FEET | Exactly 10 seconds, a parakeet screams.")
    agnes.apply_metadata(plain)
    assert plain.pattern == ""
    assert plain.title == "SIX FEET"


def test_import_persists_and_filters_pattern_and_guide(conn, tmp_path, clip_factory):
    root = tmp_path / "bs_batch"
    (root / "clips").mkdir(parents=True)
    (root / "batch_state.json").write_text(
        json.dumps(
            {
                "1": {
                    "prompt": REAL_PROMPT,
                    "id": "task_bs0000000000000001",
                    "status": "completed",
                    "url": "https://e.test/1.mp4",
                },
                "2": {
                    "prompt": "[hyper-one-b01] Pattern: Hypervigilant One | Guide: Recovery | Chapter 2: The Radar | Part 3. body",
                    "id": "task_bs0000000000000002",
                    "status": "completed",
                    "url": "https://e.test/2.mp4",
                },
            }
        ),
        encoding="utf-8",
    )
    import shutil

    shutil.copyfile(clip_factory("bs1", 2.0), root / "clips" / "boundary-less-one-b01-p01-v03.mp4")
    shutil.copyfile(clip_factory("bs2", 2.0, color="green"), root / "clips" / "hyper-one-b01.mp4")

    project = db.get_or_create_project(conn, "BodySignal")
    root_row = db.add_root(conn, project["id"], root)
    importer.Importer(conn, importer.ImportOptions(project_id=project["id"], workers=2)).run(root_row["id"])

    filt = library.AssetFilter(project_id=project["id"], guide="Brutal")
    rows = library.query(conn, filt)
    assert [r["filename"] for r in rows] == ["boundary-less-one-b01-p01-v03.mp4"]
    assert rows[0]["pattern"] == "Boundary Less One"
    assert library.title_fallback(rows[0]).startswith("Ch.1 The Unfinished-Question Yes")

    assert {name for name, _count in library.guides(conn, project["id"])} == {"Brutal", "Recovery"}
    assert ("Boundary Less One", 1) in library.patterns(conn, project["id"])
    chapter_rows = library.query(conn, library.AssetFilter(project_id=project["id"], chapter="Ch.2 The Radar"))
    assert len(chapter_rows) == 1


@pytest.mark.realdata
def test_real_prompts_expose_body_signal_metadata(real_root: Path) -> None:
    patterns: dict[str, int] = {}
    guides: dict[str, int] = {}
    chapters = 0
    for directory in real_root.iterdir():
        if not directory.is_dir() or not agnes.is_batch_dir(directory):
            continue
        manifest = agnes.parse_batch_directory(directory)
        for entry in manifest.entries:
            if entry.pattern:
                patterns[entry.pattern] = patterns.get(entry.pattern, 0) + 1
            if entry.guide:
                guides[entry.guide] = guides.get(entry.guide, 0) + 1
            if entry.chapter:
                chapters += 1
    assert patterns, "no Pattern: fields found in real prompts"
    assert guides, "no Guide: fields found in real prompts"
    assert chapters > 50
    assert sum(patterns.values()) > 100
