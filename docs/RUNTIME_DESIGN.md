# Agent Runtime Design

- Status: **Draft / initial protocol proposal**
- Last updated: 2026-12-11
- Scope: single-agent runtime, tool execution, streaming events, pause/resume

## 1. Design objectives

The runtime is the product's core. It must be provider-agnostic, testable without a web server, observable, cancellable, bounded, and recoverable. The first implementation is a single-agent loop; subagents and multi-agent scheduling are deferred.

## 2. Runtime boundaries

```text
AgentRuntime
  ├── ModelAdapter
  ├── ContextEngine
  ├── ToolRegistry
  ├── ToolDispatcher
  │     └── PermissionEngine
  ├── SessionManager
  ├── EventPublisher
  └── Budget / StopController
```

The runtime coordinates these interfaces but does not implement filesystem, shell, Git, or HTTP operations itself.

## 3. Core data model

### 3.1 Run state

A run should have an explicit, serializable state. The initial conceptual fields are:

| Field | Meaning |
|---|---|
| `run_id` | Unique execution identifier |
| `session_id` | Parent conversation/work session |
| `project_id` | Authorized project/workspace |
| `status` | queued, running, waiting, completed, failed, cancelled, interrupted |
| `messages` | Normalized conversation history |
| `plan` | Optional structured task plan and step statuses |
| `step_count` | Number of model turns consumed |
| `token_usage` | Input/output token accounting when available |
| `budget` | Step, time, token, and tool-output limits |
| `pending_approvals` | Tool calls awaiting user decision |
| `checkpoint_seq` | Monotonic checkpoint sequence |
| `created_at` / `updated_at` | Timestamps |

Persisted state must use versioned schemas. Do not pickle arbitrary Python objects as the durable format.

### 3.2 Message protocol

Normalize provider messages into a small internal protocol:

- `system`: runtime-owned instructions and policy context.
- `user`: user task or clarification.
- `assistant`: model text and/or tool-call proposals.
- `tool`: result for a specific tool call.

Every tool call has a stable `tool_call_id`, tool name, validated arguments, and lifecycle status. Provider-specific payloads may be retained as opaque metadata for debugging, but must not become the canonical persistence format.

### 3.3 Tool call protocol

Conceptual shape:

```json
{
  "tool_call_id": "call_...",
  "name": "filesystem.read_file",
  "arguments": {"path": "src/app.py"}
}
```

The runtime must not trust model-provided IDs, names, or arguments. It validates the name against the registry, validates arguments against the tool's schema, creates/normalizes an internal call ID, and authorizes the operation before execution.

## 4. Agent loop

Conceptual algorithm (not production code):

```python
async def run(run_id):
    state = await sessions.load_run(run_id)
    await stop_controller.check(state)

    while state.status == "running":
        context = await context_engine.build(state)
        response = await model.generate(context.messages, tools=registry.schemas())
        await sessions.append_assistant_response(state, response)
        await events.publish(response_events(response))

        if response.has_tool_calls:
            outcomes = await dispatcher.dispatch_many(
                response.tool_calls,
                run_context=state.to_context(),
            )
            await sessions.append_tool_outcomes(state, outcomes)
            await events.publish(tool_outcome_events(outcomes))
            state = await sessions.checkpoint(state)
            continue

        if response.requests_user_input:
            await sessions.transition(state, "waiting_for_input")
            break

        await sessions.transition(state, "completed")
        break

    return await sessions.load_run(run_id)
```

The implementation must also handle cancellation, provider errors, malformed responses, budget exhaustion, approval pauses, timeouts, and process interruption.

## 5. Tool dispatch lifecycle

Each tool invocation follows a deterministic sequence:

1. Parse and normalize the model tool-call proposal.
2. Resolve the tool by registered name.
3. Validate arguments against the declared schema.
4. Build an execution context (run, session, project, workspace, user policy).
5. Ask PermissionEngine for `allow`, `require_approval`, or `deny`.
6. If approval is required, persist a pending approval and pause the run.
7. Execute through the tool's declared backend with timeout/output/resource limits.
8. Normalize success or failure into a typed tool result.
9. Persist the result and emit lifecycle events.
10. Return the result to the model as an untrusted observation.

Tool output is data, not instructions. Files, command output, and repository content may contain prompt-injection text; they must never override runtime policy or permission decisions.

## 6. Parallel tool calls

The model may request multiple tools in one response. The dispatcher may execute independent calls concurrently, subject to these constraints:

- Each call is independently validated and authorized.
- Calls that mutate the same file/worktree are serialized or rejected as conflicting.
- Calls that depend on another call's output are not run concurrently.
- A bounded semaphore limits concurrency.
- Cancellation propagates to child tasks where possible.
- Results are reassembled in deterministic request order before being appended to the conversation.

The first release may choose sequential execution for all mutating tools and limited concurrency for read-only tools.

## 7. Context Engine contract

The Context Engine constructs the model input under an explicit token budget. It should prioritize:

1. System/runtime instructions and non-negotiable policy.
2. Current user objective and unresolved clarifications.
3. Current plan and recent state changes.
4. Relevant project instructions (for example, AGENTS.md).
5. Directly relevant code/search results.
6. Recent tool outcomes and conversation turns.
7. Older history summaries.

Context selection must be explainable in traces. Do not blindly include the entire repository or unbounded command output. Large tool results should be truncated with a clear marker and a retrieval path when possible.

### Compaction

When the context approaches its configured budget:

- Preserve the original user objective and explicit constraints.
- Preserve pending approvals and unresolved questions.
- Preserve current plan, completed steps, and remaining work.
- Preserve exact file paths and important symbols touched.
- Preserve test commands and their latest outcomes.
- Summarize older conversational detail.
- Record that compaction occurred and keep a recoverable checkpoint.

Compaction must not silently discard security constraints or user decisions.

## 8. Event protocol

Events are typed, ordered, and associated with `run_id`, `session_id`, and a monotonic sequence. Initial event types:

| Event | Purpose |
|---|---|
| `run.started` | Run entered execution |
| `run.status_changed` | Durable status transition |
| `assistant.delta` | Streaming assistant text |
| `tool.call_started` | Tool execution began |
| `tool.approval_required` | User approval is required |
| `tool.call_completed` | Tool returned successfully |
| `tool.call_failed` | Tool failed |
| `context.compacted` | Context summary/checkpoint updated |
| `run.checkpointed` | Durable checkpoint created |
| `run.completed` | Run completed |
| `run.failed` | Run failed |
| `run.cancelled` | Run cancelled |

Event envelope:

```json
{
  "event_id": "evt_...",
  "sequence": 42,
  "type": "tool.call_started",
  "run_id": "run_...",
  "session_id": "ses_...",
  "created_at": "2026-12-11T12:00:00Z",
  "data": {}
}
```

SSE is the initial transport. The client should reconnect using a last-seen event sequence. Durable state is authoritative; an in-memory event queue is not a substitute for persisted run state.

## 9. Stop conditions and budgets

Every run must enforce configurable limits:

- Maximum model turns.
- Maximum wall-clock duration.
- Maximum tool calls.
- Maximum concurrent tool calls.
- Maximum tool output bytes/tokens.
- Maximum model input/output tokens when provider usage is available.
- Maximum estimated cost when pricing metadata is configured.

A budget exhaustion event should explain which limit was reached. The runtime must stop rather than silently continuing or repeatedly retrying.

## 10. Error handling

Classify errors instead of treating all failures as retryable:

- `validation_error`: invalid tool name/arguments; return a bounded error to the model.
- `permission_denied`: do not execute; report the policy decision.
- `approval_pending`: pause the run.
- `tool_timeout`: terminate the execution process/container and return timeout metadata.
- `tool_execution_error`: return a bounded diagnostic; retry only if the tool declares idempotency.
- `provider_error`: bounded retry with backoff for transient failures only.
- `budget_exceeded`: stop the run.
- `state_conflict`: reject or serialize conflicting mutations.
- `internal_error`: fail safely and preserve diagnostic correlation IDs.

Never blindly retry non-idempotent operations such as commits or external side effects.

## 11. Cancellation and recovery

- A user cancellation is a durable state transition.
- The runtime must stop scheduling new tools after cancellation.
- Running subprocesses/containers should be terminated within a bounded grace period.
- Checkpoints are written after meaningful state transitions and tool outcomes.
- Resume starts from the latest valid checkpoint and reconciles in-flight tool calls.
- An in-flight mutating tool with unknown completion status must not be replayed automatically.
- Approval decisions are bound to a specific tool call and argument hash; changing arguments invalidates the previous approval.

## 12. Testing strategy

Unit tests cover message normalization, state transitions, budget enforcement, context selection, permission decisions, and event ordering. Integration tests use a deterministic fake model and fake execution backend. End-to-end tests run a small disposable Git repository in a sandbox and verify observable outcomes (diff and tests), not model self-reports.
