"""Regression tests: automated playback must be inaudible on the developer's machine.

The symptom was a repeating 440 Hz beep from the speakers during UI tests, because the generated
clips contain a test tone and Qt Multimedia sent it to the live PipeWire/PulseAudio server. The
harness now routes audio to ALSA's ``null`` device and a dead Pulse/PipeWire socket (see
``tests/audio_isolation.py``) while the application keeps its normal audio path.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audio_isolation import ASOUND_CONF, audio_is_silenced, silence_audio  # noqa: E402

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtCore import QUrl  # noqa: E402
from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def test_the_suite_environment_cannot_reach_the_sound_server():
    assert audio_is_silenced(), "the test suite must run with an isolated audio backend"
    assert "type null" in Path(os.environ["ALSA_CONFIG_PATH"]).read_text(encoding="utf-8")
    pulse = os.environ["PULSE_SERVER"].removeprefix("unix:")
    assert not Path(pulse).exists(), "PULSE_SERVER must not point at a live socket"
    assert os.environ["PIPEWIRE_REMOTE"] == "video-studio-tests-no-server"
    assert os.environ["SDL_AUDIODRIVER"] == "dummy"


def test_silencing_uses_a_null_pcm_and_never_the_user_socket(tmp_path):
    env: dict[str, str] = {"PULSE_SERVER": "unix:/run/user/1000/pulse/native"}
    conf = silence_audio(env, root=tmp_path)
    assert conf.read_text(encoding="utf-8") == ASOUND_CONF
    assert env["ALSA_CONFIG_PATH"] == str(conf)
    assert env["PULSE_SERVER"].startswith(f"unix:{tmp_path}")
    assert env["XDG_RUNTIME_DIR"] == str(tmp_path / "runtime")
    assert audio_is_silenced(env)


def test_no_real_audio_output_is_visible_to_qt(qapp):
    """Qt sees no output device, so nothing can be routed to the speakers."""
    devices = QMediaDevices.audioOutputs()
    assert devices == [], [device.description() for device in devices]
    assert QMediaDevices.defaultAudioOutput().isNull()


def test_application_audio_controls_are_not_disabled(qapp):
    """Only the environment is isolated: the player keeps its real volume/mute controls."""
    from videostudio.ui.player import VideoPlayer

    player = VideoPlayer()
    try:
        assert player.audio.volume() > 0, "the app must keep its normal output volume"
        assert player.audio.isMuted() is False
        player.toggle_mute()
        assert player.audio.isMuted() is True
        player.toggle_mute()
        assert player.audio.isMuted() is False
        player.set_volume(35)
        assert player.audio.volume() == pytest.approx(0.35)
        assert player.audio.isMuted() is False
    finally:
        player.stop()
        player.deleteLater()
        qapp.processEvents()


def test_a_tone_clip_plays_without_any_audio_device(qapp, clip_factory):
    """Playback still runs; the tone is decoded and discarded by the null device."""
    import time

    clip = clip_factory("tone", duration=1.0)
    player = QMediaPlayer()
    output = QAudioOutput()
    output.setVolume(0.8)
    player.setAudioOutput(output)
    errors: list[tuple[object, str]] = []
    player.errorOccurred.connect(lambda error, message: errors.append((error, message)))
    player.setSource(QUrl.fromLocalFile(str(clip)))
    player.play()
    # Loading the multimedia plugins can take a few seconds on a cold start.
    deadline = time.time() + 8.0
    while time.time() < deadline and player.mediaStatus() != QMediaPlayer.EndOfMedia:
        qapp.processEvents()
        time.sleep(0.02)
    qapp.processEvents()
    try:
        assert player.mediaStatus() == QMediaPlayer.EndOfMedia
        assert player.position() > 0
        assert errors == []
    finally:
        player.stop()
        player.deleteLater()
        qapp.processEvents()
