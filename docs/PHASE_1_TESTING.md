# Phase 1 testing guide

## Test files

- `tests/test_video.py`: video frame extraction, corrupt media, duration and FFprobe failure behavior.
- `tests/test_repository.py`: bounded excerpts, line ranges, ignore/symlink handling, file limits and repository validation.
- `tests/test_llm.py`: LLM adapter and response behavior.
- `tests/test_workflow.py`: multipart analysis workflow and related integration behavior.

## Run focused tests

```bash
.venv/bin/python -m pytest -q tests/test_video.py tests/test_repository.py tests/test_llm.py
```

Run the complete suite:

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/python -m pytest -q
```

These are commands to run; this document does not claim a new test execution.

## Media prerequisites

Install FFmpeg and FFprobe (macOS):

```bash
brew install ffmpeg
ffmpeg -version
ffprobe -version
```

Media tests may skip when these tools are unavailable. A skipped media test is not evidence that real video processing works on the target machine.

## Test scenarios

| Scenario | Expected result |
|---|---|
| Valid MP4 | Frames extracted with timestamps |
| Corrupt MP4 | Clear non-success result |
| Duration over configured limit | Rejected |
| FFprobe unavailable/fails | Media error; no successful report |
| Empty or invalid repository | Validation error |
| Oversized/generated/vendor files | Skipped according to scanner limits |
| Citation points to missing file/line | Report rejected |
| Citation excerpt differs from source | Report rejected |
| Model returns malformed JSON | Provider/output error |
| Model cites unsampled video timestamp | Observation rejected |
| Provider unavailable | No fabricated successful report |

## Integration test boundary

Use a temporary Git repository and synthetic MP4. Stub model responses for deterministic plumbing tests. Live provider tests should be separately gated by explicit credentials and must be treated as provider contract tests, not as a substitute for deterministic unit tests.

## Manual verification

1. Start the API and open `/docs`.
2. Submit a valid MP4 and a disposable React or Vue repository.
3. Save the complete response JSON.
4. Verify that each referenced file exists and each cited line range matches the repository.
5. Confirm that the source repository's `git status` and checked-out files are unchanged.
6. Record the tested commit SHA, Python version, FFmpeg/FFprobe versions and exact command.

## Result vocabulary

Record `passed`, `failed`, `blocked`, `not_run` and `skipped) distinctly. Do not report a skipped media test as passed.
