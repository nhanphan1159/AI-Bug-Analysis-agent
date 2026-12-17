# Phase 2 testing guide — Intelligent Repository Analysis

## Test modules

- `tests/test_repository_scanner.py`: bounded inventory, ignore rules, file eligibility and scan metadata.
- `tests/test_code_intelligence.py`: Tree-sitter extraction, framework signals, component relationships, API/state patterns, ranking and context limits.
- `tests/test_repository.py`: shared repository validation and source excerpt behavior.
- `tests/test_workflow.py`: API/workflow integration where Phase 2 output is consumed.

## Run

Focused tests:

```bash
.venv/bin/python -m pytest -q tests/test_repository_scanner.py tests/test_code_intelligence.py
```

Shared repository tests:

```bash
.venv/bin/python -m pytest -q tests/test_repository.py
```

Full suite:

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/python -m pytest -q
```

These are test commands, not a claim that tests were run or passed for this documentation change.

## Required fixture coverage

| Area | Cases to verify |
|---|---|
| Repository inventory | Git repo and plain folder; tracked and non-ignored untracked files |
| File safety | hidden, generated, vendor, binary, oversized and symlink paths excluded |
| Framework detection | React, Vue and unknown/mixed repositories |
| Parsing | JS, JSX, TS, TSX and Vue SFC; malformed and unsupported syntax |
| React structure | components, imports, props, hooks, state declarations/setters and event handlers |
| Vue structure | template, script blocks, components, props/emits, Composition/Options API signals |
| Data flow | supported one-hop imports, statically visible API calls and store patterns |
| Retrieval | relevant excerpts ranked above unrelated files; source path and line ranges retained |
| Context budget | serialized context never exceeds `MAX_CONTEXT_CHARS` |
| Evidence | static inference is labelled; missing edges and parse failures are visible |

## Manual verification

1. Start the API and inspect `/docs`.
2. Submit the same disposable React and Vue fixtures to `POST /api/v2/bugs/analyze`.
3. Confirm the response includes `repository_intelligence` and scan/parser coverage.
4. Verify every cited path and line range against the exact fixture revision.
5. Inspect the outbound model context in a stubbed test and verify that it contains only selected excerpts, not the full repository.
6. Change a source file and verify stale cached/indexed findings are not reused where caching is enabled.

## Known limitations

Current analysis is static. Component relationships are limited to supported resolved imports; dynamic imports, aliases, indirect state changes, runtime behavior and monorepo relationships may be incomplete. The default retrieval path is local lexical/structural ranking; optional embeddings are not enabled by default. Do not interpret the absence of a finding as proof that a runtime relationship does not exist.

## Reporting

Record commit SHA, Python/dependency versions, command, fixture type and test-run ID. Keep `passed`, `failed`, `blocked`, `not_run` and `skipped` distinct. A successful unit suite does not prove model-provider quality or runtime correctness.
