# Forge Roadmap

- Status: **Initial plan**
- Last updated: 2026-12-11

## Phase 0 — Repository and design baseline

- [x] Initialize Python project with `uv init`.
- [x] Establish `docs/` and initial architecture documents.
- [x] Establish core package directory skeleton.
- [x] Create remote GitHub repository and publish initial baseline.
- [ ] Review and approve architecture/security decisions.

## Phase 1 — Minimal Agent Runtime

- [ ] Define typed message, tool-call, run-state, and event models.
- [ ] Implement provider-neutral ModelAdapter interface.
- [ ] Implement Agent Loop and stop controller.
- [ ] Implement ToolRegistry and ToolDispatcher.
- [ ] Implement read-only filesystem and search tools.
- [ ] Implement deterministic fake model for tests.
- [ ] Add unit and integration tests for a complete tool cycle.

**Exit criteria:** a deterministic test proves model → tool call → tool result → final response, without starting the web API.

## Phase 2 — Coding tools and policy

- [ ] Workspace registration and path confinement.
- [ ] File read/search and patch application.
- [ ] Permission decisions and approval binding.
- [ ] Sandboxed command execution.
- [ ] Git status/diff integration.
- [ ] Cancellation, timeout, and output limits.

**Exit criteria:** a coding task can edit an authorized disposable repository, run tests in a restricted environment, and produce a reviewable diff.

## Phase 3 — Persistence and API

- [ ] SQLite schema and migrations.
- [ ] Session/run lifecycle persistence.
- [ ] Checkpoint and resume.
- [ ] FastAPI project/session/run endpoints.
- [ ] Durable event sequence and SSE replay.
- [ ] Local API authentication and origin validation.

**Exit criteria:** a run can be started, observed, paused for approval, resumed, and recovered after an API process restart.

## Phase 4 — Web application

- [ ] React + TypeScript application shell.
- [ ] Project and session navigation.
- [ ] Chat and streaming event timeline.
- [ ] Approval interface.
- [ ] Terminal output panel.
- [ ] Diff viewer and changed-file list.
- [ ] Run cancellation and resume controls.

**Exit criteria:** a user can complete the supported coding workflow without using a separate CLI.

## Phase 5 — Context and evaluation

- [ ] Project instructions and repository map.
- [ ] Token-aware context construction.
- [ ] Context compaction and recovery tests.
- [ ] Coding task benchmark set.
- [ ] Task success, test pass, tool success, latency, and token-cost metrics.
- [ ] Regression evaluation across runtime changes.

## Phase 6 — Advanced capabilities

- [ ] Git worktree isolation.
- [ ] Tree-sitter code navigation.
- [ ] Bounded parallel read-only tool calls.
- [ ] MCP integration.
- [ ] Subagent experiments.
- [ ] Optional browser and document tools.

Advanced capabilities are not prerequisites for the first useful release.
