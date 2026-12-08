# AI Bug Analysis Agent - Phase 1

Local, read-only analysis of a bug ticket, an MP4 recording and a React/Vue source
folder (a Git repository root or a plain local directory). No code modification, dependency installation in the target repository,
builds, tests, hooks or repository scripts are run by the agent.

## Setup

Requirements: Python 3.12+, Git, FFmpeg and FFprobe on `PATH`.
Install FFmpeg using your operating system's package manager (macOS:
`brew install ffmpeg`).

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
ffmpeg -version
ffprobe -version
git --version
```

Configure a vision-capable model and a real API key in your shell:

```sh
export AI_MODEL=gemini/gemini-2.5-flash
export GEMINI_API_KEY='your-key'
# Alternatively:
# export AI_MODEL=openai/gpt-4o-mini
# export OPENAI_API_KEY='your-key'
```

`AI_API_KEY` overrides the provider's native key variable. Settings also support a
local `.env` file; never commit credentials. Actual model access depends on your
provider account. Provider calls incur costs.

```sh
# Avoid LiteLLM fetching its optional remote model-cost catalogue:
export LITELLM_LOCAL_MODEL_COST_MAP=True
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Health: <http://127.0.0.1:8000/health>. Interactive API: <http://127.0.0.1:8000/docs>.

## Working local demo

With the server running, supply your own recording and Git repository:

```sh
python -m samples.demo \
  --title 'Checkout total stays stale' \
  --description 'After changing quantity, checkout still displays the old total. Expected: updated total.' \
  --video /absolute/path/to/recording.mp4 \
  --repo /absolute/path/to/react-or-vue-repo
```

The CLI prints the actual validated JSON report; it never substitutes a mock
result. `--repo` accepts either a Git root or a plain source directory. Analysis
can take several minutes. Equivalent multipart request:

```sh
curl --fail-with-body http://127.0.0.1:8000/api/bugs/analyze \
  -F 'title=Checkout total stays stale' \
  -F 'description=Changing quantity does not update the total.' \
  -F 'repo_path=/absolute/path/to/react-or-vue-repo' \
  -F 'video=@/absolute/path/to/recording.mp4;type=video/mp4'
```

The report contains summary, reproduction steps, expected/actual behavior,
framework, relevant files with exact code and line ranges, root-cause hypotheses
with evidence and confidence, suggested solutions, regression tests, unresolved
questions, overall confidence, video observations and analysis limitations.
The authoritative output shape is `BugAnalysisReport` in
[app/schemas/bug_report.py](app/schemas/bug_report.py); it is also exposed in OpenAPI.
Confidence is a model estimate, not a calibrated probability.

## Architecture

| Layer | Location | Responsibility |
|---|---|---|
| API | `app/api/bug_routes.py` | Multipart validation, upload limits, cleanup, HTTP errors |
| Orchestration | `app/agents/bug_agent.py` | Video -> targeted search -> report -> evidence validation |
| Prompts | `app/agents/prompts.py` | Trusted instructions separate from JSON-encoded untrusted data |
| LLM | `app/services/llm_service.py` | Typed `AnalysisLLM` protocol; LiteLLM adapter for Gemini/OpenAI |
| Video | `app/services/video_service.py` | FFprobe metadata, FFmpeg JPEG extraction with timestamps |
| Repository | `app/services/repository_service.py` | Read-only Git inventory or bounded source-folder walk and framework detection |
| Search | `app/tools/code_search.py` | Bounded lexical ranking and match-centered excerpts |
| Schemas | `app/schemas/bug_report.py` | Pydantic inputs to services and validated provider outputs |

1. Validate the local source folder before calling the provider.
2. Sample evenly across the recording, including the first and last decodable
   frame. Limit image dimensions to 1024x768. MP4 bytes are never sent to the model.
3. First model call uses ticket + timestamped frames to identify visible states
   and search terms. Reject observations citing unsampled timestamps.
4. Search Git-tracked and non-ignored untracked JS/TS/JSX/TSX/Vue sources.
   For a Git root, use tracked and non-ignored untracked files and disable Git
   filesystem monitor hooks. For a plain folder, walk local source files without
   following symlinks. Reject hidden/generated/vendor paths in both modes. Read
   bounded files locally; send only ranked matching excerpts.
   Match-centered extraction can find relevant code beyond the start of a file.
5. Second model call receives ticket, visual observations and selected code.
   Validate its JSON, framework, unchanged visual observations and exact file/line
   citations before returning the report. Always preserve local search limitations.

There is no database, frontend, autonomous tool-calling loop or background queue.
Blocking media, Git and provider work runs outside the async API event loop.
Uploads use unique request directories and are deleted on success or failure.

## Limits and errors

| Environment variable | Default | Meaning |
|---|---:|---|
| `MAX_VIDEO_FRAMES` | 8 | Uniform samples, 2-24 |
| `MAX_VIDEO_SECONDS` | 600 | Maximum recording duration |
| `MAX_SOURCE_FILES` | 10 | Maximum excerpts sent to the model |
| `MAX_FILE_CHARS` | 6000 | Maximum characters per excerpt |
| `MAX_SCAN_FILES` | 5000 | Maximum eligible source files scanned |
| `MAX_FILE_BYTES` | 512000 | Skip larger local files |
| `LLM_TIMEOUT` | 120 | Timeout per provider call, seconds; retries HTTP 503 up to twice (1s, 2s backoff) |
| `WORKSPACE_DIR` | `workspace` | Temporary-upload parent directory |

The upload limit is 100 MiB. Title/description limits are 500/20,000 characters.
Git commands time out after 15 seconds; each media command after 30 seconds.
HTTP 400: invalid repository/video; 413: oversized upload; 422: form validation;
502: provider failure, malformed output or unsupported evidence; 503: missing media
tools; 500: local I/O failure. Provider errors do not expose raw responses or keys.
Invalid model output is not silently repaired or replaced with a successful report.

## Tests and offline verification

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True python -m pytest -q
# Full multipart workflow using real local Git and FFmpeg, with a stubbed LLM:
LITELLM_LOCAL_MODEL_COST_MAP=True python -m pytest -q \
  tests/test_workflow.py::test_real_media_git_and_multipart_workflow
```

Tests generate a temporary Git repository and a real synthetic MP4 with FFmpeg.
Provider calls are explicitly stubbed: they validate plumbing and error handling,
not AI reasoning or real provider compatibility. Media tests skip if FFmpeg or
FFprobe is missing; install both for meaningful end-to-end verification.
No live provider result is included or claimed.

## Trust boundaries and limitations

- **Local-only trusted operator tool:** keep bound to loopback. The API has no
  authentication and accepts local repository paths; do not expose it to other
  users or a network. Upload parsing occurs before the application size check;
  a network deployment needs authentication, request-body limits and rate limits.
- **External data disclosure:** real analysis sends the ticket, sampled images,
  and selected source excerpts to the configured provider. Review authorization
  and remove secrets/PII from inputs first. Source extension/ignore filtering is
  not secret detection. No entire repository upload is performed.
- Ticket text, pixels and code can contain prompt injection. They are data, not
  instructions; the model has no execution tools. Prompts cannot guarantee
  immunity to injection or incorrect reasoning.
- Sparse frames can miss brief events and do not establish all clicks, timing,
  audio or network behavior. Reproduction steps can be tentative.
- Lexical search is not AST/dependency analysis. Large/minified files, ignored
  files, unmatched imports, monorepo package metadata and indirect dependencies
  may be missed. Framework detection uses the root package manifest.
- Plain-folder mode cannot apply `.gitignore` rules; it excludes hidden and common
  generated/vendor directories instead. Review what is present in the selected
  source folder before analysis.
- File/line snippets and sampled timestamps are mechanically checked, but
  narrative evidence and causal reasoning still require human review. Confidence
  is not proof. Reports should distinguish observed facts from hypotheses.
- The target repository should remain stable during analysis; this MVP does not
  create an immutable snapshot. Local files and report responses are not persisted
  beyond the request unless you save the JSON yourself.

Automated fixes and running target-repository tests are intentionally out of scope.
