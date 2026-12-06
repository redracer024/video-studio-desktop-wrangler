from __future__ import annotations

import json
from pathlib import Path

import pytest

from videostudio import agnes

REAL_DATASET = Path.home() / "Downloads" / "BodySignal_Agnes_101_Batch"


def test_completed_videos_block_parsing() -> None:
    text = (
        "Prompt 7: COVID-04 MASK BETWEEN BITES | Exactly 10 seconds, a fish eats soup.\n"
        "Task ID: task_PIJ3SXBoj8866SNMK7qiZbcJLO8SaClq\n"
        "URL: https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_PIJ3SXBoj8866SNMK7qiZbcJLO8SaClq.mp4\n"
        "\n"
        "Prompt 8: [white-knight-b01] WK-01 DRAWBRIDGE | Exactly 10 seconds, a knight lowers a bridge.\n"
        "Task ID: task_BBBB2222bbbb2222\n"
        "URL: https://example.test/v.mp4\n"
    )
    entries, warnings = agnes.parse_completed_videos(text)
    assert not warnings
    assert [e.prompt_number for e in entries] == [7, 8]
    first, second = entries
    assert first.task_id == "task_PIJ3SXBoj8866SNMK7qiZbcJLO8SaClq"
    assert first.code == "COVID-04"
    assert first.code_family == "COVID"
    assert first.title == "MASK BETWEEN BITES"
    assert first.prompt_text.startswith("COVID-04 MASK BETWEEN BITES |")
    assert second.bracketed_id == "white-knight-b01"
    assert second.code == "WK-01"
    assert second.title == "DRAWBRIDGE"


def test_completed_videos_keeps_full_prompt_text() -> None:
    body = "COVID-01 SIX FEET | " + ("long dialogue " * 200)
    entries, _ = agnes.parse_completed_videos(f"Prompt 1: {body}\nTask ID: task_x\nURL: https://e.test/a.mp4\n")
    assert len(entries) == 1
    assert len(entries[0].prompt_text) > 2000
    assert entries[0].prompt_text.strip().endswith("long dialogue")


def test_bracketed_id_inside_prompt_body_is_captured() -> None:
    entries, _ = agnes.parse_batch_state(
        json.dumps({"1": {"prompt": "[ID: NK_01] Bleak missile silo. A goat speaks.", "status": "completed"}})
    )
    assert entries[0].bracketed_id == "NK_01"


def test_batch_state_statuses_and_errors() -> None:
    raw = {
        "1": {"prompt": "A-01 X | text", "id": "task_1", "status": "completed", "url": "https://e.test/1.mp4"},
        "2": {"prompt": "A-02 Y | text"},
        "3": {"prompt": "A-03 Z | text", "id": "task_3", "status": "failed", "error": "content filter"},
    }
    entries, warnings = agnes.parse_batch_state(json.dumps(raw))
    assert not warnings
    assert [e.status for e in entries] == ["completed", "", "failed"]
    assert entries[2].error == "content filter"
    assert entries[1].task_id == ""


def test_batch_state_invalid_json_does_not_raise() -> None:
    entries, warnings = agnes.parse_batch_state("{not json")
    assert entries == []
    assert warnings and "invalid json" in warnings[0]


def test_prompts_txt_one_per_line() -> None:
    text = "WK-01 DRAWBRIDGE | Exactly 10 seconds.\nWK-02 MOAT | Exactly 10 seconds.\n\n"
    entries, _ = agnes.parse_prompts_txt(text)
    assert [e.prompt_number for e in entries] == [1, 2]
    assert entries[0].code == "WK-01"


def test_prompts_txt_multiline_with_id_markers() -> None:
    text = (
        "Some intro narration that ends here.\n"
        "[ID: NK_01] Dimly lit silo. A goat speaks.\n"
        "Sound effects only.\n"
        "[ID: NK_02] Bleak square. Two statues argue.\n"
    )
    entries, _ = agnes.parse_prompts_txt(text)
    assert [e.bracketed_id for e in entries] == ["NK_01", "NK_02"]
    assert "goat speaks" in entries[0].prompt_text
    assert "statues argue" in entries[1].prompt_text


def test_merge_precedence_keeps_state_and_full_text() -> None:
    prompts = [agnes.PromptEntry(prompt_number=1, prompt_text="short text", sources={"prompts"})]
    state = [
        agnes.PromptEntry(
            prompt_number=1,
            task_id="task_abc",
            url="https://e.test/a.mp4",
            status="completed",
            prompt_text="short",
            sources={"batch_state"},
        )
    ]
    completed = [
        agnes.PromptEntry(
            prompt_number=1,
            task_id="task_abc",
            url="https://e.test/a.mp4",
            prompt_text="a much longer and more complete prompt body",
            sources={"completed_videos"},
        )
    ]
    merged, warnings = agnes.merge_entries(prompts + state + completed)
    assert not warnings
    assert len(merged) == 1
    assert merged[0].task_id == "task_abc"
    assert merged[0].status == "completed"
    assert merged[0].prompt_text.startswith("a much longer")


def test_merge_reports_duplicate_task_ids() -> None:
    entries = [
        agnes.PromptEntry(prompt_number=1, task_id="task_dup", sources={"batch_state"}),
        agnes.PromptEntry(prompt_number=2, task_id="task_dup", sources={"batch_state"}),
    ]
    merged, warnings = agnes.merge_entries(entries)
    assert len(merged) == 2
    assert any("duplicate task id" in w for w in warnings)


@pytest.mark.parametrize(
    "filename,number,has_task",
    [
        ("batch3__prompt-042__white-knight-b01-p01-v01.mp4", 42, False),
        ("Prompt 095 - trauma-bonder-r11-v03 - Moth.mp4", 95, False),
        ("prompt-007__task_aBcDeF123456.mp4", 7, True),
        ("random clip.mp4", None, False),
    ],
)
def test_media_hints(filename: str, number: int | None, has_task: bool) -> None:
    hints = agnes.media_hints(filename)
    assert hints.prompt_number == number
    assert bool(hints.task_ids) is has_task


def test_media_hints_extracts_downloader_tag() -> None:
    hints = agnes.media_hints("batch3__prompt-042__white-knight-b01-v01.mp4")
    assert hints.tag == "batch3"
    assert "white-knight-b01-v01" in hints.slug_tokens


def test_collection_for_skips_boilerplate_dirs() -> None:
    assert agnes.collection_for("downloaded_videos/white-knight-") == "white-knight"
    assert agnes.collection_for("downloaded_videos") == ""
    assert agnes.collection_for(".") == ""


def test_display_name_flattens_newline_folder_names() -> None:
    assert agnes.display_name("\n- THE LAST SUPPER\n- THE MOON LANDING") == "THE LAST SUPPER · THE MOON LANDING"
    assert agnes.display_name("New Folder 11") == "New Folder 11"


def test_partial_files_are_not_media() -> None:
    assert not agnes.is_media_file(Path("clip.mp4.part"))
    assert not agnes.is_media_file(Path(".hidden.mp4"))
    assert agnes.is_media_file(Path("clip.mp4"))


# ------------------------------------------------------------------ real exports
@pytest.mark.realdata
@pytest.mark.skipif(not REAL_DATASET.is_dir(), reason="real batch folders not present")
def test_real_batches_parse_without_losing_task_ids() -> None:
    batch_dirs = [p for p in REAL_DATASET.iterdir() if p.is_dir() and agnes.is_batch_dir(p)]
    assert len(batch_dirs) >= 8
    total_entries = 0
    for directory in batch_dirs:
        manifest = agnes.parse_batch_directory(directory)
        assert manifest.entries, f"no entries parsed from {directory.name!r}"
        total_entries += len(manifest.entries)
        numbered = [e.prompt_number for e in manifest.entries if e.prompt_number is not None]
        assert numbered == sorted(numbered), f"prompt order not preserved in {directory.name!r}"
        for entry in manifest.entries:
            assert entry.prompt_text, f"missing prompt text in {directory.name!r} #{entry.prompt_number}"
    assert total_entries > 1000


@pytest.mark.realdata
@pytest.mark.skipif(not REAL_DATASET.is_dir(), reason="real batch folders not present")
def test_real_completed_videos_have_urls_and_task_ids() -> None:
    files = [p for p in REAL_DATASET.rglob("completed_videos*.txt")]
    assert files
    seen = 0
    for path in files:
        entries, _ = agnes.parse_completed_videos(agnes.read_text(path))
        for entry in entries:
            assert entry.task_id.startswith("task_"), f"{path.name} prompt {entry.prompt_number} has no task id"
            assert entry.url.startswith("http"), f"{path.name} prompt {entry.prompt_number} has no url"
            assert entry.prompt_text
            seen += 1
    assert seen > 1000


@pytest.mark.realdata
@pytest.mark.skipif(not REAL_DATASET.is_dir(), reason="real batch folders not present")
def test_real_prompts_contain_bracketed_ids() -> None:
    with_brackets = 0
    for directory in REAL_DATASET.iterdir():
        prompts = directory / "prompts.txt" if directory.is_dir() else None
        if not prompts or not prompts.is_file():
            continue
        entries, _ = agnes.parse_prompts_txt(agnes.read_text(prompts))
        if any(e.bracketed_id for e in entries):
            with_brackets += 1
    assert with_brackets >= 1
