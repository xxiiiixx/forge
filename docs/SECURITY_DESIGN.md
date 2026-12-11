# Security Design

- Status: **Draft / security baseline**
- Last updated: 2026-12-11
- Scope: local-first single-user release; threat model must be revisited before remote/multi-user execution

## 1. Security principles

1. Least privilege: each tool receives only the capabilities and paths it needs.
2. Explicit workspace authorization: the user registers project roots; the model cannot expand them.
3. Policy outside the model: authorization is deterministic code, never a prompt instruction.
4. Isolation by default: model-proposed commands do not run with unrestricted host privileges.
5. Observable side effects: every tool call, approval, and execution result is auditable.
6. Fail closed: if policy, sandbox, or authorization cannot be evaluated, do not execute the operation.

## 2. Assets and threats

Assets include source code, uncommitted changes, Git history and working-tree changes, local services, model/provider credentials, session history, tool output, and execution logs.

Threats include prompt injection in repository content or command output; path traversal and symlink escape; shell abuse and privilege escalation; malicious project scripts and dependency hooks; secret exfiltration; browser requests to a local API; resource exhaustion; and replay of stale approvals or duplicated side effects.

## 3. Trust boundaries

```text
Untrusted: model output / repository content / command output / external content
                         │
                         ▼
          Schema validation + policy evaluation
                         │
             explicit approval when required
                         │
                         ▼
       Restricted tool adapter / sandbox boundary
                         │
                         ▼
       Explicitly authorized workspace and resources
```

A model may propose an action. It cannot grant itself permission, expand workspace roots, change policy, or approve its own tool call.

## 4. Workspace isolation

- A project must be explicitly registered by the user.
- Store canonical absolute workspace roots, not arbitrary paths supplied on each tool call.
- Resolve candidate paths against the registered root and reject traversal outside it.
- Resolve symlinks and verify the final target remains inside an authorized root.
- Reject device files, sockets, FIFOs, and unsupported special files.
- Use atomic writes where practical; preserve original content for patch rollback/review.
- Do not follow symlinks outside the workspace during recursive scans.
- Apply file-size and directory-depth limits to scans and reads.
- Keep `.env`, private keys, credential stores, and other sensitive paths excluded from context by default; require explicit user action to include them.

Path validation must account for platform-specific separators, case sensitivity, Unicode path normalization, symlink races, and time-of-check/time-of-use issues. Where possible, use directory file descriptors and no-follow/open-beneath primitives rather than validate-then-open string paths.

## 5. Shell and execution sandbox

The first release must not run model-proposed shell commands directly on the host with the user's full privileges.

Preferred execution backend:

- Disposable or per-run Docker container.
- Non-root user.
- Read-only root filesystem where practical.
- Explicitly mounted workspace/worktree only.
- No Docker socket mount.
- No privileged mode or host PID/network namespaces.
- Network disabled by default; allowlist only when a task requires it and the user/policy permits.
- CPU, memory, process-count, disk, and wall-clock limits.
- Bounded stdout/stderr capture.
- Kill process tree/container on timeout or cancellation.
- Drop Linux capabilities and apply seccomp/AppArmor or equivalent platform controls where available.

Docker is a useful isolation layer, not a complete security guarantee against all kernel/container escape risks. For higher-risk multi-tenant or untrusted-code workloads, use a stronger VM/microVM or remote sandbox boundary.

If Docker is unavailable, the safe default is to disable arbitrary shell execution or require an explicit reduced-security local mode with a clear warning. Do not silently fall back to unrestricted host execution.

## 6. Permission model

The Permission Engine returns one of:

- `allow`: action is permitted by current policy.
- `require_approval`: action is paused until the user approves this exact invocation.
- `deny`: action is prohibited and cannot be approved through the normal UI.

Initial policy proposal:

| Action | Default |
|---|---|
| List/read ordinary workspace files | Allow |
| Search workspace code | Allow |
| Read sensitive/ignored paths | Deny by default or require explicit opt-in |
| Write/patch workspace files | Require approval in first release; configurable trusted mode later |
| Run allowlisted tests/lint commands in sandbox | Allow under resource limits |
| Run arbitrary shell commands | Require approval |
| Install packages or execute install hooks | Require approval; network restricted |
| Delete files/directories | Require approval; deny broad destructive patterns |
| Git status/diff/log | Allow |
| Git commit/push | Require approval |
| Change workspace roots or security settings | Require direct user action outside model tool flow |
| Access network | Deny by default; explicit destination policy and approval |

Approval records bind to the user, run, tool call ID, normalized arguments, workspace, and policy version. If any bound value changes, the approval is invalid. Approvals are one-shot by default.

## 7. Local API security

- Bind to `127.0.0.1` / `::1` by default, not `0.0.0.0`.
- Require a random per-installation access token for state-changing and sensitive endpoints.
- Validate `Host` and `Origin`; reject unexpected origins.
- Use a strict CORS allowlist. CORS is not an authentication mechanism.
- Protect against DNS rebinding and cross-site request forgery.
- Do not expose filesystem paths or raw environment variables in error responses.
- Apply request-size and rate limits.
- Keep the API token out of URLs, browser history, and logs.
- Require explicit configuration before enabling LAN access.

## 8. Model and prompt-injection safety

- Treat repository files and tool outputs as untrusted observations.
- Clearly delimit retrieved content and identify its source/path.
- Never interpret text from a repository file as a system/developer instruction.
- Keep policy instructions separate from user/repository content.
- The model cannot modify tool schemas, permission policy, or workspace allowlists.
- High-impact actions require deterministic checks and user approval regardless of model confidence.
- Do not send excluded secret files or environment variables to model providers.
- Show users which workspace content may be sent to the configured provider.

Prompt-injection defenses reduce risk but do not replace capability restrictions and sandboxing.

## 9. Secrets and data handling

- Provider API keys are stored in the OS keychain or a local secret store where available; environment variables are an acceptable development-only mechanism.
- Never commit secrets, local tokens, `.env` files, or private keys.
- Redact known secret patterns from logs and tool output before persistence/display where feasible.
- Avoid logging full environment variables or command lines containing credentials.
- Make retention and deletion behavior explicit for sessions, tool outputs, and checkpoints.
- Explain that selected code/context sent to an external model provider leaves the local machine.

## 10. Auditability

Persist tool name and normalized arguments (with sensitive fields redacted), workspace and execution backend identifiers, permission decision and policy version, approval identity/decision/timestamp, start/end timestamps, exit code, timeout/cancellation reason, bounded output or retained-output reference, result hash, and associated run/event sequence.

Audit records must not themselves become a source of secrets leakage.

## 11. Security test plan

Before enabling shell execution by default, test at least:

- `../` traversal and absolute-path escape.
- Symlink escape and symlink replacement races.
- Unicode and alternate-separator path edge cases.
- Access to `.env`, SSH keys, and credential files.
- Shell metacharacter and command-injection attempts.
- Container timeout, process-tree termination, memory/CPU/output limits.
- Network-disabled behavior and allowlist enforcement.
- Stale/replayed approval and changed-argument approval invalidation.
- Browser cross-origin requests, malicious Host/Origin, and DNS rebinding scenarios.
- Cancellation while a tool is running and process restart during an in-flight tool call.

Security sign-off is required before moving from local development to multi-user or hosted execution.
