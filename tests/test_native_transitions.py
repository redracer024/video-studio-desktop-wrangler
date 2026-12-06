"""Native FFmpeg transition discovery: parsing, caching and availability gating.

These tests never assume a particular FFmpeg build beyond "it is installed": the parser is
exercised against captured help text, and the live checks are skipped when FFmpeg is missing.
"""

from __future__ import annotations

import json

import pytest

from videostudio import transitions, xfade_native
from videostudio.paths import require_toolchain

#: A trimmed but structurally faithful copy of ``ffmpeg -h filter=xfade``.
SAMPLE_HELP = """Filter xfade
  Cross fade one video with another video.
    slice threading supported
    Inputs:
       #0: main (video)
       #1: xfade (video)
    Outputs:
       #0: default (video)
xfade AVOptions:
   transition        <int>        ..FV....... set cross fade transition (from -1 to 6) (default fade)
     custom          -1           ..FV....... custom transition
     fade            0            ..FV....... fade transition
     wipeleft        1            ..FV....... wipe left transition
     circleopen      19           ..FV....... circleopen transition
     brandnew        99           ..FV....... a transition we have never seen
   duration          <duration>   ..FV....... set cross fade duration (default 1)
   offset            <duration>   ..FV....... set cross fade start relative to first input stream (default 0)
   expr              <string>     ..FV....... set expression for custom transition
"""


def test_parser_reads_names_and_skips_non_transitions():
    rows = xfade_native.parse_help(SAMPLE_HELP)
    assert [row.name for row in rows] == ["fade", "wipeleft", "circleopen", "brandnew"]
    # ``custom`` is an expression escape hatch, not a ready-made effect.
    assert "custom" not in {row.name for row in rows}
    # duration/offset/expr are typed differently and must not leak in.
    assert {"duration", "offset", "expr"}.isdisjoint({row.name for row in rows})
    # Integer ids survive so callers can compare against the build's option range.
    assert rows[2].value == 19


def test_parser_curates_known_names_and_labels_the_rest():
    rows = {row.name: row for row in xfade_native.parse_help(SAMPLE_HELP)}
    assert rows["fade"].category == "fades"
    assert rows["wipeleft"].category == "wipes"
    assert rows["fade"].label == "Cross-fade"
    # An unknown name is still usable, just filed under "other" with a generated label.
    assert rows["brandnew"].category == "other"
    assert rows["brandnew"].label == "Brandnew"


def test_parser_stops_at_the_next_option_block():
    rows = xfade_native.parse_help(
        "   transition        <int>        ..FV....... set cross fade transition\n"
        "     fade            0            ..FV....... fade transition\n"
        "   duration          <duration>   ..FV....... set cross fade duration\n"
        "     shouldnottake   5            ..FV....... not a transition name\n"
    )
    assert [row.name for row in rows] == ["fade"]


def test_empty_or_unrelated_help_yields_nothing():
    assert xfade_native.parse_help("") == []
    assert xfade_native.parse_help("Filter scale\n   width <int> ..FV....... output width\n") == []


def test_discovery_is_cached_and_invalidated_by_the_build_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(xfade_native, "cache_path", lambda: tmp_path / "native.json")
    rows = xfade_native.discover(refresh=True)
    if not rows:
        pytest.skip("ffmpeg with the xfade filter is not available")
    payload = json.loads((tmp_path / "native.json").read_text())
    assert payload["fingerprint"]
    assert [row["name"] for row in payload["transitions"]] == [row.name for row in rows]
    # A different build fingerprint must not reuse the old cache.
    (tmp_path / "native.json").write_text(
        json.dumps({"fingerprint": "stale-build", "transitions": []})
    )
    assert xfade_native.discover() != [] or xfade_native._read_cache("stale-build") is None


@pytest.mark.ffmpeg
def test_live_discovery_matches_the_build():
    tools = require_toolchain()
    rows = xfade_native.discover(tools, refresh=True)
    assert len(rows) >= 40, "the installed FFmpeg should expose the standard xfade set"
    names = {row.name for row in rows}
    for expected in ("fade", "wipeleft", "slideright", "circleopen", "coverdown", "revealup"):
        assert expected in names
    assert xfade_native.supports("fade", tools)
    assert not xfade_native.supports("definitely-not-a-transition", tools)


@pytest.mark.ffmpeg
def test_catalogue_only_offers_what_this_build_can_render():
    names = transitions.native_names(refresh=True)
    assert names, "native discovery found nothing; check the FFmpeg install"
    for entry in transitions.items():
        assert entry.available, f"{entry.key} is offered but reported unavailable"
        if entry.engine == "xfade":
            assert set(entry.xfade.values()) <= names, entry.key


def test_unavailable_effects_are_hidden_from_browsing(monkeypatch):
    monkeypatch.setattr(transitions, "_NATIVE_NAMES", {"fade"})
    browse = {entry.key for entry in transitions.items()}
    # wipe maps to wipeleft/wiperight/... which this fake build does not have.
    assert "wipe" not in browse
    assert "fade" in browse
    # Compose effects need no native name and stay available.
    assert "whip" in browse
    wipe = transitions.TRANSITIONS["wipe"]
    assert wipe.available is False
    assert "no xfade" in wipe.unavailable_reason


def test_legacy_prefixed_keys_still_resolve():
    legacy = transitions.get("xf_wipebl")
    assert legacy.key == "wipebl"
    assert transitions.exists("xf_wipebl")
    assert transitions.get("xf_wipebl").label == transitions.get("wipebl").label


def test_every_entry_declares_supported_parameters():
    for entry in transitions.TRANSITIONS.values():
        params = entry.parameters
        if entry.engine == "cut":
            assert params == ()
            continue
        assert "duration" in params
        assert ("direction" in params) is entry.directional


def test_native_summary_reports_categories():
    summary = transitions.native_summary()
    assert summary["available"] in (True, False)
    if summary["available"]:
        assert summary["count"] == sum(summary["by_category"].values())
