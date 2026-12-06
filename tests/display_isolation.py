"""Make it impossible for the automated tests to draw on the developer's desktop.

Every Qt test in this project must render into a platform plugin nobody can see (``offscreen``)
or into a virtual X server nobody is looking at (``Xvfb``/``Xephyr``, e.g. started by
``xvfb-run``).  :func:`enforce_isolated_window_system` is applied by ``tests/conftest.py`` before
any test module imports Qt, and it *refuses* the session's live ``DISPLAY`` instead of falling
back to it -- a window that appears on :0 is a bug in the test harness, never a configuration
the harness may choose by accident.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Mapping, MutableMapping

#: Platform plugins that never open a window on a real screen.
HEADLESS_PLATFORMS = frozenset({"offscreen", "minimal", "vnc", "eglfs", "linuxfb"})

#: Executables that serve an X display that is not the user's desktop.
VIRTUAL_SERVER_EXECUTABLES = frozenset({"Xvfb", "Xephyr", "Xvnc", "Xdmx", "Xdummy"})

_DISPLAY_NUMBER = re.compile(r"^:(\d+)(?:\.\d+)?$")


def display_number(value: str | None) -> str | None:
    """``":99"`` / ``":99.0"`` -> ``"99"``; anything else (host:0, empty) -> ``None``."""
    if not value:
        return None
    match = _DISPLAY_NUMBER.match(value.strip())
    return match.group(1) if match else None


def virtual_x_displays(proc_root: Path = Path("/proc")) -> set[str]:
    """Display numbers served by a virtual X server, discovered from the process table."""
    numbers: set[str] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:  # not Linux, or /proc unavailable: nothing can be proven virtual
        return numbers
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode(errors="replace") for part in raw.split(b"\0") if part]
        if not argv:
            continue
        if Path(argv[0]).name not in VIRTUAL_SERVER_EXECUTABLES:
            continue
        for argument in argv[1:]:
            number = display_number(argument)
            if number is not None:
                numbers.add(number)
    return numbers


def isolated_platform(environ: Mapping[str, str] | None = None, *, proc_root: Path = Path("/proc")) -> str:
    """The Qt platform the tests may use: ``offscreen`` unless the display is provably virtual."""
    env = os.environ if environ is None else environ
    requested = (env.get("QT_QPA_PLATFORM") or "").strip().lower()
    if requested in HEADLESS_PLATFORMS:
        return requested
    number = display_number(env.get("DISPLAY"))
    if number is not None and number in virtual_x_displays(proc_root):
        # xvfb-run / Xephyr: a real X11 stack, but not the developer's screen.
        return requested or "xcb"
    return "offscreen"


def enforce_isolated_window_system(
    environ: MutableMapping[str, str] | None = None, *, proc_root: Path = Path("/proc")
) -> str:
    """Pin the Qt platform plugin for this process and return it.

    The live ``DISPLAY`` is dropped as well, so a stray ``QApplication`` created by a helper that
    bypasses this module still cannot reach the user's screen.
    """
    env = os.environ if environ is None else environ
    platform = isolated_platform(env, proc_root=proc_root)
    env["QT_QPA_PLATFORM"] = platform
    if platform in HEADLESS_PLATFORMS:
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
    return platform
