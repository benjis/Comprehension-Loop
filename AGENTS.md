# AGENTS.md

Guidelines for coding agents working in `Comprehension-Loop` (`cw-loop`).

## Context Retrieval

- Prefer **CodeGraph** (`codegraph_explore` MCP or `codegraph explore "<query>"`) before grep/find when locating symbols, call paths, or impact.
- Prefer **Lean-ctx** (`ctx_compose`, `ctx_read`, `ctx_search`, `ctx_callgraph`) for focused file reads and code search.
- After completing a slice or major refactor, run `codegraph sync` to keep `.codegraph/` fresh.

## Testing & Coverage

- Use the repo virtual environment (`.venv/`) created via `uv venv && uv pip install -e ".[dev]"`.
- Standard test and branch coverage command:

```sh
.venv/bin/python -m pytest --cov=cw_loop --cov-branch --cov-report=term-missing
```

- Runtime dependencies in `pyproject.toml` (`[project] dependencies`) must stay `[]`; test and coverage tools belong under `[project.optional-dependencies] dev`.
- Report coverage only — no `fail_under` hard threshold is enforced.

## Git & Workflow Hygiene

- Never commit `.codegraph/`, `.lean-ctx/`, `.venv/`, `.coverage`, `htmlcov/`, `coverage.xml`, or caches (ignored via `.gitignore`).
- Commit baseline config changes separately from slice `.cw/` design/build artifacts.

## Post-Finish Checklist

Immediately after `finish_build.mjs` succeeds for a slice:
1. Commit the finalized `.cw/` artifacts cleanly:
```sh
git add .cw/ && git commit -m "chore(cw): finish <slice-id> artifacts"
```
2. Refresh local code-intelligence indexes (never commit index files):
```sh
codegraph sync && lean-ctx index build --root .
```
