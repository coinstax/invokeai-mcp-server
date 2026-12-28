"""Still frames of a video, so a client can see the result without playing it."""

import shutil
import subprocess
import tempfile
from pathlib import Path

FRAMES = 4  # tiled 2x2, in playback order
TILE_SIDE = 384
FFMPEG_TIMEOUT = 30


class FrameError(Exception):
    """No frames could be taken; the message says why and is safe to show."""


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def frame_grid(video: bytes, num_frames: object) -> bytes:
    """A PNG grid of frames spread from the first to the last one of an MP4."""
    ffmpeg = ffmpeg_path()
    if ffmpeg is None:
        raise FrameError("ffmpeg is not installed")
    if not isinstance(num_frames, int) or num_frames < 2:
        raise FrameError("InvokeAI did not report the frame count")
    picks = sorted({round(i * (num_frames - 1) / (FRAMES - 1)) for i in range(FRAMES)})
    layout = "2x2" if len(picks) == FRAMES else f"{len(picks)}x1"
    select = "+".join(f"eq(n\\,{n})" for n in picks)
    filters = (
        f"select='{select}',scale={TILE_SIDE}:{TILE_SIDE}:force_original_aspect_ratio=decrease,"
        f"tile={layout}:padding=4:color=white"
    )
    with tempfile.TemporaryDirectory(prefix="invokeai-mcp-") as directory:
        source, target = Path(directory, "video.mp4"), Path(directory, "grid.png")
        source.write_bytes(video)
        try:
            # Forced demuxer and protocol: the file must not make ffmpeg open anything else.
            subprocess.run(
                [ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-f", "mov",
                 "-i", str(source), "-vf", filters, "-frames:v", "1", str(target)],
                check=True, capture_output=True, timeout=FFMPEG_TIMEOUT,
            )
            return target.read_bytes()
        except (OSError, subprocess.SubprocessError):
            raise FrameError("ffmpeg could not read the video") from None
