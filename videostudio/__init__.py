"""Video Studio: local-first catalog, review, assembly and export for generated video batches.

The engine (everything except :mod:`videostudio.ui`) is pure standard library plus the
``ffmpeg``/``ffprobe`` binaries, so it can be scripted, tested and later reused by a hosted
feed without a GUI installed.
"""

__version__ = "0.1.0"

APP_NAME = "Video Studio"
APP_SLUG = "video-studio"
