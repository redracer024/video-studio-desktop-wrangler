from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------------------------
# Isolation guards. They run before any test module imports Qt or touches the app directories.
#
# * Nothing is ever shown on the developer's desktop. Qt renders into the ``offscreen`` platform
#   plugin, or into a virtual X server started by ``xvfb-run`` when a test needs real X11. The
#   live ``DISPLAY`` (typically :0) is dropped from the environment, so a test window cannot
#   flash over the user's work even if a helper forgets to pass a platform.
# * The catalogue, publishing settings and credential store all point at a temporary session
#   directory, so a test run can never read, write or migrate the real library.
# ---------------------------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent))
from audio_isolation import silence_audio  # noqa: E402
from display_isolation import enforce_isolated_window_system  # noqa: E402

TEST_QT_PLATFORM = enforce_isolated_window_system()
# Playback tests use clips with a 440 Hz tone; route them to a null ALSA device so the suite can
# never beep on the machine running it. The application's own audio path is untouched.
silence_audio()

from videostudio import db  # noqa: E402
from videostudio.paths import toolchain  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def isolated_app_dirs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Redirect data/config/cache to a throwaway directory for the whole session."""
    root = tmp_path_factory.mktemp("appdirs")
    for name, variable in (
        ("config", "VIDEO_STUDIO_CONFIG_DIR"),
        ("data", "VIDEO_STUDIO_DATA_DIR"),
        ("cache", "VIDEO_STUDIO_CACHE_DIR"),
    ):
        target = root / name
        target.mkdir(parents=True, exist_ok=True)
        os.environ[variable] = str(target)
    yield root


def test_isolation_guards_are_active(isolated_app_dirs: Path) -> None:
    """The suite itself proves it cannot draw on the desktop or write to the real library."""
    from display_isolation import HEADLESS_PLATFORMS, display_number, virtual_x_displays

    platform = os.environ.get("QT_QPA_PLATFORM", "")
    if platform in HEADLESS_PLATFORMS:
        assert "DISPLAY" not in os.environ, "a headless run must not keep a handle on the live display"
    else:
        number = display_number(os.environ.get("DISPLAY"))
        assert number in virtual_x_displays(), (
            f"tests are drawing on {os.environ.get('DISPLAY')!r}, which is not a virtual X server"
        )
    from videostudio import paths
    from videostudio.publish import secrets
    from videostudio.publish import settings as publish_settings

    assert str(paths.data_dir()).startswith(str(isolated_app_dirs))
    assert str(paths.config_dir()).startswith(str(isolated_app_dirs))
    assert str(paths.cache_dir()).startswith(str(isolated_app_dirs))
    # Everything a test run could write: the catalogue, saved publishing settings (chunk size,
    # quota guard, last channel) and the local credential store.
    assert str(paths.default_db_path()).startswith(str(isolated_app_dirs))
    assert str(publish_settings.settings_path()).startswith(str(isolated_app_dirs))
    assert str(secrets.FileStore().path).startswith(str(isolated_app_dirs))

    from audio_isolation import audio_is_silenced

    assert audio_is_silenced(), "tests must not be able to reach the developer's sound server"

REAL_DATA_CANDIDATES = (
    Path.home() / "Downloads" / "BodySignal_Agnes_101_Batch",
    Path.home() / "cure yourlife" / "cure-your-life-" / ".local" / "video-scan-root",
)


def _ffmpeg() -> str:
    tc = toolchain()
    if not tc.available:
        pytest.skip("ffmpeg/ffprobe not available")
    return tc.ffmpeg


def real_data_root() -> Path | None:
    for candidate in REAL_DATA_CANDIDATES:
        if candidate.is_dir():
            return candidate
    return None


@pytest.fixture(scope="session")
def ffmpeg_bin() -> str:
    return _ffmpeg()


@pytest.fixture()
def conn(tmp_path: Path):
    connection = db.open_database(tmp_path / "test.sqlite3")
    yield connection
    connection.close()


@pytest.fixture(scope="session")
def clip_factory(tmp_path_factory: pytest.TempPathFactory):
    """Create small, valid H.264/AAC clips for render and import tests."""
    cache = tmp_path_factory.mktemp("media")
    made: dict[tuple, Path] = {}

    def make(
        name: str,
        duration: float = 2.0,
        size: tuple[int, int] = (320, 568),
        color: str = "navy",
        audio: bool = True,
        fps: int = 30,
    ) -> Path:
        key = (name, duration, size, color, audio, fps)
        if key in made:
            return made[key]
        target = cache / f"{name}.mp4"
        if not target.exists():
            args = [
                _ffmpeg(),
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s={size[0]}x{size[1]}:r={fps}",
            ]
            if audio:
                args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
            args += ["-t", str(duration), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
            if audio:
                args += ["-c:a", "aac", "-shortest"]
            args += [str(target)]
            subprocess.run(args, check=True, capture_output=True, timeout=120)
        made[key] = target
        return target

    return make


@pytest.fixture(scope="session")
def silent_clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("silent") / "silent.mp4"
    subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x568:r=30",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(target),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    return target


@pytest.fixture(scope="session")
def real_root() -> Path:
    root = real_data_root()
    if root is None:
        pytest.skip("real Agnes batch folders not present on this machine")
    return root


@pytest.fixture(scope="session")
def real_library(tmp_path_factory: pytest.TempPathFactory):
    """Import the full real Agnes dataset once per session (read-only) for acceptance tests."""
    from types import SimpleNamespace

    from videostudio import importer

    root = real_data_root()
    if root is None:
        pytest.skip("real Agnes batch folders not present on this machine")
    workdir = tmp_path_factory.mktemp("real_library")
    connection = db.open_database(workdir / "library.sqlite3")
    project = db.get_or_create_project(connection, "BodySignal")
    root_row = db.add_root(connection, project["id"], root)
    options = importer.ImportOptions(project_id=project["id"], workers=3)
    stats = importer.Importer(connection, options).run(root_row["id"])
    namespace = SimpleNamespace(conn=connection, project=project, stats=stats, root=root, root_id=root_row["id"])
    yield namespace
    connection.close()


@pytest.fixture()
def synthetic_batch(tmp_path: Path, clip_factory) -> dict[str, Path]:
    """A batch folder with all three export shapes plus media, including edge cases."""
    root = tmp_path / "batch_alpha"
    root.mkdir()
    downloads = root / "downloaded_videos" / "white-knight"
    downloads.mkdir(parents=True)

    prompts = (
        "WK-01 THE DRAWBRIDGE | Exactly 10 seconds, a knight lowers the drawbridge. no music.\n"
        "WK-02 THE MOAT | Exactly 10 seconds, the knight inspects a suspicious moat. no music.\n"
        "WK-03 [ID: wk-b03-p01] THE PARAPET | Exactly 10 seconds, the knight yells at clouds.\n"
        "WK-04 SILENT VARIANTS | Exactly 10 seconds, a variant run without audio.\n"
    )
    (root / "prompts.txt").write_text(prompts, encoding="utf-8")

    completed = (
        "Prompt 1: WK-01 THE DRAWBRIDGE | Exactly 10 seconds, a knight lowers the drawbridge. no music.\n"
        "Task ID: task_AAAA1111aaaa1111\n"
        "URL: https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_AAAA1111aaaa1111.mp4\n"
        "\n"
        "Prompt 2: [wk-b02-p01] WK-02 THE MOAT | Exactly 10 seconds, the knight inspects a suspicious moat.\n"
        "Task ID: task_BBBB2222bbbb2222\n"
        "URL: https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_BBBB2222bbbb2222.mp4\n"
        "\n"
        "Prompt 3: [wk-b03-p01] WK-03 THE PARAPET | Exactly 10 seconds, the knight yells at clouds.\n"
        "Task ID: task_CCCC3333cccc3333\n"
        "URL: https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_CCCC3333cccc3333.mp4\n"
        "\n"
        "Prompt 5: WK-05 NEVER FINISHED | Exactly 10 seconds, this run expired before download.\n"
        "Task ID: task_DDDD4444dddd4444\n"
        "URL: https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_DDDD4444dddd4444.mp4\n"
    )
    (root / "completed_videos.txt").write_text(completed, encoding="utf-8")

    state = {
        "1": {
            "prompt": "WK-01 THE DRAWBRIDGE | Exactly 10 seconds, a knight lowers the drawbridge. no music.",
            "id": "task_AAAA1111aaaa1111",
            "status": "completed",
            "url": "https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_AAAA1111aaaa1111.mp4",
        },
        "2": {
            "prompt": "WK-02 THE MOAT | Exactly 10 seconds, the knight inspects a suspicious moat.",
            "id": "task_BBBB2222bbbb2222",
            "status": "completed",
            "url": "https://platform-outputs.agnes-ai.space/videos/agnes-video-2.5/task_BBBB2222bbbb2222.mp4",
        },
        "3": {
            "prompt": "WK-03 [ID: wk-b03-p01] THE PARAPET | Exactly 10 seconds, the knight yells at clouds.",
            "id": "task_CCCC3333cccc3333",
            "status": "in_progress",
        },
        "4": {
            "prompt": "WK-04 SILENT VARIANTS | Exactly 10 seconds, a variant run without audio.",
            "id": "task_EEEE5555eeee5555",
            "status": "failed",
            "error": "content filter",
        },
        "6": {
            "prompt": "WK-06 PENDING ONLY | Exactly 10 seconds, not started yet.",
        },
    }
    (root / "batch_state.json").write_text(__import__("json").dumps(state), encoding="utf-8")

    # media: named with the downloader convention, plus a partial download and a stray clip
    shutil.copyfile(clip_factory("alpha1", 2.0), downloads / "batch3__prompt-001__wk-b01.mp4")
    shutil.copyfile(clip_factory("alpha2", 2.0, color="green"), downloads / "batch3__prompt-002__wk-b02-p01.mp4")
    shutil.copyfile(clip_factory("alpha3", 2.0, color="maroon"), downloads / "Prompt 003 - wk-b03-p01 - Knight.mp4")
    shutil.copyfile(clip_factory("alpha4", 2.0, color="olive"), downloads / "stray_clip_without_prompt.mp4")
    (downloads / "batch3__prompt-004__partial.mp4.part").write_bytes(b"not a video yet")
    # identical copy of clip 1 to exercise duplicate detection
    shutil.copyfile(downloads / "batch3__prompt-001__wk-b01.mp4", downloads / "duplicate_of_001.mp4")
    return {"root": root, "downloads": downloads, "prompts": root / "prompts.txt", "completed": root / "completed_videos.txt"}
