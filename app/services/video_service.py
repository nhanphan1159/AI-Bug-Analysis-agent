import base64
import json
import math
import subprocess
from pathlib import Path

from app.errors import InputError, MediaToolError
from app.schemas.bug_report import Frame


def _run_media(command: list[str]) -> bytes:
    try:
        return subprocess.run(
            command, check=True, capture_output=True, timeout=30
        ).stdout
    except FileNotFoundError as exc:
        raise MediaToolError("Install FFmpeg and FFprobe and add them to PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise InputError("Video processing exceeded the 30-second tool timeout") from exc
    except subprocess.CalledProcessError as exc:
        raise InputError("FFmpeg/FFprobe could not decode this video") from exc


def extract_video_frames(
    video_path: Path, max_frames: int = 8, max_seconds: int = 600
) -> list[Frame]:
    if max_frames < 2:
        raise InputError("At least two frames must be requested")
    video_path = video_path.resolve()
    if video_path.suffix.lower() != ".mp4" or not video_path.is_file():
        raise InputError("Provide an existing MP4 file")
    metadata = _run_media([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file",
        "-show_entries", "format=format_name,duration:stream=codec_type,duration,avg_frame_rate",
        "-of", "json", str(video_path),
    ])
    try:
        probe = json.loads(metadata)
        video = next(s for s in probe["streams"] if s["codec_type"] == "video")
        duration = float(video.get("duration", probe["format"]["duration"]))
        numerator, denominator = video["avg_frame_rate"].split("/")
        fps = float(numerator) / float(denominator)
        formats = probe["format"]["format_name"].split(",")
    except (ValueError, KeyError, TypeError, StopIteration, ZeroDivisionError) as exc:
        raise InputError("Video has invalid duration or frame-rate metadata") from exc
    if "mp4" not in formats or not math.isfinite(duration) or duration <= 0:
        raise InputError("Input must be a non-empty MP4 video")
    if not math.isfinite(fps) or fps <= 0 or duration > max_seconds:
        raise InputError(f"Video must have a valid frame rate and be <= {max_seconds} seconds")

    # Stay inside the final frame rather than seeking to EOF.
    last_timestamp = max(0, duration - 1 / fps)
    count = min(max_frames, max(1, math.ceil(duration * fps)))
    timestamps = [last_timestamp * i / max(count - 1, 1) for i in range(count)]
    frames = []
    for timestamp in timestamps:
        image = _run_media([
            "ffmpeg", "-v", "error", "-nostdin", "-threads", "1",
            "-protocol_whitelist", "file", "-ss", f"{timestamp:.6f}",
            "-i", str(video_path), "-map", "0:v:0", "-frames:v", "1",
            "-vf", "scale=1024:768:force_original_aspect_ratio=decrease",
            "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-",
        ])
        if not image:
            raise InputError(f"No video frame could be decoded at {timestamp:.3f}s")
        frames.append(Frame(
            timestamp=round(timestamp, 6),
            image_url="data:image/jpeg;base64," + base64.b64encode(image).decode("ascii"),
        ))
    return frames
