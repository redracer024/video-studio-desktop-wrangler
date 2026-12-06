"""Media probing, hashing, thumbnails and optional perceptual fingerprints.

Everything shells out to ``ffmpeg``/``ffprobe``; no Python media dependency is required.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .paths import Toolchain, require_toolchain

PROBE_TIMEOUT_S = 60


class MediaError(RuntimeError):
    pass


@dataclass
class MediaInfo:
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    vcodec: str = ""
    acodec: str = ""
    audio_channels: int | None = None
    sample_rate: int | None = None
    size_bytes: int | None = None
    rotation: int = 0
    container: str = ""
    bit_rate: int | None = None

    @property
    def has_audio(self) -> bool:
        return bool(self.acodec)

    @property
    def aspect_label(self) -> str:
        if not self.width or not self.height:
            return "?"
        target = self.width / self.height
        for label, value in (("9:16", 9 / 16), ("1:1", 1.0), ("16:9", 16 / 9), ("4:5", 0.8), ("4:3", 4 / 3)):
            if abs(target - value) < 0.03:
                return label
        return f"{self.width}x{self.height}"


def _run(args: list[str], timeout: int = PROBE_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def probe(path: Path | str, tools: Toolchain | None = None) -> MediaInfo:
    """Read stream/format metadata. Raises :class:`MediaError` for unreadable files."""
    tools = tools or require_toolchain()
    target = str(path)
    result = _run(
        [
            tools.ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            target,
        ]
    )
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "ffprobe failed").strip().splitlines()
        raise MediaError(message[-1] if message else "ffprobe failed")
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:  # pragma: no cover - ffprobe emits valid JSON or nothing
        raise MediaError(f"unreadable ffprobe output: {exc}") from exc
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    info = MediaInfo(container=str(fmt.get("format_name") or ""))
    duration = fmt.get("duration")
    if duration is None and video is not None:
        duration = video.get("duration")
    try:
        info.duration_s = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        info.duration_s = None
    try:
        info.size_bytes = int(fmt.get("size") or 0) or None
    except (TypeError, ValueError):
        info.size_bytes = None
    try:
        info.bit_rate = int(fmt.get("bit_rate") or 0) or None
    except (TypeError, ValueError):
        info.bit_rate = None
    if video is not None:
        info.vcodec = str(video.get("codec_name") or "")
        info.width = _as_int(video.get("width"))
        info.height = _as_int(video.get("height"))
        info.fps = _parse_rate(video.get("avg_frame_rate")) or _parse_rate(video.get("r_frame_rate"))
        rotation = 0
        for side in video.get("side_data_list") or []:
            if "rotation" in side:
                try:
                    rotation = int(float(side["rotation"]))
                except (TypeError, ValueError):
                    rotation = 0
        if not rotation and video.get("tags", {}).get("rotate"):
            try:
                rotation = int(float(video["tags"]["rotate"]))
            except (TypeError, ValueError):
                rotation = 0
        info.rotation = rotation % 360
        if info.rotation in (90, 270) and info.width and info.height:
            info.width, info.height = info.height, info.width
    if audio is not None:
        info.acodec = str(audio.get("codec_name") or "")
        info.audio_channels = _as_int(audio.get("channels"))
        info.sample_rate = _as_int(audio.get("sample_rate"))
    if not info.vcodec:
        raise MediaError("no video stream")
    if not info.duration_s or info.duration_s <= 0:
        raise MediaError("zero duration / incomplete file")
    return info


def _as_int(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _parse_rate(value: object) -> float | None:
    if not value:
        return None
    text = str(value)
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            numerator = float(num)
            denominator = float(den)
        except ValueError:
            return None
        if denominator == 0:
            return None
        rate = numerator / denominator
        return round(rate, 4) if rate > 0 else None
    try:
        rate = float(text)
    except ValueError:
        return None
    return round(rate, 4) if rate > 0 else None


def sha256_file(path: Path | str, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def is_ffmpeg_readable(path: Path | str, tools: Toolchain | None = None) -> bool:
    try:
        probe(path, tools)
        return True
    except (MediaError, OSError, subprocess.SubprocessError):
        return False


def thumbnail(
    path: Path | str,
    target: Path,
    *,
    at_s: float = 1.0,
    width: int = 320,
    tools: Toolchain | None = None,
) -> Path:
    """Extract a single frame to ``target`` (jpg). Raises :class:`MediaError` on failure."""
    tools = tools or require_toolchain()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp.jpg")
    args = [
        tools.ffmpeg,
        "-v",
        "error",
        "-y",
        "-ss",
        f"{max(0.0, at_s):.3f}",
        "-i",
        str(path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:-2:flags=bicubic",
        "-q:v",
        "3",
        str(temp),
    ]
    result = _run(args, timeout=120)
    if result.returncode != 0 or not temp.exists() or temp.stat().st_size == 0:
        temp.unlink(missing_ok=True)
        # Retry from the very first frame: some clips start with a black/gap frame.
        args[args.index("-ss") + 1] = "0"
        result = _run(args, timeout=120)
        if result.returncode != 0 or not temp.exists() or temp.stat().st_size == 0:
            temp.unlink(missing_ok=True)
            raise MediaError((result.stderr or "thumbnail extraction failed").strip()[:400])
    temp.replace(target)
    return target


def dhash(path: Path | str, tools: Toolchain | None = None) -> str:
    """64-bit difference hash of a representative frame (hex). Optional, slower."""
    tools = tools or require_toolchain()
    args = [
        tools.ffmpeg,
        "-v",
        "error",
        "-ss",
        "1",
        "-i",
        str(path),
        "-frames:v",
        "1",
        "-vf",
        "scale=9:8,format=gray",
        "-f",
        "rawvideo",
        "-",
    ]
    result = subprocess.run(args, capture_output=True, timeout=120, check=False)
    data = result.stdout
    if result.returncode != 0 or len(data) < 72:
        return ""
    bits = 0
    index = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            left = data[base + col]
            right = data[base + col + 1]
            bits |= (1 if left > right else 0) << index
            index += 1
    return f"{bits:016x}"


def hamming(a: str, b: str) -> int:
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def verify_render(path: Path | str, expected_duration: float, tools: Toolchain | None = None) -> dict[str, object]:
    """Validate a finished render: streams, duration, non-zero size, decodable edges."""
    tools = tools or require_toolchain()
    target = Path(path)
    problems: list[str] = []
    if not target.exists():
        return {"ok": False, "problems": ["output file missing"], "duration_s": None}
    if target.stat().st_size == 0:
        return {"ok": False, "problems": ["output file is zero bytes"], "duration_s": None}
    try:
        info = probe(target, tools)
    except MediaError as exc:
        return {"ok": False, "problems": [f"unreadable output: {exc}"], "duration_s": None}
    if info.vcodec and info.vcodec not in ("h264", "hevc"):
        problems.append(f"unexpected video codec {info.vcodec}")
    if not info.has_audio:
        problems.append("no audio stream")
    actual = info.duration_s or 0.0
    tolerance = max(0.5, expected_duration * 0.02)
    if abs(actual - expected_duration) > tolerance:
        problems.append(f"duration {actual:.2f}s outside tolerance of expected {expected_duration:.2f}s")
    edges = []
    for label, position in (("start", 0.1), ("end", max(0.0, actual - 0.15))):
        result = subprocess.run(
            [
                tools.ffmpeg,
                "-v",
                "error",
                "-ss",
                f"{position:.3f}",
                "-i",
                str(target),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ],
            capture_output=True,
            timeout=120,
            check=False,
        )
        ok = result.returncode == 0 and len(result.stdout) > 1024
        edges.append({"at": label, "ok": ok})
        if not ok:
            problems.append(f"could not decode {label} frame")
    return {
        "ok": not problems,
        "problems": problems,
        "duration_s": actual,
        "width": info.width,
        "height": info.height,
        "has_audio": info.has_audio,
        "codec": info.vcodec,
        "edges": edges,
        "size_bytes": target.stat().st_size,
    }
