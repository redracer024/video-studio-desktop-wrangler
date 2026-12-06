"""Player controls: transport, seeking, volume, speed, loop, error states and navigation gating."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="PySide6 is an optional dependency (pip install -e .[ui])")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent, QWheelEvent  # noqa: E402
from PySide6.QtMultimedia import QMediaPlayer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from videostudio.ui.player import SPEEDS, VideoPlayer, format_time  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def pump(app, seconds: float = 0.1) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)


@pytest.fixture()
def player(qapp):
    widget = VideoPlayer()
    widget.resize(520, 640)
    widget.show()
    yield widget
    widget.stop()
    widget.close()
    widget.deleteLater()
    qapp.processEvents()


def test_time_formatting():
    assert format_time(0) == "0:00"
    assert format_time(65_000) == "1:05"
    assert format_time(3_725_000) == "1:02:05"


def test_speed_choices_are_the_documented_set(player):
    values = [player.speed_combo.itemData(i) for i in range(player.speed_combo.count())]
    assert values == list(SPEEDS)
    player.set_rate(1.5)
    assert player.player.playbackRate() == pytest.approx(1.5)
    assert player.speed_combo.currentData() == pytest.approx(1.5)


def test_volume_and_mute(player):
    player.set_volume(45)
    assert player.player.audioOutput().volume() == pytest.approx(0.45, abs=0.02)
    assert player.mute_button.text() == "🔊"
    player.toggle_mute()
    assert player.player.audioOutput().isMuted() is True
    assert player.mute_button.text() == "🔇"
    player.toggle_mute()
    assert player.player.audioOutput().isMuted() is False


def test_loop_sets_infinite_loops(player):
    player.loop_button.setChecked(True)
    assert player.player.loops() == -1
    player.loop_button.setChecked(False)
    assert player.player.loops() != -1


def test_end_of_media_requests_the_next_clip(player):
    requests: list[bool] = []
    player.nextRequested.connect(lambda: requests.append(True))
    player.autoplay_button.setChecked(True)
    player._media_status(QMediaPlayer.EndOfMedia)
    assert requests == [True]

    requests.clear()
    player.loop_button.setChecked(True)
    player._media_status(QMediaPlayer.EndOfMedia)
    assert requests == [], "looping must not skip to the next clip"


def test_missing_file_shows_an_error_instead_of_a_black_screen(player, tmp_path):
    player.set_source(tmp_path / "does-not-exist.mp4")
    assert player.notice.isVisible()
    assert "File not found" in player.notice.text()


def test_clicking_the_video_toggles_playback(player, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(player, "toggle_playback", lambda: calls.append("toggle"))
    QTest.mouseClick(player.video, Qt.LeftButton, pos=QPoint(20, 20))
    assert calls == ["toggle"]

    calls.clear()
    player.click_pauses = False
    QTest.mouseClick(player.video, Qt.LeftButton, pos=QPoint(20, 20))
    assert calls == [], "with click-to-pause disabled a click must not stop playback"


def test_wheel_navigates_only_when_focused(player, monkeypatch):
    events: list[int] = []
    player.wheelNavigated.connect(events.append)
    player.navigation_enabled = True
    # Offscreen windows are never "active", so focus is asserted deterministically.
    monkeypatch.setattr(VideoPlayer, "hasFocus", lambda self: False)
    event = QWheelEvent(
        QPointF(10, 10),
        QPointF(10, 10),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(player.video, event)
    assert events == [], "a wheel over an unfocused player must scroll the page instead"

    monkeypatch.setattr(VideoPlayer, "hasFocus", lambda self: True)
    event2 = QWheelEvent(
        QPointF(10, 10),
        QPointF(10, 10),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(player.video, event2)
    assert events == [1]

    player.navigation_enabled = False
    QApplication.sendEvent(player.video, event2)
    assert events == [1], "navigation mode off must keep the wheel for scrolling"


def test_controls_reappear_on_mouse_move(player):
    player._fade_out()
    player.show_controls()
    assert player.controls.isVisible()
    assert player._opacity.opacity() == pytest.approx(1.0)


def test_seek_slider_click_emits_a_seek(player):
    player.seek_slider.setRange(0, 100_000)
    player.seek_slider.resize(300, 12)
    seen: list[int] = []
    player.seek_slider.seekRequested.connect(seen.append)
    QTest.mouseClick(player.seek_slider, Qt.LeftButton, pos=QPoint(150, 6))
    assert seen and 40_000 < seen[0] < 60_000


def test_poster_covers_the_black_gap_until_playback(player, qapp):
    from PySide6.QtGui import QPixmap

    pixmap = QPixmap(64, 96)
    pixmap.fill()
    player.set_poster(pixmap)
    assert player.poster.isVisible(), "a poster is shown while the clip is not playing"
    assert player.poster.pixmap() is not None and not player.poster.pixmap().isNull()
    player.clear_poster()
    assert player.poster.isHidden()
    player.set_poster(pixmap)
    player.set_source("/nonexistent/clip.mp4", autoplay=False)
    assert player.poster.isHidden(), "a new source must not keep the previous clip's poster"


def test_viewer_poster_arrives_from_the_thumbnail_cache(player, tmp_path):
    from PySide6.QtGui import QPixmap

    from videostudio.ui.viewer_page import ViewerPage

    page = ViewerPage.__new__(ViewerPage)  # no app state needed for this signal path
    page.player_widget = player
    page._poster_path = "/clips/poster-me.mp4"
    poster = tmp_path / "poster.jpg"
    pixmap = QPixmap(48, 84)
    pixmap.fill()
    assert pixmap.save(str(poster))

    page._poster_ready("/clips/other.mp4", str(poster))
    assert player.poster.isHidden(), "a stale poster must not be shown"
    page._poster_ready("/clips/poster-me.mp4", str(poster))
    assert player.poster.isVisible()
    page._poster_ready("/clips/poster-me.mp4", "")
    assert player.poster.isVisible(), "a missing cache file keeps whatever is already shown"


def test_player_plays_a_real_clip(qapp, player, clip_factory):
    clip = clip_factory("player_playback", 2.0)
    player.set_source(clip)
    deadline = time.time() + 8
    while time.time() < deadline:
        qapp.processEvents()
        if player.player.position() > 0 or player.player.errorString():
            break
        time.sleep(0.02)
    if player.player.errorString():
        pytest.skip(f"this machine's Qt multimedia backend cannot decode the clip: {player.player.errorString()}")
    assert player.player.position() > 0
    assert player.player.duration() > 0
    player.seek_relative(500)
    assert player.player.position() > 0
    player.toggle_playback()
    pump(qapp, 0.2)
    assert player.is_playing() is False
