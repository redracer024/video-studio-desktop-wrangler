"""Video player widget: transport controls, seeking, speed, loop, fullscreen.

The player keeps vertical clips undistorted: ``QVideoWidget`` letterboxes the picture inside the
stage, it never stretches it. Controls live in an overlay that fades out while playback runs and
comes back on mouse movement, so the frame stays clean without hiding the controls away.

Mouse wheel is reserved for clip navigation *only* when the widget has focus and
``navigation_enabled`` is set; otherwise the event is ignored so a surrounding page can scroll.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QPropertyAnimation, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from . import theme

SPEEDS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)
CONTROL_TIMEOUT_MS = 2200


def format_time(ms: int) -> str:
    if ms <= 0:
        return "0:00"
    seconds = int(ms // 1000)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


class SeekSlider(QSlider):
    """A slider that seeks on click and scrubs while the button is held."""

    seekRequested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Horizontal, parent)
        self.setRange(0, 0)
        self.setSingleStep(1000)
        self.setPageStep(5000)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Click or drag to seek. Clicking here never changes the clip.")

    def _value_at(self, x: float) -> int:
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), int(x), max(1, self.width()))

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.LeftButton:
            self.setSliderDown(True)
            value = self._value_at(event.position().x())
            self.setValue(value)
            self.seekRequested.emit(value)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self.isSliderDown():
            value = self._value_at(event.position().x())
            self.setValue(value)
            self.seekRequested.emit(value)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self.isSliderDown():
            self.setValue(self._value_at(event.position().x()))
            self.seekRequested.emit(self.value())
            self.setSliderDown(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class VideoPlayer(QWidget):
    nextRequested = Signal()
    fullscreenChanged = Signal(bool)
    wheelNavigated = Signal(int)  # -1 back, +1 forward
    #: Emitted once a source actually decodes and plays. Remote previews only count as verified
    #: after this fires, never because a URL looked plausible.
    playbackStarted = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Player")
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(260, 240)

        self.click_pauses = True
        self.navigation_enabled = True
        self._path = ""
        self._scrubbing = False
        self._fullscreen = False
        self._duration = 0
        self._available = True
        self._poster_source = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        stage = QWidget()
        stage.setObjectName("Stage")
        stage.setStyleSheet("background:#000000;")
        stage.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        grid = QGridLayout(stage)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)

        self.video = QVideoWidget()
        self.video.setStyleSheet("background:#000000;")
        self.video.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.video.setMouseTracking(True)
        self.video.installEventFilter(self)
        grid.addWidget(self.video, 0, 0)

        # A poster frame covers the black gap between opening a file and its first decoded frame,
        # and keeps the viewer looking like the clip does at rest.
        self.poster = QLabel(alignment=Qt.AlignCenter)
        self.poster.setStyleSheet("background:#000000;")
        self.poster.setScaledContents(False)
        self.poster.setVisible(False)
        grid.addWidget(self.poster, 0, 0)

        self.notice = QLabel("", alignment=Qt.AlignCenter)
        self.notice.setWordWrap(True)
        self.notice.setStyleSheet("background: rgba(0,0,0,0.72); color:#e8e9f0; padding:14px;")
        self.notice.setVisible(False)
        grid.addWidget(self.notice, 0, 0)

        self.controls = QFrame()
        self.controls.setObjectName("Overlay")
        self.controls.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        controls_layout = QVBoxLayout(self.controls)
        controls_layout.setContentsMargins(12, 8, 12, 10)
        controls_layout.setSpacing(6)

        seek_row = QHBoxLayout()
        self.seek_slider = SeekSlider()
        self.seek_slider.seekRequested.connect(self._seek_to)
        seek_row.addWidget(self.seek_slider, 1)
        controls_layout.addLayout(seek_row)

        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setObjectName("Meta")
        controls_layout.addWidget(self.time_label)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.back_button = QPushButton("−5s")
        self.back_button.setToolTip("Back 5 seconds (J)")
        self.back_button.clicked.connect(lambda: self.seek_relative(-5000))
        row.addWidget(self.back_button)

        self.play_button = QPushButton("▶")
        self.play_button.setObjectName("Primary")
        self.play_button.setToolTip("Play / pause (Space)")
        self.play_button.setFixedWidth(52)
        self.play_button.clicked.connect(self.toggle_playback)
        row.addWidget(self.play_button)

        self.forward_button = QPushButton("+5s")
        self.forward_button.setToolTip("Forward 5 seconds (L)")
        self.forward_button.clicked.connect(lambda: self.seek_relative(5000))
        row.addWidget(self.forward_button)

        self.mute_button = QPushButton("🔇")
        self.mute_button.setToolTip("Mute / unmute (M)")
        self.mute_button.setFixedWidth(40)
        self.mute_button.clicked.connect(self.toggle_mute)
        row.addWidget(self.mute_button)

        self.volume_slider = QSlider(Qt.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(80)
        # Narrow windows (1366×768 with the sidebar) must not be forced into horizontal scroll by
        # the transport row, so the volume control shrinks before anything is clipped.
        self.volume_slider.setMinimumWidth(56)
        self.volume_slider.setMaximumWidth(96)
        self.volume_slider.setToolTip("Volume")
        self.volume_slider.valueChanged.connect(self.set_volume)
        row.addWidget(self.volume_slider)

        self.speed_combo = QComboBox()
        for speed in SPEEDS:
            self.speed_combo.addItem(f"{speed:g}×", speed)
        self.speed_combo.setCurrentIndex(SPEEDS.index(1.0))
        self.speed_combo.setToolTip("Playback speed")
        self.speed_combo.currentIndexChanged.connect(self._speed_changed)
        row.addWidget(self.speed_combo)

        self.loop_button = QPushButton("↻")
        self.loop_button.setCheckable(True)
        self.loop_button.setToolTip("Loop the current clip")
        self.loop_button.toggled.connect(self.set_loop)
        row.addWidget(self.loop_button)

        self.autoplay_button = QPushButton("⏭")
        self.autoplay_button.setCheckable(True)
        self.autoplay_button.setChecked(True)
        self.autoplay_button.setToolTip("Autoplay: play the next clip when this one ends")
        row.addWidget(self.autoplay_button)

        row.addStretch(1)
        self.fullscreen_button = QPushButton("⛶")
        self.fullscreen_button.setToolTip("Fullscreen (F, Esc to leave)")
        self.fullscreen_button.setFixedWidth(40)
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        row.addWidget(self.fullscreen_button)
        controls_layout.addLayout(row)
        grid.addWidget(self.controls, 0, 0, Qt.AlignBottom)

        root.addWidget(stage, 1)
        self._stage = stage
        stage.installEventFilter(self)

        self._opacity = QGraphicsOpacityEffect(self.controls)
        self._opacity.setOpacity(1.0)
        self.controls.setGraphicsEffect(self._opacity)
        self._fade = QPropertyAnimation(self._opacity, b"opacity", self)
        self._fade.setDuration(220)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(CONTROL_TIMEOUT_MS)
        self._hide_timer.timeout.connect(self._fade_out)

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(0.8)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.player.positionChanged.connect(self._position_changed)
        self.player.durationChanged.connect(self._duration_changed)
        self.player.playbackStateChanged.connect(self._state_changed)
        self.player.mediaStatusChanged.connect(self._media_status)
        self.player.errorOccurred.connect(self._error)

        for keys, slot in (
            ("Space", self.toggle_playback),
            ("K", self.toggle_playback),
            ("J", lambda: self.seek_relative(-5000)),
            ("L", lambda: self.seek_relative(5000)),
            ("M", self.toggle_mute),
            ("F", self.toggle_fullscreen),
            ("Escape", self._escape),
        ):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

        self._hide_timer.start()

    # ------------------------------------------------------------------ media
    @property
    def path(self) -> str:
        return self._path

    def set_poster(self, pixmap) -> None:
        """Show a still of the clip until playback paints a frame."""
        if pixmap is None or pixmap.isNull():
            self.clear_poster()
            return
        self._poster_source = pixmap
        self.poster.setVisible(True)
        self._fit_poster()

    def clear_poster(self) -> None:
        self._poster_source = None
        self.poster.clear()
        self.poster.setVisible(False)

    def _fit_poster(self) -> None:
        source = getattr(self, "_poster_source", None)
        if source is None or source.isNull() or not self.poster.isVisible():
            return
        size = self.poster.size()
        if size.width() < 8 or size.height() < 8:
            # The stage has not been laid out yet; keep the original so a later resize scales it.
            self.poster.setPixmap(source)
            return
        self.poster.setPixmap(source.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._fit_poster()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._fit_poster()

    def set_source(self, path: str | Path, *, autoplay: bool = True, loop: bool = False) -> None:
        self._path = str(path)
        self.controls.setEnabled(True)
        self.notice.setVisible(False)
        self.clear_poster()
        self.seek_slider.setRange(0, 0)
        self.time_label.setText("0:00 / 0:00")
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        if not Path(self._path).is_file():
            self.show_error(f"File not found: {self._path}")
            return
        self.show_loading("Loading…")
        self.player.setLoops(-1 if loop else 1)
        if autoplay:
            self.player.play()
        else:
            self.show_controls()

    def set_remote_source(self, url: str, *, autoplay: bool = True) -> None:
        """Play a remote http(s) URL (e.g. an R2 public playback URL)."""
        self._path = url
        self.controls.setEnabled(True)
        self.notice.setVisible(False)
        self.clear_poster()
        self.seek_slider.setRange(0, 0)
        self.time_label.setText("0:00 / 0:00")
        self.player.setSource(QUrl(url))
        self.show_loading("Loading…")
        self.player.setLoops(1)
        if autoplay:
            self.player.play()
        else:
            self.show_controls()

    def stop(self) -> None:
        self.player.stop()
        self._path = ""
        self.player.setSource(QUrl())

    def clear(self) -> None:
        self.stop()
        self.clear_poster()
        self.seek_slider.setRange(0, 0)
        self.time_label.setText("0:00 / 0:00")
        self.notice.setVisible(False)

    # ------------------------------------------------------------------ transport
    def is_playing(self) -> bool:
        return self.player.playbackState() == QMediaPlayer.PlayingState

    def play(self) -> None:
        self.player.play()

    def pause(self) -> None:
        self.player.pause()

    def toggle_playback(self) -> None:
        if self.is_playing():
            self.pause()
        else:
            self.play()
        self.show_controls()

    def seek_relative(self, delta_ms: int) -> None:
        target = max(0, min(self._duration or self.player.duration(), self.player.position() + delta_ms))
        self.player.setPosition(target)
        self.show_controls()

    def _seek_to(self, value: int) -> None:
        self._scrubbing = True
        self.player.setPosition(int(value))
        if not self.seek_slider.isSliderDown():
            self._scrubbing = False
        self.show_controls()

    def set_volume(self, value: int) -> None:
        self.audio.setVolume(max(0.0, min(1.0, value / 100.0)))
        if value > 0 and self.audio.isMuted():
            self.audio.setMuted(False)
        self._update_mute_button()
        if self.volume_slider.value() != value:
            self.volume_slider.setValue(value)

    def toggle_mute(self) -> None:
        self.audio.setMuted(not self.audio.isMuted())
        self._update_mute_button()
        self.show_controls()

    def _update_mute_button(self) -> None:
        muted = self.audio.isMuted() or self.audio.volume() == 0
        self.mute_button.setText("🔇" if muted else "🔊")
        self.mute_button.setToolTip("Unmute (M)" if muted else "Mute (M)")

    def set_rate(self, rate: float) -> None:
        self.player.setPlaybackRate(rate)
        index = self.speed_combo.findData(rate)
        if index >= 0 and self.speed_combo.currentIndex() != index:
            self.speed_combo.setCurrentIndex(index)

    def _speed_changed(self) -> None:
        rate = self.speed_combo.currentData()
        if rate:
            self.player.setPlaybackRate(float(rate))

    def set_loop(self, value: bool) -> None:
        self.player.setLoops(-1 if value else 1)
        if self.loop_button.isChecked() != value:
            self.loop_button.setChecked(value)

    @property
    def autoplay_next(self) -> bool:
        return self.autoplay_button.isChecked()

    # ------------------------------------------------------------------ states
    def show_loading(self, text: str = "Loading…") -> None:
        self.notice.setText(text)
        self.notice.setVisible(True)

    def show_error(self, message: str) -> None:
        self.notice.setText(message)
        self.notice.setVisible(True)
        self.controls.setEnabled(False)

    def clear_notice(self) -> None:
        self.notice.setVisible(False)
        self.controls.setEnabled(True)

    # ------------------------------------------------------------------ player signals
    def _position_changed(self, position: int) -> None:
        if not self.seek_slider.isSliderDown():
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(int(position))
            self.seek_slider.blockSignals(False)
        self.time_label.setText(f"{format_time(position)} / {format_time(self._duration)}")

    def _duration_changed(self, duration: int) -> None:
        self._duration = int(duration)
        self.seek_slider.setRange(0, max(0, self._duration))
        self.time_label.setText(f"{format_time(self.player.position())} / {format_time(self._duration)}")

    def _state_changed(self, state) -> None:
        playing = state == QMediaPlayer.PlayingState
        self.play_button.setText("❚❚" if playing else "▶")
        if playing:
            self.playbackStarted.emit()
        if playing:
            # The decoded frame replaces the poster as soon as playback starts.
            self.clear_poster()
        if playing:
            self._hide_timer.start()
        else:
            self.show_controls()

    def _media_status(self, status) -> None:
        if status in (
            QMediaPlayer.LoadingMedia,
            QMediaPlayer.StalledMedia,
            QMediaPlayer.BufferingMedia,
        ):
            self.show_loading("Loading…" if status == QMediaPlayer.LoadingMedia else "Buffering…")
        elif status in (QMediaPlayer.BufferedMedia, QMediaPlayer.LoadedMedia, QMediaPlayer.PlayingState):
            self.clear_notice()
        elif status == QMediaPlayer.InvalidMedia:
            message = self.player.errorString() or "the media could not be opened"
            self.show_error(f"Cannot play {Path(self._path).name}: {message}")
        elif status == QMediaPlayer.EndOfMedia:
            if self.loop_button.isChecked():
                self.player.setPosition(0)
                self.player.play()
            elif self.autoplay_button.isChecked():
                self.nextRequested.emit()
            else:
                self.show_controls()

    def _error(self, *_args) -> None:
        message = self.player.errorString() or "unknown playback error"
        self.show_error(f"Cannot play {Path(self._path).name}: {message}")

    # ------------------------------------------------------------------ controls visibility
    def show_controls(self) -> None:
        self._fade.stop()
        self.controls.setVisible(True)
        self._opacity.setOpacity(1.0)
        if self.is_playing():
            self._hide_timer.start()

    def _fade_out(self) -> None:
        if not self.is_playing() or self.seek_slider.isSliderDown():
            return
        if self.controls.underMouse() or self.controls.hasFocus():
            self._hide_timer.start()
            return
        self._fade.stop()
        self._fade.setStartValue(self._opacity.opacity())
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self._hide_if_faded)
        self._fade.start()

    def _hide_if_faded(self) -> None:
        try:
            self._fade.finished.disconnect(self._hide_if_faded)
        except (RuntimeError, TypeError):
            pass
        if self._opacity.opacity() <= 0.01 and not self.controls.underMouse():
            self.controls.setVisible(False)

    # ------------------------------------------------------------------ fullscreen
    def toggle_fullscreen(self) -> None:
        self.set_fullscreen(not self._fullscreen)

    def set_fullscreen(self, value: bool) -> None:
        self._fullscreen = value
        window = self.window()
        if value:
            window.showFullScreen()
        else:
            window.showNormal()
        self.fullscreenChanged.emit(value)
        self.show_controls()

    def _escape(self) -> None:
        if self._fullscreen:
            self.set_fullscreen(False)

    # ------------------------------------------------------------------ input
    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt API
        if event.type() == QEvent.MouseMove:
            self.show_controls()
            return False
        if event.type() == QEvent.MouseButtonPress and obj is self.video:
            self.setFocus(Qt.MouseFocusReason)
            if self.click_pauses and event.button() == Qt.LeftButton:
                self.toggle_playback()
                return True
        if event.type() == QEvent.Wheel and obj is self.video:
            if self.navigation_enabled and self.hasFocus():
                self.wheelNavigated.emit(-1 if event.angleDelta().y() > 0 else 1)
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def enterEvent(self, event) -> None:  # noqa: N802
        self.show_controls()
        super().enterEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self.navigation_enabled and self.hasFocus():
            self.wheelNavigated.emit(-1 if event.angleDelta().y() > 0 else 1)
            event.accept()
            return
        event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self.show_controls()
        super().mouseMoveEvent(event)

    def sizeHint(self) -> QSize:  # noqa: D102
        return QSize(540, 720)
