# Forge Architecture

- Status: **Draft / initial architecture baseline**
- Last updated: 2026-12-11
- Scope: first local-first release, Coding Agent as the first workload

## 1. Product definition

Forge is a web-based Agent workspace backed by a self-built, general-purpose Agent Harness. It starts with software engineering tasks and is designed so that future capabilities (document processing, data analysis, browser automation, and other tools) can be added without rewriting the runtime.

Forge is not intended to be a thin UI wrapper around Claude Code, Codex CLI, or another complete Coding Agent. Model providers and low-level libraries may be integrated behind adapters, but the control loop, tool lifecycle, context policy, permission checks, session model, and task execution semantics belong to Forge.

## 2. Goals

1. Execute multi-step coding tasks against explicitly authorized local repositories.
2. Read and search code, propose/apply patches, run commands and tests, and report verified results.
3. Stream structured execution events to the web client.
4. Pause for user approval before policy-protected actions.
5. Persist sessions and checkpoints so interrupted work can be resumed safely.
6. Keep the runtime reusable independently of FastAPI and React.
7. Add future tool domains through a stable tool contract rather than domain-specific runtime code.

## 3. Non-goals for the first release

- General office automation (Word, Excel, PowerPoint).
- Browser automation and remote desktop control.
- Multi-tenant hosted SaaS and organization billing.
- Autonomous unrestricted shell access or unrestricted network access.
- A marketplace for third-party plugins.
- Multi-agent collaboration as a prerequisite for useful coding workflows.
- Training or fine-tuning foundation models.

## 4. High-level topology

```mermaid
flowchart TB
    Browser[React + TypeScript Web UI]
    API[FastAPI API / SSE]
    Runtime[Forge Agent Runtime]
    Model[Model Provider Adapter]
    Context[Context Engine]
    Tools[Tool Registry + Dispatcher]
    Policy[Permission Engine]
    Sessions[Session + Checkpoint Store]
    Workspace[Workspace Manager]
    Sandbox[Execution Sandbox]
    Git[Git / Worktree]
    FS[Authorized Workspace Files]

    Browser <-->|HTTP + SSE| API
    API <--> Runtime
    Runtime <--> Model
    Runtime <--> Context
    Runtime <--> Tools
    Tools --> Policy
    Runtime <--> Sessions
    Context <--> Workspace
    Tools <--> Workspace
    Tools <--> Sandbox
    Sandbox <--> FS
    Workspace <--> Git
```

The diagram describes intended boundaries; it does not imply these components are implemented yet.

## 5. Architectural layers

### 5.1 Presentation layer

React + TypeScript provides project navigation, sessions, task status, streamed events, approval prompts, terminal output, and diff review. It must not execute arbitrary local commands or access arbitrary local files directly.

### 5.2 API layer

FastAPI exposes project, session, run, approval, and event-stream endpoints. It handles request validation, local-client authentication, lifecycle orchestration, and serialization. It must not contain agent reasoning or tool-specific business logic.

### 5.3 Agent Runtime layer

The Python core owns:

- Agent loop and stop conditions.
- Model adapter contract.
- Message and tool-call protocol.
- Tool registry and dispatcher.
- Context construction and compaction.
- Permission decisions and approval lifecycle.
- Session state, checkpointing, cancellation, and recovery.
- Structured event emission.

The runtime should be callable directly in unit tests without starting FastAPI.

### 5.4 Tool and execution layer

Tools are capability adapters (filesystem, search, shell, Git, testing). The dispatcher validates arguments, checks policy, executes the tool in the correct environment, bounds output, records the result, and emits lifecycle events. Tools do not make their own authorization decisions.

### 5.5 Infrastructure layer

Initial infrastructure is local: SQLite persistence, explicitly authorized workspace directories, Git worktrees, and Docker-based command execution. The sandbox is a separate security boundary, not just a subprocess wrapper.

## 6. Core component responsibilities

| Component | Responsibility | Must not own |
|---|---|---|
| AgentRuntime | Orchestrate model/tool turns and task lifecycle | HTTP routes, UI state |
| ModelAdapter | Normalize provider requests, streaming, and responses | Tool authorization |
| ToolRegistry | Register tool metadata and implementations | Runtime loop policy |
| ToolDispatcher | Validate, authorize, execute, normalize results | Model reasoning |
| ContextEngine | Select, budget, and compact context | Mutating workspace files |
| PermissionEngine | Evaluate policy and approval requirements | Executing commands |
| SessionManager | Persist messages, runs, events, checkpoints | Provider-specific message formats |
| WorkspaceManager | Resolve authorized roots and safe paths | Arbitrary shell execution |
| ExecutionBackend | Run bounded commands in an isolated environment | Deciding whether a command is allowed |
| EventBus | Publish typed lifecycle events | Persisting authoritative task state |

## 7. Main task lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    running --> waiting_for_approval
    waiting_for_approval --> running: approved
    waiting_for_approval --> cancelled: rejected
    running --> waiting_for_input
    waiting_for_input --> running: user responds
    running --> completed
    running --> failed
    running --> cancelled
    running --> interrupted
    interrupted --> queued: resume
    failed --> queued: explicit retry
    completed --> [*]
    cancelled --> [*]
```

A run is distinct from a session. A session groups conversation and work history; a run is one execution attempt with its own status, budget, events, and checkpoint sequence.

## 8. Local-first deployment

The first release uses a browser UI connected to a local Forge API service:

```text
Browser (localhost web UI)
       │ HTTP / SSE
       ▼
Local FastAPI + Agent Runtime
       ├── SQLite state database
       ├── Authorized project directories
       └── Restricted execution sandbox
```

The local API must bind to loopback by default, require a per-installation local access token, and validate request origins. CORS must not be treated as authentication. The service must not expose an unauthenticated endpoint to the LAN.

This architecture avoids uploading whole repositories to a hosted service. Model requests may still send selected code/context to the configured model provider; the UI and documentation must make that data flow explicit.

## 9. Data and event flow

1. The user creates a run in a project session.
2. The API validates that the project is registered and authorized.
3. The runtime loads the session/checkpoint and constructs bounded context.
4. The model returns either a user-facing response or structured tool calls.
5. Each tool call is validated and passed through the permission engine.
6. If approval is required, the run pauses and an approval event is emitted.
7. Approved tool calls execute through the selected execution backend.
8. Tool results and state transitions are persisted; events are streamed to the UI.
9. The runtime continues until completion, failure, cancellation, or a wait state.
10. Completion is based on observable task checks (for example, test results and diff state), not solely on the model's claim.

## 10. Initial technology decisions

| Concern | Initial choice | Rationale |
|---|---|---|
| Backend language | Python 3.12+ | Existing project experience and ecosystem |
| Python environment | uv | Reproducible project/dependency management |
| API | FastAPI | Async support and typed HTTP interfaces |
| Frontend | React + TypeScript | Rich interactive workspace |
| Streaming | SSE first | Simple server-to-browser event stream |
| Validation | Pydantic | Explicit protocol and settings validation |
| Persistence | SQLite | Simple local-first deployment |
| Search | ripgrep first | Fast, deterministic repository search |
| Syntax indexing | Tree-sitter later | Structured code navigation |
| Execution | Docker sandbox | Isolation and resource constraints |
| Version control | Git CLI / worktree | Native repository workflows |

## 11. Design constraints

- Keep `src/forge` independent of FastAPI imports wherever possible.
- Treat model output as untrusted input.
- Keep tool schemas versioned and validate every invocation.
- Make runs cancellable and enforce wall-clock, step, output, and token budgets.
- Use idempotency keys for API operations that may be retried.
- Persist state transitions before publishing events that imply durable progress.
- Never store API keys or provider secrets in project/session records or Git.
- Make future remote execution an explicit backend, not an implicit change to local execution.

## 12. Open decisions

These decisions are intentionally deferred until the relevant implementation phase:

- Exact model streaming abstraction and provider fallback policy.
- SQLite schema migration strategy and checkpoint serialization format.
- Whether the API and runtime run in one process or separate worker process initially.
- Docker availability and fallback behavior on platforms without Docker.
- Whether Git worktrees are created automatically or only when the user requests isolation.
- Exact event retention and log redaction policy.
