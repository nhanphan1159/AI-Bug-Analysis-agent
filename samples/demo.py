"""Send a local ticket, repository path and MP4 to the running analysis API."""

import argparse
import json
import sys
from pathlib import Path

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", required=True)
    parser.add_argument("--description", required=True)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    args = parser.parse_args()
    video = args.video.expanduser().resolve()
    repo = args.repo.expanduser().resolve()
    if not video.is_file() or video.suffix.lower() != ".mp4":
        parser.error("--video must point to an existing MP4")
    if not repo.is_dir():
        parser.error("--repo must point to a local Git repository root")
    try:
        with video.open("rb") as stream:
            response = httpx.post(
                "http://127.0.0.1:8000/api/bugs/analyze",
                data={"title": args.title, "description": args.description, "repo_path": str(repo)},
                files={"video": (video.name, stream, "video/mp4")},
                timeout=600,
            )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        print(f"Analysis failed ({exc.response.status_code}): {exc.response.text}", file=sys.stderr)
        return 1
    except (httpx.RequestError, OSError) as exc:
        print(f"Cannot submit local demo: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(response.json(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
