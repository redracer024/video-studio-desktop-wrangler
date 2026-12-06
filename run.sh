#!/usr/bin/env bash
# Launch Video Studio, creating the virtualenv on first use.
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -x .venv/bin/python ]]; then
    echo "Creating virtualenv…"
    python3 -m venv .venv
fi

if ! .venv/bin/python -c "import PySide6" >/dev/null 2>&1; then
    echo "Installing Video Studio with the desktop UI…"
    .venv/bin/pip install --quiet --upgrade pip
    .venv/bin/pip install --quiet -e '.[ui,publish]'
fi

if ! .venv/bin/python -c "import googleapiclient" >/dev/null 2>&1; then
    echo "Installing the YouTube publishing extras…"
    .venv/bin/pip install --quiet -e '.[publish]'
fi

if ! command -v ffmpeg >/dev/null 2>&1 && [[ -z "${VIDEO_STUDIO_FFMPEG_BIN:-}" ]]; then
    echo "warning: ffmpeg not found on PATH; probing and rendering will fail." >&2
fi

exec .venv/bin/video-studio-ui "$@"
