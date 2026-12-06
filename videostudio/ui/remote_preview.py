"""Shared remote preview: resolve a playable URL, check it, then play — and say what failed.

Every page that previews an R2 object (R2, Coverage, Identity review) goes through this helper so
the behaviour and the error messages are identical:

1. Resolve a *real* media URL with :func:`videostudio.playback.resolve_playback_source`. A
   configured public delivery domain is used when it is valid; otherwise a short-lived presigned
   GET URL is signed for the private bucket. API hostnames are never used.
2. Probe the URL in a worker thread with a two-byte range request. A missing object, an expired or
   forbidden signature, a non-media response and a network failure each produce their own message.
3. Only after the probe passes is the URL handed to the player. The source is reported as verified
   only when the player actually starts decoding it.
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QThread, Signal

from .. import playback
from .state import AppState


class _ProbeWorker(QThread):
    done = Signal(object)

    def __init__(self, url: str, parent=None) -> None:
        super().__init__(parent)
        self.url = url

    def run(self) -> None:  # noqa: D102 - QThread API
        try:
            result = playback.probe_url(self.url)
        except Exception as exc:  # noqa: BLE001 - probing must never crash the UI
            result = playback.ProbeResult(
                ok=False, kind="network", message=f"{type(exc).__name__}: {exc}"[:200]
            )
        self.done.emit(result)


class RemotePreview(QObject):
    """Resolve, verify and play one remote R2 object in a shared player."""

    status = Signal(str)
    failed = Signal(str, str)  # object key, human message
    verified = Signal(str)  # object key that actually played

    def __init__(self, player, state: AppState, settings_provider, parent=None) -> None:
        super().__init__(parent or player)
        self.player = player
        self.state = state
        self.settings_provider = settings_provider
        self._worker: _ProbeWorker | None = None
        self._key = ""
        self._url = ""
        self._source: playback.PlaybackSource | None = None
        self._verified: set[str] = set()
        try:
            player.playbackStarted.connect(self._on_started)
        except (AttributeError, RuntimeError):
            pass

    # ------------------------------------------------------------------ state
    @property
    def key(self) -> str:
        return self._key

    @property
    def source(self) -> playback.PlaybackSource | None:
        return self._source

    def is_verified(self, key: str) -> bool:
        return key in self._verified

    # ------------------------------------------------------------------ playback
    def load(self, key: str, *, autoplay: bool = True) -> bool:
        key = (key or "").strip()
        self._cancel_worker()
        self._key = key
        self._url = ""
        self._source = None
        if not key:
            self.player.show_error("Select a remote object first.")
            return False
        try:
            settings = self.settings_provider()
        except Exception as exc:  # noqa: BLE001 - settings must not block a clear message
            self.player.show_error(f"R2 settings could not be read: {exc}")
            return False
        try:
            source = playback.resolve_playback_source(settings, key)
        except playback.PlaybackError as exc:
            message = f"{exc.user_message()}\n{playback.failure_advice(exc.kind)}"
            self.player.stop()
            self.player.show_error(message)
            self.status.emit(f"{key}: {exc.kind}")
            self.failed.emit(key, message)
            return False
        self._source = source
        self._url = source.url
        self.player.stop()
        self.player.show_loading("Checking the remote object…")
        self.status.emit(f"{key} · {source.label}")
        worker = _ProbeWorker(source.url, self)
        self._worker = worker
        worker.done.connect(lambda result, k=key, s=source, auto=autoplay: self._probed(k, s, result, auto))
        worker.start()
        return True

    def _probed(self, key: str, source: playback.PlaybackSource, result, autoplay: bool) -> None:
        self._worker = None
        if key != self._key:
            return  # another object was chosen while this probe was in flight
        if not result.ok:
            message = f"{result.message or 'The remote object could not be opened.'}\n" \
                      f"{playback.failure_advice(result.kind)}"

            self.player.stop()
            self.player.show_error(message)
            self.status.emit(f"{key}: {result.kind or 'failed'}")
            self.failed.emit(key, message)
            return
        self.player.set_remote_source(source.url, autoplay=autoplay)
        suffix = source.label
        if source.warning:
            suffix += f" · public base ignored: {source.warning}"
        self.status.emit(f"{key} · {suffix}")

    def _on_started(self) -> None:
        if not self._key:
            return
        if self._key not in self._verified:
            self._verified.add(self._key)
            self.verified.emit(self._key)

    def stop(self) -> None:
        self._cancel_worker()
        self._key = ""
        self.player.stop()

    def _cancel_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            try:
                worker.done.disconnect()
            except (RuntimeError, TypeError):
                pass
            worker.wait(1500)

    def shutdown(self) -> None:
        self._cancel_worker()
        self.player.stop()


__all__ = ["RemotePreview"]
