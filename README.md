# Forge

**Forge** is a local-first, general-purpose Agent Harness, starting with software engineering.
The first product surface is a React + TypeScript web application backed by a Python Agent Runtime.

> **Project status:** architecture/bootstrap stage. The runtime, API, web UI, and sandbox are not
> implemented yet. The documents in [`docs/`](docs/) describe the intended design, not shipped
> functionality.

## Product direction

- **Hybrid:** a general-purpose harness, with Coding Agent as the first use case.
- **Web:** React + TypeScript frontend.
- **Self-built runtime:** Forge owns its agent loop, tool protocol, context engine, permissions,
  sessions, and execution lifecycle. It does not wrap an existing Coding Agent product/SDK as its
  core runtime.
- **Local-first:** the initial deployment runs the API and agent service on the developer's machine
  and accesses only explicitly authorized workspaces.

## Planned stack

| Area | Choice |
|---|---|
| Backend/runtime | Python 3.12+, asyncio, FastAPI |
| Frontend | React, TypeScript, Vite |
| API streaming | Server-Sent Events (SSE) initially |
| Validation | Pydantic |
| Persistence | SQLite initially; PostgreSQL is a future deployment option |
| Code search | ripgrep; Tree-sitter as a later enhancement |
| Execution isolation | Docker-based sandbox, with restrictive defaults |
| Version control | Git CLI and isolated Git worktrees |
| Python tooling | uv, pytest, Ruff |

## Repository layout

```text
forge/
├── apps/
│   ├── api/                 # FastAPI application (planned)
│   └── web/                 # React + TypeScript application (planned)
├── docs/                    # Architecture and design decisions
├── src/forge/               # Reusable Agent Runtime and core packages
│   ├── runtime/
│   ├── models/
│   ├── tools/
│   ├── context/
│   ├── security/
│   ├── sessions/
│   ├── workspaces/
│   ├── execution/
│   ├── persistence/
│   └── events/
├── tests/
├── evals/
└── docker/
```

## Getting started

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --dev
uv run pytest
uv run ruff check .
```

The commands above establish the development environment and run the current test/lint suites. The
application entrypoints will be added in later implementation phases.

## Design documents

- [Architecture](docs/ARCHITECTURE.md)
- [Runtime design](docs/RUNTIME_DESIGN.md)
- [Security design](docs/SECURITY_DESIGN.md)
- [Roadmap](docs/ROADMAP.md)

## Principles

1. The Agent Runtime is independent of the web framework and UI.
2. The model proposes actions; deterministic policy code authorizes and executes them.
3. Tool execution is observable, bounded, cancellable, and recoverable.
4. Workspace access is explicit and least-privilege by default.
5. A task is complete only when its outcome has been checked, not merely when the model says it is.
