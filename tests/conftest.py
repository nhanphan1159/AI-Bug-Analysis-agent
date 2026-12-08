import os
import shutil
import subprocess

import pytest


os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    (root / "package.json").write_text('{"dependencies":{"react":"^19"}}')
    (root / "Cart.tsx").write_text(
        "export function checkout(cart) {\n"
        "  return cart.total;\n"
        "}\n", encoding="utf-8",
    )
    return root


@pytest.fixture
def mp4(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg/FFprobe are required for media integration tests")
    video = tmp_path / "recording.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi",
        "-i", "testsrc2=size=160x120:rate=5", "-t", "1",
        "-c:v", "mpeg4", str(video),
    ], check=True, capture_output=True, timeout=30)
    return video
