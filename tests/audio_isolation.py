"""Keep automated tests silent on the developer's speakers.

Playback tests use real generated clips, and those clips contain a 440 Hz test tone. Qt
Multimedia's FFmpeg backend hands that tone to the session's PipeWire/PulseAudio server, so a
headless test run was audibly beeping on the machine running it.

:func:`silence_audio` makes that impossible without touching the application:

* a throwaway ``asound.conf`` whose default PCM is ALSA's ``null`` device (audio is decoded and
  then discarded), selected through ``ALSA_CONFIG_PATH``;
* a dead ``PULSE_SERVER`` socket, a private ``PIPEWIRE_REMOTE``/``PIPEWIRE_RUNTIME_DIR`` and an
  isolated ``XDG_RUNTIME_DIR``, so no process can reach the live sound server;
* ``SDL_AUDIODRIVER=dummy`` and ``JACK_NO_START_SERVER=1`` for subprocesses that use those APIs.

The app itself keeps its normal audio path; only the test environment is redirected.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Mapping, MutableMapping

#: The ALSA configuration every test process (and its children) inherits.
ASOUND_CONF = """\
# Video Studio test harness: decode, then discard. Never touch the speakers.
pcm.!default {
    type null
}

pcm.null {
    type null
}

ctl.!default {
    type hw
    card 0
}
"""

#: Variables that must never point at the developer's live sound server.
LIVE_AUDIO_VARIABLES = ("PULSE_SERVER", "PULSE_COOKIE", "PIPEWIRE_REMOTE", "PIPEWIRE_RUNTIME_DIR")


def write_asound_conf(root: Path) -> Path:
    target = root / "asound.conf"
    target.write_text(ASOUND_CONF, encoding="utf-8")
    return target


def silence_audio(
    environ: MutableMapping[str, str] | None = None, *, root: Path | None = None
) -> Path:
    """Redirect every audio API used by the tests to a silent, private sink."""
    env = os.environ if environ is None else environ
    base = Path(root) if root is not None else Path(tempfile.mkdtemp(prefix="video-studio-audio-"))
    (base / "runtime").mkdir(parents=True, exist_ok=True)
    conf = write_asound_conf(base)

    env["ALSA_CONFIG_PATH"] = str(conf)
    env["XDG_RUNTIME_DIR"] = str(base / "runtime")
    # A socket path that does not exist: PulseAudio clients fail to connect and stay silent.
    env["PULSE_SERVER"] = f"unix:{base / 'no-pulse-server'}"
    env["PULSE_COOKIE"] = str(base / "no-pulse-cookie")
    env["PIPEWIRE_REMOTE"] = "video-studio-tests-no-server"
    env["PIPEWIRE_RUNTIME_DIR"] = str(base / "runtime")
    env["SDL_AUDIODRIVER"] = "dummy"
    env["JACK_NO_START_SERVER"] = "1"
    return conf


def audio_is_silenced(environ: Mapping[str, str] | None = None) -> bool:
    """True when the current environment cannot reach the developer's sound server."""
    env = os.environ if environ is None else environ
    conf = Path(env.get("ALSA_CONFIG_PATH", ""))
    if not conf.is_file() or "type null" not in conf.read_text(encoding="utf-8"):
        return False
    if env.get("SDL_AUDIODRIVER") != "dummy":
        return False
    pulse = env.get("PULSE_SERVER", "")
    if pulse and not pulse.startswith("unix:"):
        return False
    if pulse and Path(pulse.removeprefix("unix:")).exists():
        return False
    return env.get("PIPEWIRE_REMOTE") == "video-studio-tests-no-server"
