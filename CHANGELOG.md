# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-29

Initial release of `cw-loop`, a deterministic outer-loop orchestrator for Comprehension-Workflow (zero runtime dependencies).

### Added

- **Pre-flight scope gate (`cw-loop plan` / `run`)**: Validates Git repository cleanliness, non-empty native CW slices, missing dependencies, and dependency cycles; previews topological execution order with auto-skip, user-skip (`--skip`), and suspected-completed detection (`loop-01-scope-gate`).
- **Serial slice runner & early merge**: Executes Rolling Design and isolated Git worktree builds per slice with configurable headless Coding Agent command (`--agent-cmd` / `CW_LOOP_AGENT_CMD`), deterministic CW artifact checks, and atomic fast-forward early merges into an isolated Run Branch without touching `main` (`loop-02-serial-slice-runner`).
- **Persistent checkpointing, design Interrupt & resume (`cw-loop resume`)**: Persists run/slice state in SQLite under `<git-common-dir>/cw-loop/runs.sqlite3` with exclusive POSIX file locking, enforces mandatory human design approval Interrupts (`approve` / `revise` / `retry` / `skip` / `abort` / `quit`), and supports cross-session resume with worktree self-healing (`loop-03-design-interrupt-and-resume`).
- **Bounded build auto-retry & failure isolation**: Automatically retries build/verification failures once with the failure summary before escalating to a Build Failure Interrupt (`retry` / `skip` / `defer` / `abort` / `quit`), isolating failures to dependent downstream slices while independent slices continue (`loop-04-build-retry-and-failure-isolation`).
- **Parallel dispatch, Blast Radius waves & per-slice logs**: Dispatches independent ready slices concurrently across isolated worktrees, parses declared `Blast Radius` paths to downgrade overlapping or unknown-boundary slices to serial build & merge waves, and isolates raw subprocess output into per-slice log files (`loop-05-parallel-dispatch-and-blast-radius`).
- **Auto merge conflict resolution & mandatory re-verification**: Deterministically pre-merges concurrent `.cw/state.json` conflicts, gathers `design.md` and `build-design.md` context from conflicting sides to invoke `phase=merge_conflict`, scans conflict markers, finalizes the merge commit before re-running fail-closed current + deduplicated upstream `build.test_commands` and artifact checks, rolls back cleanly on failure, and persists `conflict_merged` in checkpoints (`loop-06-auto-merge-conflict-resolution`).
- **Read-only status & Run Summary (`cw-loop status`)**: Provides strictly read-only inspection (`status [RUN_ID] [--repo PATH] [--all]`) with WAL concurrent reads, immutable fallback for read-only directories, zero-write `LOCK_SH` active-lock probing, non-terminal-only pending Interrupt reporting, and terminal `=== Run Summary ===` highlighting high fan-in hotspots, auto conflict merges, and design drift with on-demand `/cw-walkthrough` guidance (`loop-07-status-and-run-summary`).

### Notes

- Package version in `pyproject.toml` is `0.1.0`; runtime dependencies remain empty (`[]`).
