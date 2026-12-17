# Phase 1 implementation — Bug Analysis MVP

## Goal

Convert a bug ticket, an MP4 recording and a local React/Vue source repository into a validated Root Cause Report. Phase 1 is analysis-only by responsibility: it must not edit source files, create a fix branch or apply a patch.

## Input contract

The multipart analysis request uses:

| Field | Meaning | Current documented limit |
|---|---|---|
| `title` | Bug title | 1–500 characters |
| `description` | Bug details and expected behavior | 1–20,000 characters |
| `repo_path` | Local source repository/folder | 1–4096 characters |
| `video` | Screen recording | MP4, max upload 100 MiB |
| `business_rule` | Optional explicit domain rule | max 4,000 characters |

The current video route accepts MP4. Do not assume MOV/WebM support.

## Processing pipeline

1. Validate request fields and source folder.
2. Probe video metadata with FFprobe.
3. Extract a bounded set of timestamped frames using FFmpeg.
4. Ask the vision-capable model for visible observations and search terms.
5. Search the repository locally and select bounded source excerpts.
6. Ask the analysis model to produce a structured report.
7. Validate the response schema, framework, file references, line ranges and exact source excerpts.
8. Preserve limitations and uncertainty in the returned report.

The MP4 itself is not sent to the model; sampled frames are. Ticket text, sampled images and selected source excerpts may be sent to the configured provider.

## Current implementation map

| Responsibility | Source |
|---|---|
| API and upload validation | `app/api/bug_routes.py` |
| Phase 1 agent | `app/agents/bug_agent.py` |
| Prompts | `app/agents/prompts.py` |
| Video metadata and frame extraction | `app/services/video_service.py` |
| Repository discovery/search | `app/services/repository_service.py`, `app/tools/code_search.py` |
| LLM abstraction | `app/services/llm_service.py` |
| Report schema | `app/schemas/bug_report.py` |

## API and CLI

```bash
curl --fail-with-body http://127.0.0.1:8000/api/bugs/analyze \
  -F 'title=Checkout total stays stale' \
  -F 'description=Changing quantity does not update the total.' \
  -F 'repo_path=/absolute/path/to/repository' \
  -F 'video=@/absolute/path/recording.mp4;type=video/mp4'
```

The CLI analysis example:

```bash
python -m samples.demo \
  --title 'Checkout total stays stale' \
  --description 'Changing quantity does not update the total.' \
  --video /absolute/path/recording.mp4 \
  --repo /absolute/path/to/repository
```

**Important route distinction:** the CLI is analysis-only. The current `POST /api/bugs/analyze` implementation also creates a managed worktree and an M2 plan proposal. The Phase 2 enhanced report is available through `POST /api/v2/bugs/analyze`. Keep this behavior explicit until the API boundaries are refactored.

## Report quality rules

- Separate visible observations, source evidence, root-cause hypotheses and unresolved questions.
- Every code citation must point to a real file and valid line range in the analyzed source.
- A citation excerpt must match the source text.
- Video observations must reference sampled timestamps.
- Confidence is an estimate, not proof.
- Never invent a business formula or expected behavior that the ticket does not define.
- Preserve scanner limitations and missing evidence.

## Known gaps / next implementation work

1. Persist reports with stable `report_id`, schema version and source commit SHA.
2. Add report retrieval so Phase 3 does not depend on manually copying full JSON.
3. Separate a pure analysis endpoint from the legacy endpoint that also creates M1/M2 artifacts.
4. Record repository identity, analyzed commit and video metadata/hash for provenance.
5. Add explicit supported-format tests before accepting MOV/WebM.
6. Add authentication, request-body limits and rate limiting before network exposure.

## Acceptance criteria

- Valid input returns a schema-valid report.
- Corrupt, unsupported or oversized video is rejected with a clear error.
- Invalid repository paths fail before provider calls.
- Citations and excerpts are checked against source content.
- Provider failure or malformed output never becomes a successful report.
- Analysis-only execution does not create a worktree or modify the source repository.
- Persisted report retrieval works once the report store is implemented.
