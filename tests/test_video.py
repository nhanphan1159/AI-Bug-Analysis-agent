import base64
import subprocess

import pytest

from app.errors import InputError, MediaToolError
from app.services.video_service import extract_video_frames


def test_extracts_first_middle_and_last_decodable_frames(mp4):
    frames = extract_video_frames(mp4, max_frames=4)
    assert len(frames) == 4
    assert frames[0].timestamp == 0
    assert frames[-1].timestamp == pytest.approx(0.8)
    assert [frame.timestamp for frame in frames] == sorted(frame.timestamp for frame in frames)
    for frame in frames:
        assert base64.b64decode(frame.image_url.split(",")[1]).startswith(b"\xff\xd8")


def test_corrupt_video_rejected(tmp_path):
    path = tmp_path / "invalid.mp4"
    path.write_bytes(b"not a video")
    with pytest.raises(InputError, match="decode"):
        extract_video_frames(path)


def test_duration_limit(mp4):
    with pytest.raises(InputError, match="<="):
        extract_video_frames(mp4, max_seconds=0)


@pytest.mark.parametrize("failure,exception", [
    (FileNotFoundError(), MediaToolError),
    (subprocess.TimeoutExpired("ffprobe", 30), InputError),
])
def test_tool_failures_are_explicit(mp4, monkeypatch, failure, exception):
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr("app.services.video_service.subprocess.run", fail)
    with pytest.raises(exception):
        extract_video_frames(mp4)
