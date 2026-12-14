# 智能体运行时设计

- 文档状态：**运行时设计基线（协议、核心循环和 SQLite 仓储部分已实现）**
- 最后更新：2026-12-14
- 适用范围：单智能体运行循环、工具执行、事件流、暂停与恢复

## 当前实现状态

| 能力 | 状态 | 代码位置 / 说明 |
|---|---|---|
| 消息、工具调用、模型响应、运行状态与预算模型 | 已实现 | `src/forge/models/` |
| RuntimeEvent 与事件载荷协议 | 已实现 | `src/forge/events/runtime_event.py` |
| ModelAdapter 协议 | 已实现 | `src/forge/runtime/model_adapter.py`；没有真实供应商适配器 |
| AgentRuntime 核心循环 | 已实现 | `src/forge/runtime/agent_runtime.py`；持久化运行自动认领运行租约、维持 Worker 心跳，并在状态与工具执行边界验证 fencing token |
| StopController | 已实现 | `src/forge/runtime/stop_controller.py` |
| ToolRegistry / ToolDispatcher | 已实现 | `src/forge/tools/`；没有内置工具，权限决策由 PermissionEngine 提供 |
| SQLiteEventStore / Outbox | 已实现 | `src/forge/persistence/event_store.py` |
| SQLiteRuntimeStore | 已实现并已接入 | `src/forge/persistence/runtime_store.py`；包含工具调用日志、审批请求与一次性决策账本（schema v5）、Worker/Run 双层租约、心跳续租和 fencing |
| 上下文构建与压缩 | 未实现 | `context/` 目前只有包占位文件 |
| PermissionEngine / ToolDispatcher | 已实现第一版 | `src/forge/security/permissions.py` 与 `src/forge/tools/dispatcher.py`；allow/deny 决策直接控制执行，require_approval 必须提供完全匹配的审批绑定，并由 AgentRuntime 协调持久化审批 |
| 工具调用执行日志 | 已实现 | `tool_invocations` 表按 assistant 消息顺序和 call_index 记录 prepared / executing / not_executed / succeeded / failed、参数摘要和 replay_safe 策略 |
| RecoveryPlanner | 已实现 | `src/forge/runtime/recovery_planner.py`；校验消息、工具调用、结果和预算，生成 execute / replay / reuse_result / manual_review 动作 |
| RecoveryCoordinator | 已实现第一版 | `src/forge/runtime/recovery_coordinator.py`；安全重新入队，并提供默认拒绝、可注入授权策略的工具结果人工对账入口 |
| AgentRuntime 恢复执行 | 已实现第一版 | `AgentRuntime.resume()` 重建会话历史、执行 prepared、重放 replay_safe、复用已提交结果；非安全重放保持中断并阻止自动执行 |
| WorkerLeaseReaper | 已实现第一版 | `src/forge/runtime/worker.py`；周期扫描 Worker/Run 租约，将失联 running 任务原子标记为 interrupted |
| WorkspaceRegistry / WorkspacePathResolver | 已实现第一版 | `src/forge/workspaces/registry.py`；进程内登记目录、规范化根路径并校验跨平台相对路径 |
| WorkspaceFileReader | 已实现第一版 | `src/forge/workspaces/file_access.py`；通过 dirfd/O_NOFOLLOW 读取普通文件，拒绝符号链接/特殊文件并限制读取字节数 |
| Workspace read tool | 已实现第一版 | `src/forge/workspaces/tools.py`；注册 `workspace.read_file`，通过 ToolDispatcher 授权、参数校验、超时与输出限制执行 |
| Workspace search tool | 已实现第一版 | `src/forge/workspaces/file_access.py` 与 `tools.py`；目录文件描述符安全遍历、字面文本匹配、凭据/生成目录排除及多维扫描上限 |
| FastAPI 应用入口 | 已实现第一版 | `src/forge/api/app.py`；应用 lifespan 打开/关闭 SQLite 仓储并管理 WorkerLeaseReaper；提供宿主注入认证/授权的审批查询与决策 API |
| SSE 发布与断线续传 | 未实现 | 事件可持久化和按游标读取，尚无 SSE 服务 |

当前测试替身是 `tests/conftest.py` 中的 `ScriptedModelAdapter`，只用于确定性测试，不代表已经接入真实模型供应商。恢复集成测试已覆盖 SQLite 重启后的工具恢复；Worker 租约测试覆盖心跳续租、fencing、过期回收、后台扫描，以及失联任务重新进入 AgentRuntime.resume() 的完整链路；端到端测试目录仍只有占位文件。

## 1. 设计目标

运行时是整个产品的核心。它必须与模型供应商解耦，可以脱离 Web 服务单独测试，具备可观测性，支持取消，能够强制执行资源限制，并且可以从持久化状态中恢复。

第一版只实现单智能体循环，子智能体和多智能体调度暂不纳入首个版本。

## 2. 运行时边界

```text
AgentRuntime（智能体运行时）
  ├── ModelAdapter（模型适配器）
  ├── ContextEngine（上下文引擎）
  ├── ToolRegistry（工具注册表）
  ├── ToolDispatcher（工具调度器）
  │     └── PermissionEngine（权限引擎）
  ├── SessionManager（会话管理器）
  ├── EventPublisher（事件发布器）
  └── Budget / StopController（预算与停止控制器）
```

运行时负责协调这些接口，但不直接实现文件系统、Shell、Git 或 HTTP 操作。

## 3. 核心数据模型

### 3.1 运行状态

`RunState` 是单次运行的不可变状态快照。任何状态或进度变化都必须创建新快照，并递增 `revision`；持久化层使用旧 revision 作为条件执行原子更新，避免并发 worker 覆盖彼此的状态。

| 字段 | 含义 |
|---|---|
| `schema_version` | 持久化结构版本；当前为 1 |
| `run_id` / `session_id` | 运行任务及所属会话的唯一标识 |
| `project_id` | 已授权项目或工作区标识；非项目任务可为空 |
| `retry_of_run_id` | 新运行重试某个失败运行时，指向原运行 |
| `status` | 当前生命周期状态，见下方状态机 |
| `revision` | 单调递增的状态版本，用于乐观并发控制 |
| `message_cursor` | 该运行最后关联的会话消息序号；0 表示尚无消息 |
| `plan` | 可选的不可变结构化计划及步骤状态 |
| `step_count` / `tool_call_count` / `tool_result_count` | 已完成的模型轮数、已预留的工具调用次数和已纳入运行状态的工具结果数 |
| `token_usage` | 已知的累计输入和输出 Token 用量；未知计数保持为空 |
| `budget` | 本次运行的明确资源上限 |
| `pending_approvals` | 当前等待用户决策的 Forge 内部 ToolCall ID |
| `pending_input_id` | 当前等待用户补充信息的请求标识 |
| `checkpoint_seq` | 最近成功持久化的检查点序号；0 表示尚无检查点 |
| `resume_count` | 从 interrupted 恢复并重新入队的次数 |
| `failure` | 失败时保存的脱敏错误代码和描述 |
| `created_at` / `updated_at` | 创建和最近一次持久化更新时间 |
| `started_at` / `finished_at` | 首次开始时间及进入终态的时间 |
| `cancel_requested_at` | 取消请求时间 |
| `last_interrupted_at` | 最近一次检测到进程中断的时间 |

所有时间戳必须带时区并统一存为 UTC。RunState、RunBudget、RunPlan、计划步骤和失败摘要均为不可变模型；未知字段一律拒绝。持久化状态使用带版本号的 JSON 结构，不得使用 pickle。

#### 3.1.1 预算与计划

每个 RunState 必须显式提供 RunBudget，不允许缺省为无限制运行。第一版强制设置最大模型轮数、运行时长、工具调用次数、并发工具数和单次工具输出字节数；Token 与预估费用上限在供应商或计价信息可用时配置。运行时必须执行这些限制，不能只把它们作为记录字段。

RunPlan 由目标和有序步骤组成。步骤状态为 `pending`、`in_progress`、`completed`、`skipped` 或 `blocked`。计划不是权限来源，模型生成或更新计划不能绕过工具校验和审批。

#### 3.1.2 状态迁移

| 当前状态 | 允许的下一状态 | 迁移规则 |
|---|---|---|
| `queued` | `running`、`cancelled` | 开始调度，或在尚未开始时取消 |
| `running` | `waiting_for_approval`、`waiting_for_input`、`cancelling`、`completed`、`failed`、`interrupted` | 执行、等待、完成、失败或中断 |
| `waiting_for_approval` | `queued`、`cancelled` | 所有待审批调用都已处理后重新排队，等待 Worker 重新认领；用户取消则取消运行 |
| `waiting_for_input` | `running`、`cancelled` | 用户补充消息已持久化后恢复；用户取消则取消运行 |
| `cancelling` | `cancelled` | 停止新调度并完成正在运行的子进程或容器终止 |
| `interrupted` | `queued`、`failed`、`cancelled` | 仅通过恢复校验重新入队；无法安全恢复时失败或由用户取消 |
| `completed`、`failed`、`cancelled` | 无 | 终态，不允许原地重新启动 |

状态模型提供专用操作，避免绕过等待与恢复语义：

- `resolve_tool_approval(run_id, approval_id, approved, reviewer_id)` 将用户决策与审批事件原子持久化。每次决策移除对应的待审批调用；只有最后一个审批处理完毕后才将运行重新排队，由 Worker 重新认领。用户拒绝某个调用时，将拒绝记录为该调用的失败工具结果，不执行处理函数，也不自动取消整个任务。`reviewer_id` 必须来自宿主已认证身份。
- `provide_input(message_sequence)` 只在用户补充消息已经写入 MessageStore 后调用，并在同一数据库事务中推进 `message_cursor` 和恢复 `running`。
- 正在执行的任务收到取消请求后先进入 `cancelling`，不再调度新工具；子进程或容器终止后再进入 `cancelled`。排队或等待中的任务可以直接取消。
- `completed`、`failed`、`cancelled` 是终态。重试失败任务时创建新的 `run_id`，并通过 `retry_of_run_id` 关联原运行，不复用已终结的状态记录。

#### 3.1.3 中断恢复

`interrupted` 表示执行进程意外消失，不代表任务失败。恢复协调器必须在重新入队前完成三项检查，并通过 `ResumeValidation` 明确报告结果：

1. **检查点有效：** 验证最近检查点的结构版本、完整性和引用的数据；如果尚未创建检查点，必须验证可从初始持久化输入安全重建。
2. **工具调用已对账：** 对每个未完成调用确认它尚未开始、已经完成且结果已持久化，或由工具实现者显式声明 `replay_safe`。结果未知且没有安全重放承诺的调用不得自动重放。
3. **预算仍有效：** 重新计算已消耗步骤、Token、工具调用及运行时长，确认剩余预算足够继续执行。

三项检查全部通过后，RecoveryCoordinator.resume() 才能将任务转为 queued；AgentRuntime.resume() 随后加载完整会话历史，将 queued 原子迁移为 running，并消费恢复动作。若进程在重新入队后、运行时接管前退出，下一次恢复可幂等接管 queued + resume_count 状态，不重复增加恢复次数。任一安全检查失败时，interrupted 状态保持不变。

当前 RecoveryPlanner 已实现工具调用、参数摘要、结果消息和预算核对；RecoveryCoordinator 负责读取 SQLite 快照、提供 message_cursor 以内的完整会话历史校验，并在同一事务中提交 interrupted -> queued 状态变化和 RUN_STATUS_CHANGED 事件。当前仓储尚无检查点读取能力，因此非零 checkpoint_seq 会阻止自动恢复。AgentRuntime.resume() 加载同一游标内的完整会话历史，并按计划顺序处理工具调用：prepared 首次执行、replay_safe executing 安全重放、终态结果复用；manual_review 会阻止重新入队。重放前还会检查当前工具注册表仍将该工具标记为 replay_safe。

对于结果未知且不可安全重放的工具调用，RecoveryCoordinator.reconcile_tool_call() 提供第一版人工对账入口：

- 只接受已处于 interrupted 的运行，以及租约已失效的 executing 且 `replay_safe=False` 调用；仍持有有效租约的 Worker 不会与人工操作并行。
- 调用方必须注入 `reconciliation_authorizer`；未配置授权策略时默认拒绝。宿主应用必须把 reviewer_id 绑定到已认证操作者，不能信任用户自行填写的身份。
- `confirmed_not_executed` 将调用标记为 `not_executed`，保留开始/核对时间与审计事件；恢复计划随后允许首次执行。
- `confirmed_succeeded` / `confirmed_failed` 必须提供与原始 ToolCall 匹配的 ToolResult；工具结果消息、调用终态、RunState 计数、审计事件和 Outbox 在同一事务中提交，恢复时复用结果而不再次执行工具。
- `TOOL_CALL_RECONCILED` 事件记录 reviewer_id、evidence_summary、核对结论及结果消息引用。当前只提供 Runtime 服务与持久化原语，尚无人工对账 UI 或内置 API 身份认证；审批查询/决策 API 依赖宿主注入身份解析和运行访问授权。PermissionEngine 与 AgentRuntime 审批执行链已接通。

第一版 `RecoveryPlanner` 已实现为无副作用的纯决策组件。调用方从 `SQLiteRuntimeStore` 读取当前 run 的完整消息和工具调用记录后，将快照传给 `plan(state, messages, tool_invocations)`。Planner 会校验消息归属和游标、assistant 消息与工具调用 ID / 顺序 / 参数 SHA-256、工具结果与 tool 消息、模型轮数及工具调用计数，并重新计算运行时长、模型轮数和已配置 Token 预算。

工具动作按原始 assistant 消息顺序生成：

- `prepared` → `execute`：记录已创建，但执行处理函数尚未开始。
- `executing + replay_safe` → `replay`：工具实现明确承诺结果未知时可安全重放。
- `executing + !replay_safe` → `manual_review`：副作用结果未知，阻止自动恢复。
- `succeeded / failed` → `reuse_result`：复用已经与 tool 消息原子提交的结果。

若最后一条 assistant 消息没有工具调用，Planner 会因持久化协议没有保存模型 `finish_reason` 而拒绝自动恢复，避免把旧版本遗留或异常写入的最终回答误当成可继续的对话。当前 AgentRuntime 已将最终 assistant 消息、completed 状态、`RUN_COMPLETED` 事件及 Outbox 放入同一 SQLite 事务；正常的新版本执行不会留下“最终回答已保存但运行仍为 running”的中间状态。已配置费用上限但缺少累计费用账本时，也会判定预算无法验证。Planner 只返回 `RecoveryPlan` 和 `ResumeValidation`，不会修改数据库、重放工具或调用 `RunState.resume()`；这些动作留给后续 RecoveryCoordinator。

#### 3.1.4 消息、检查点与并发写入

RunState 不嵌入完整消息历史，消息由独立的 MessageStore 持久化。MessageStore 以 `session_id + sequence` 作为会话内的消息排序与唯一定位依据，并为每条消息记录全局唯一的 `message_id` 和所属 `run_id`。`sequence` 必须在数据库事务中分配，保证同一会话内严格递增且不会因并发写入产生重复值；`run_id` 应建立索引，以便读取单次运行的消息。RunState 通过 `message_cursor` 记录该运行已关联的消息位置，游标只能严格递增。

`checkpoint_seq` 从 1 开始连续递增；只有检查点内容成功持久化后才推进序号。状态更新、消息追加、审批决策和事件序号应在需要保持一致的数据库事务中提交。持久化层使用 `WHERE run_id = ? AND revision = ?` 进行 compare-and-swap；revision 不匹配时返回 `state_conflict`，由调用方重新加载最新状态，不能覆盖写入。

### 3.2 消息协议

Forge 使用自己的消息协议，不直接把 OpenAI、Anthropic 等模型供应商的消息对象作为内部数据结构。模型适配器负责在供应商格式与 Forge 消息协议之间转换。

第一版消息采用文本内容，支持四种角色：

| 角色 | 含义 | 内容要求 |
|---|---|---|
| `system` | 运行时提供的系统指令和策略上下文 | 必须提供正文 |
| `user` | 用户输入的任务或补充说明 | 必须提供正文 |
| `assistant` | 模型生成的回复 | 可以为空，例如仅发起结构化工具调用时 |
| `tool` | 工具执行后返回的结果 | 必须关联工具名称和调用标识 |

#### 3.2.1 消息字段

| 字段 | 类型 | 规则 |
|---|---|---|
| `id` | UUID | 自动生成，作为消息唯一标识 |
| `role` | MessageRole | 只能是 `system`、`user`、`assistant`、`tool` |
| `content` | 字符串或空值 | 第一版只承载文本；assistant 可以为空 |
| `tool_calls` | ToolCall 元组 | 仅 assistant 消息使用；按模型返回顺序保存，可以包含多个调用 |
| `name` | 可选字符串 | 仅工具消息使用，表示工具名称 |
| `tool_call_id` | 可选 UUID | 仅工具消息使用，关联 Forge 内部生成的工具调用标识 |
| `is_error` | 布尔值 | 仅工具消息使用，表示该结果是否为执行失败 |
| `created_at` | 带时区的日期时间 | 默认使用当前 UTC 时间；输入的其他时区会转换为 UTC |

#### 3.2.2 校验规则

- 消息创建后不可变更，修改内容应创建新消息。
- `system` 和 `user` 消息必须提供 `content`，但允许空字符串由上层业务策略进一步判断。
- `assistant` 消息允许 `content` 为空，以兼容只包含结构化工具调用的模型响应；可以包含零个或多个 `tool_calls`。
- `tool_calls` 只能出现在 `assistant` 消息中，其他角色不得携带工具调用。
- `tool` 消息必须提供 `content`、非空的 `name` 和 `tool_call_id`；`tool_call_id` 使用对应 ToolCall 的内部 UUID。
- `is_error` 仅用于 `tool` 消息，默认值为 `false`；其他角色不得将其设为 `true`。
- 非 `tool` 消息不得设置 `name` 或 `tool_call_id`。
- 时间必须包含时区；不接受无时区时间。
- 拒绝协议中未定义的字段，避免供应商私有字段渗入内部协议。
- 消息必须能够稳定地序列化为 JSON，以便后续持久化和事件传输。

#### 3.2.3 工具调用的边界

工具调用使用独立的强类型 ToolCall 协议，并通过 `assistant` 消息的 `tool_calls` 字段关联。消息中保存的是 Forge 内部协议对象，不直接保存模型供应商的原始工具调用结构。

第一版暂不包含图片、音频等多模态内容。未来需要支持多模态时，再通过明确的内容块协议扩展，不直接改变现有文本字段的含义。

### 3.3 工具调用协议

ToolCall 只描述模型提出的调用请求，不描述工具是否已经执行，也不保存执行状态。执行状态由运行时后续独立管理，执行结果由 ToolResult 协议表达。

#### 3.3.1 工具调用字段

| 字段 | 类型 | 规则 |
|---|---|---|
| `id` | UUID | Forge 内部生成的唯一标识；创建时默认生成 |
| `name` | 字符串 | 工具注册名称，不能为空，不能包含首尾空白 |
| `arguments` | JSON 对象 | 工具参数，必须是合法 JSON 对象，允许嵌套对象和数组 |
| `source_id` | 可选字符串 | 模型供应商返回的原始调用标识，仅用于追踪和关联 |

#### 3.3.2 示例

```json
{
  "id": "7d2e2f80-4b42-4a42-9d20-b2c7d5a9e2d1",
  "name": "filesystem.read_file",
  "arguments": {
    "path": "README.md"
  },
  "source_id": "provider-call-123"
}
```

`source_id` 可以不存在。没有供应商原始调用标识时，ToolCall 仍然可以正常使用。

#### 3.3.3 标识与校验规则

- `id` 是 Forge 内部标识，由 Forge 创建；模型供应商返回的 ID 不得直接用作内部 `id`。
- 模型适配器应将供应商原始调用 ID 原样保存在可选的 `source_id` 中。
- 内部调度、权限审批、执行结果关联和后续恢复只使用 Forge 的 `id`，不依赖 `source_id`。
- `name` 必须是非空工具名称；工具是否已注册由 ToolRegistry 在调度阶段检查。
- `arguments` 必须是 JSON 对象。模型供应商若以 JSON 字符串返回参数，适配器必须先解析并校验，再创建 ToolCall。
- ToolCall 创建后，`arguments` 中的对象和数组必须递归不可变；序列化时再转换为标准 JSON 字典和列表，避免审批或调度期间参数被意外篡改。
- 拒绝非有限浮点数，避免 JSON 序列化时将其悄悄转换为 `null`。
- 拒绝协议中未定义的字段，避免供应商私有数据进入核心协议。
- ToolCall 不包含执行状态、开始时间、结束时间、退出码或执行结果。

#### 3.3.5 工具定义与注册表

`ToolDefinition` 是向模型公开的不可变工具描述，包含唯一名称、非空用途说明和参数 JSON Schema；另有默认 `False` 的运行时元数据 `read_only`，只有明确无副作用的工具才能设为 `True`，该字段不会导出给模型供应商。参数 Schema 的根类型必须为 `object`；如果提供 `properties`、`required` 或 `additionalProperties`，注册时会检查其基础结构。注册后，Schema 中的嵌套对象和数组也不可修改。

`ToolRegistry` 负责按注册顺序管理 `ToolDefinition`：

- `register(tool)` 注册工具；同名注册明确报错，不静默覆盖。
- `get(name)` 按名称查找；名称不存在时抛出 `ToolNotFoundError`。
- `unregister(name)` 注销指定工具；名称不存在时同样明确报错。
- `list_tools()` 返回按注册顺序排列的不可变元组。
- `schemas()` 返回 `name`、`description` 和 `parameters` 三个字段组成的独立 JSON Schema 快照，可直接传给 `ModelAdapter.generate(tools=...)`。调用方修改导出副本不会影响注册表。

注册表只管理工具元数据，不保存可执行函数、不执行参数校验、不作权限判断，也不调度工具。建议在运行开始前完成工具注册；运行期间的动态变更由上层运行时协调。

#### 3.3.4 与消息及执行结果的关联

- 一条 assistant 消息可以包含多个 ToolCall，顺序与模型响应中的调用顺序一致。
- 每个工具结果的 `tool_call_id` 使用对应 ToolCall 的内部 `id`，而不是供应商的 `source_id`。
- 工具结果的 `name` 应与对应 ToolCall 的 `name` 一致。
- 工具调用的执行状态属于运行时对象，不属于 ToolCall；执行结果由 ToolResult 协议承载。

### 3.4 工具结果协议

ToolResult 描述一次工具调用的最终结果，不负责记录执行过程。第一版只支持文本结果，并将成功与失败设计为互斥结构。

#### 3.4.1 结构化错误 ToolError

| 字段 | 类型 | 规则 |
|---|---|---|
| `code` | 字符串 | 稳定、机器可读的错误代码，使用小写字母、数字和下划线 |
| `message` | 字符串 | 经过脱敏处理、可供模型理解的错误描述 |

错误代码应表达错误类别，例如 `permission_denied`、`not_found`、`tool_timeout` 和 `tool_execution_error`。错误代码是协议标识，不应包含动态错误详情。

ToolError 不应携带原始异常对象、堆栈、环境变量、密钥或其他敏感信息。负责创建 ToolError 的执行层必须先对错误信息进行筛选和脱敏。

#### 3.4.2 ToolResult 字段

| 字段 | 类型 | 规则 |
|---|---|---|
| `tool_call_id` | UUID | 对应 ToolCall 的 Forge 内部唯一标识 |
| `name` | 字符串 | 实际执行的工具名称，必须与对应 ToolCall 一致 |
| `content` | 可选字符串 | 成功时的文本结果；允许空字符串 |
| `error` | 可选 ToolError | 失败时的结构化错误 |

ToolResult 必须且只能包含以下两种形式之一：

- 成功：`content` 不为空值，`error` 为空值。空字符串仍然表示成功。
- 失败：`content` 为空值，`error` 包含有效的 ToolError。

不允许两者都为空，也不允许两者同时存在。ToolResult 不包含执行状态、开始时间、结束时间、耗时、退出码或重试次数；这些信息属于后续的 ToolExecution。

#### 3.4.3 与工具消息的转换约定

ToolResult 转换为 `Message(role=tool)` 时，使用以下映射：

| Message 字段 | 成功结果 | 失败结果 |
|---|---|---|
| `name` | ToolResult.name | ToolResult.name |
| `tool_call_id` | ToolResult.tool_call_id | ToolResult.tool_call_id |
| `content` | ToolResult.content | ToolError 的 JSON 文本，保留 `code` 和 `message` |
| `is_error` | `false` | `true` |

失败结果的 `content` 使用 JSON 文本承载结构化错误，避免在传给模型时丢失错误代码；`is_error` 则保留明确的错误语义。消息转换层应使用稳定的 JSON 序列化方式。

ToolResult 的数据模型本身不负责执行该转换，也不负责校验它与历史 ToolCall 的对应关系。运行时调度器必须验证 `tool_call_id` 和 `name` 与原始调用一致。

运行时仍不得信任模型提供的工具名称或参数。调度前必须检查工具是否注册、按工具声明校验参数，并执行权限判断。

### 3.5 模型响应协议

ModelResponse 是模型适配器返回给运行时的统一完整响应。模型适配器负责把供应商原始响应转换为 Forge 协议；运行时不直接依赖供应商字段。

ModelResponse 包装已有的 assistant Message，不重复定义消息正文或工具调用字段。Message 表达模型生成的内容，ModelResponse 表达本次模型响应的结束原因、用量和供应商追踪信息。

#### 3.5.1 ModelResponse 字段

| 字段 | 类型 | 规则 |
|---|---|---|
| `message` | Message | 必须是 `role=assistant` 的消息，承载文本和零个或多个 ToolCall |
| `finish_reason` | FinishReason | 本次模型响应的结束原因 |
| `usage` | 可选 TokenUsage | 模型提供的 Token 使用统计；供应商未提供时为空 |
| `source_id` | 可选字符串 | 供应商原始响应 ID，仅用于追踪和诊断 |
| `is_refusal` | 布尔值 | 供应商明确标记本次响应为拒绝时设为 `true` |

#### 3.5.2 结束原因 FinishReason

第一版定义以下结束原因：

| 值 | 含义 |
|---|---|
| `end_turn` | 模型正常完成本轮回复 |
| `tool_calls` | 模型请求运行时执行一个或多个工具 |
| `max_tokens` | 模型输出达到本次生成的 Token 上限 |
| `content_filter` | 供应商内容过滤机制导致响应结束 |
| `unknown` | 适配器无法确定供应商响应的具体结束原因 |

模型拒绝与内容过滤是不同概念：`is_refusal` 表示供应商明确提供了拒绝标记；`content_filter` 表示供应商过滤机制导致响应结束。适配器不得仅凭回复文本猜测 `is_refusal`。

#### 3.5.3 TokenUsage

| 字段 | 类型 | 规则 |
|---|---|---|
| `input_tokens` | 可选非负整数 | 输入 Token 数；供应商未提供时为空 |
| `output_tokens` | 可选非负整数 | 输出 Token 数；供应商未提供时为空 |

整个 `usage` 对象可以为空，单个计数也可以为空。已提供的计数必须是非负整数。`None` 表示供应商未提供该计数，`0` 表示已知没有消耗，两者不能混淆；累计统计时不能把未知值直接当作零。总 Token 数由两个计数相加得到，不重复存储。

#### 3.5.4 校验规则

- `message.role` 必须为 `assistant`。
- 当 `message.tool_calls` 非空时，`finish_reason` 必须为 `tool_calls`。
- 当 `finish_reason=tool_calls` 时，必须至少包含一个 ToolCall。
- `is_refusal=true` 时，不允许同时包含 ToolCall。
- Token 计数必须是非负整数，不接受负数或布尔值。
- `source_id` 可以为空；如果提供，必须是非空白字符串。它只用于追踪，不参与 Forge 内部调度。
- ModelResponse 和其包含的消息均为不可变协议对象，并拒绝未定义字段。
- 模型请求失败不伪装成 ModelResponse，应通过独立异常机制表达。
- 第一版 ModelResponse 表示完整响应；流式输出的中间片段由后续 RuntimeEvent 协议承载。

模型适配器应负责将供应商的结束原因、用量、拒绝标记和原始响应 ID 映射到上述字段。不同供应商没有提供的信息保持为空或使用 `unknown`，不得臆造。

### 3.6 模型适配器接口

核心接口定义在 `forge.runtime.model_adapter.ModelAdapter`，采用异步 Protocol，不依赖任何供应商 SDK：

```python
class ModelAdapter(Protocol):
    async def generate(
        self,
        *,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema] = (),
    ) -> ModelResponse: ...
```

- `messages` 只使用 Forge 的不可变 `Message` 协议；供应商消息格式由具体适配器负责转换。
- `tools` 使用供应商无关的工具定义，每项包含 `name`、`description` 和 JSON Schema `parameters`；具体供应商的函数调用包装格式不得泄漏到运行时。
- 适配器返回完整的 `ModelResponse`。流式增量输出留待后续单独设计，不以不完整响应伪装成完整响应。
- 供应商原始工具调用 ID 写入 `ToolCall.source_id`；Forge 内部 `ToolCall.id` 必须由 Forge 生成。
- 适配器只负责请求和协议转换，不执行工具、不判断权限，也不决定是否批准工具调用。
- 请求失败或响应无法转换时抛出 `ModelAdapterError`，不得构造伪造的 `ModelResponse`。
- 任务取消必须向上传播，不得被转换为普通供应商错误。
- 供应商密钥和私有原始响应不得进入消息、工具参数、运行状态或普通日志。

测试使用确定性的 `ScriptedModelAdapter`，按预设顺序返回响应并记录请求，不访问网络，也不依赖真实模型供应商。该测试替身只用于测试，不作为生产模型实现。


## 4. 智能体执行循环

第一阶段由 `AgentRuntime` 实现单次运行的核心模型—工具闭环；可选注入 `SQLiteRuntimeStore` 启用持久化模式。入口为：

```python
result = await runtime.run(state, messages)
```

其中 `state` 是 `RunState`，`messages` 是以最新 user 消息结束的标准消息序列。返回的 `AgentRunResult` 包含更新后的状态、完整内存消息序列，以及任务成功时的最终 assistant 消息。持久化模式要求传入 queued 状态；调用方传入的较早上下文仅用于本次模型请求，不会被重新归属或重复写入当前运行。

执行顺序：

1. 验证输入消息与运行状态；queued 任务迁移为 running。
2. 每次模型请求前由 StopController 检查取消、墙钟时长、模型轮数和 Token 预算。
3. 从 ToolDispatcher 所持有的同一个 ToolRegistry 导出工具 Schema，交给 ModelAdapter。
4. 收到响应后记录模型轮数和可确认的累计 Token 用量，并再次检查墙钟预算，避免超时返回的响应继续驱动后续操作。
5. finish_reason 为 tool_calls 时，先持久化 assistant 调用消息和 prepared 执行记录；ToolDispatcher 在处理函数启动前通过回调原子记录 executing 阶段与 `TOOL_CALL_STARTED` 事件。
6. 工具结果追加到消息历史后，将调用结果、tool 消息、RunState 结果计数和完成 / 失败事件原子提交，再回到模型请求步骤。
7. finish_reason 为 end_turn 且最终文本非空时，在同一事务中提交最终 assistant 消息、completed 状态、`RUN_COMPLETED` 事件及 Outbox；最终文本为空时，也将响应消息与 failed 状态及 `RUN_FAILED` 事件原子提交。模型错误、无效响应、未知结束原因或预算耗尽则迁移为 failed。
8. 外部 asyncio 任务取消向上传播，不会被伪装成普通模型或工具错误。

`AgentRuntime` 与 `ToolDispatcher` 必须共享同一个 StopController，确保模型请求和工具调用使用同一套运行预算时钟。模型请求和工具执行异常只写入经过脱敏的稳定错误摘要，不把异常原文暴露给模型或用户。

### 4.1 持久化执行模式与当前边界

向 `AgentRuntime` 注入 `SQLiteRuntimeStore` 后，执行循环会复用仓储的 `commit_run_update`，在单个 SQLite 事务中提交运行状态、会话消息、RuntimeEvent 和 Outbox：

- 启动时先创建 queued 运行，再原子提交 running 状态、本次最新 user 输入和 `RUN_STARTED` 事件。
- 每次模型响应后，原子保存更新后的模型轮数 / Token 用量状态及 assistant 消息。
- 模型返回工具调用时，在提交 assistant 消息的同一事务中创建 `prepared` 执行记录，保存工具名称、参数 SHA-256 摘要和显式 `replay_safe` 标记；工具调用预算在此时预留。
- ToolDispatcher 完成参数校验和授权后、调用处理函数之前，通过同步回调将记录从 `prepared` 迁移为 `executing`，并在同一事务中写入 `TOOL_CALL_STARTED` 事件。持久化失败时，处理函数不会启动。
- 持久化模式逐个调度工具调用，并在启动下一项前原子提交当前结果，缩小批次执行期间的崩溃窗口；内存模式仍可使用只读工具并发。
- 工具结果返回后，在同一事务中提交 RunState 的 `tool_result_count`、tool 消息、工具结果 JSON、`succeeded / failed` 阶段、完成 / 失败事件和 Outbox。
- `read_only` 只决定是否允许并发；`replay_safe` 是独立的恢复承诺，默认 `False`，必须由工具实现者明确保证重复调用不会产生额外副作用。
- 崩溃时 `prepared` 表示处理函数尚未开始；`executing` 表示结果可能未知；`succeeded / failed` 表示结果和 tool 消息已经原子保存。
- 正常完成、模型错误、无效响应和预算停止会保存对应终态及生命周期事件。
- 外部 asyncio 任务取消会尝试将运行迁移为 interrupted、写入 `RUN_INTERRUPTED` 事件，然后继续向调用方传播取消异常。
- 新建持久化运行仍只接受 queued 状态；恢复必须通过 AgentRuntime.resume()，不能把 interrupted 快照直接交给普通 run()。
- resume() 只接管已持久化为 interrupted 或此前已恢复重新入队的 queued 任务，并按 message_cursor 加载完整会话历史；不会重新写入旧 user 消息。
- interrupted -> queued 和 queued -> running 均通过 revision CAS 提交状态与生命周期事件；已重新入队任务可在运行时接管前再次启动时幂等接管。
- 只把新运行的最新 user 消息作为新输入写入会话仓储；更早上下文只参与首次模型请求，不会重复归属到本次运行。

AgentRuntime 已消费 RecoveryPlanner 的动作建议：prepared 调用首次执行，replay_safe executing 调用在重新验证当前注册策略后安全重放，succeeded / failed 调用复用已持久化结果。重放开始会再次写入 TOOL_CALL_STARTED 事件；结果、tool 消息、计数和完成事件仍原子提交。manual_review 会阻止自动恢复，运行保持 interrupted。
AgentRuntime 在持久化模式下先注册 Worker 心跳租约，再认领 queued 运行并取得独立的 RunLease。心跳会同步续租该 Worker 当前所有 running 任务；状态提交和工具处理函数启动前均在同一 SQLite 写事务中验证 Worker token、Run token 与过期时间。租约释放后保留 generation；再次认领会递增 generation，旧 Worker 的 fencing token 无法继续写入。
WorkerLeaseReaper 作为后台 asyncio Task 由 FastAPI 应用 lifespan 启动，周期检查过期租约、失效 Worker token，以及迁移前遗留的无租约 running 任务；回收时将 RunState 转为 interrupted，并与 RUN_INTERRUPTED 事件及 Outbox 原子提交。应用关闭时先设置 stop_event 并等待回收循环退出，再关闭 EventStore。queued 任务不被误判为中断，等待审批/输入的状态不由该回收器处理。当前尚未实现会话/运行任务 API、SSE 事件发布和人工对账 UI/API；审批查询/决策 API 已实现，但认证和资源授权由宿主注入。即使工具处理函数已经返回，只要结果事务尚未提交，记录仍为 executing；系统不宣称任意外部副作用具有 exactly-once 语义。若数据库提交失败，异常会向调用方传播，AgentRuntime 不会返回一个声称已持久化成功的结果。

ToolDispatcher 已使用 PermissionEngine 执行 allow/deny/require_approval 决策；SQLiteRuntimeStore 已持久化审批请求和一次性决策，并在工具执行边界原子消费批准凭据。AgentRuntime 已接通自动审批创建、暂停、批准/拒绝决策、原始工具批次恢复和崩溃后重新入队。宿主内置身份认证、Host/Origin 防护、审批 UI、上下文压缩、流式生成和运行中外部取消 API 暂不实现；审批 HTTP API 已提供宿主注入点。


## 5. 工具调度生命周期（已实现审批协调；审批 HTTP API 已提供，宿主认证/UI 尚未实现）

每次工具调用都必须遵循确定性的步骤：

1. 解析并规范化模型提出的工具调用。
2. 根据注册名称查找工具。
3. 按工具声明的结构校验参数。
4. 构建执行上下文，包括运行任务、会话、项目、工作区和用户策略。
5. 由 PermissionEngine 返回 `allow`、`require_approval` 或 `deny`。
6. 如果需要审批，持久化待审批记录并暂停运行任务。
7. 通过工具声明的后端执行操作，并施加时长、输出量和资源限制。
8. 将成功或失败结果规范化为有类型定义的工具结果。
9. 持久化结果并发布生命周期事件。
10. 将工具结果作为不可信观察数据返回给模型。

工具输出是数据，不是指令。文件内容、命令输出和代码仓库内容都可能包含提示词注入文本，绝不能覆盖运行时策略或权限决策。

## 6. 并行工具调用

模型可能在同一轮响应中请求多个工具。调度器可以并发执行相互独立的调用，但必须遵守以下约束：

- 每个调用都单独进行参数校验和权限判断。
- 修改同一文件或同一工作树的操作必须串行执行，或因冲突而拒绝。
- 依赖其他工具输出的调用不能并发执行。
- 使用有上限的信号量限制并发数。
- 尽可能将取消信号传递给子任务。
- 将结果按原始请求顺序重新排列，再写入对话历史。

第一版可以让所有修改类工具串行执行，只允许只读工具有限并发。

## 7. 上下文引擎接口（设计提案；尚未实现）

上下文引擎必须在明确的 Token 预算内构建模型输入。建议按以下优先级组织内容：

1. 系统与运行时指令，以及不可覆盖的安全策略。
2. 当前用户目标和仍待澄清的问题。
3. 当前计划和近期状态变化。
4. 相关项目指令，例如 AGENTS.md。
5. 与任务直接相关的代码和搜索结果。
6. 近期工具结果与对话轮次。
7. 更早历史记录的摘要。

上下文选择过程必须可以通过追踪信息解释。不能不加区分地塞入整个代码仓库，也不能无限保留命令输出。较大的工具结果应当截断并明确标记，必要时提供重新获取内容的路径。

### 上下文压缩

当上下文接近配置的预算上限时：

- 保留用户最初的目标和明确约束。
- 保留待审批操作和未解决的问题。
- 保留当前计划、已完成步骤和剩余工作。
- 保留准确的文件路径和已修改的重要符号。
- 保留测试命令及其最近一次执行结果。
- 对较早的对话细节进行摘要。
- 记录发生过压缩，并保存可恢复的检查点。

压缩过程不得悄悄丢弃安全约束或用户已经作出的决定。

## 8. 事件协议

Forge 使用版本化、不可变的 `RuntimeEvent` 信封。事件类型由运行时产生，不接受模型或工具输出自行指定事件名称。每个事件都关联 `event_id`、`run_id`、`session_id` 和事件发生时间；事件数据使用与事件类型一一对应的 Pydantic 模型，拒绝未定义字段。

### 8.1 事件类型

| 事件 | 类型化数据 | 用途 |
|---|---|---|
| `run.started` | `RunStartedData` | 运行首次开始执行 |
| `run.status_changed` | `RunStatusChangedData` | 持久化状态发生变化 |
| `run.input_required` | `RunInputRequiredData` | 等待用户补充信息 |
| `run.interrupted` | `RunInterruptedData` | Worker 或进程异常中断 |
| `run.budget_exceeded` | `RunBudgetExceededData` | 触发整数型步骤、时间、工具或 Token 预算上限 |
| `run.checkpointed` | `RunCheckpointedData` | 检查点成功持久化 |
| `run.completed` | `RunCompletedData` | 运行任务完成 |
| `run.failed` | `RunFailedData` | 运行任务失败 |
| `run.cancelled` | `RunCancelledData` | 取消流程完成 |
| `assistant.delta` | `AssistantDeltaData` | 模型文本流式片段 |
| `tool.call_started` | `ToolCallStartedData` | 工具开始执行 |
| `tool.approval_required` | `ToolApprovalRequiredData` | 工具调用需要用户审批 |
| `tool.approval_resolved` | `ToolApprovalResolvedData` | 用户批准或拒绝工具调用 |
| `tool.call_completed` | `ToolCallCompletedData` | 工具执行成功 |
| `tool.call_failed` | `ToolCallFailedData` | 工具执行失败 |
| `context.compacted` | `ContextCompactedData` | 上下文摘要已生成并持久化 |

`run.status_changed` 记录 `from_status`、`to_status` 和可选原因；`state_revision` 位于事件信封，表示该状态变更事务提交后的 RunState revision。`run.input_required` 和 `tool.approval_required` 分别携带输入请求 ID、审批 ID，使客户端可以关联后续用户操作；`tool.approval_resolved` 记录审批结论、审批人和创建请求时的策略快照。

工具完成事件只引用已经持久化的结果消息 ID，不复制原始工具输出。工具失败和运行失败事件只能包含经过脱敏、长度受限的错误代码与描述，不得携带异常对象、堆栈、密钥、环境变量或未经筛选的命令输出。模型文本片段单条限制为 16 KiB；更大的内容必须拆分成多个有序事件。

### 8.2 事件信封

```json
{
  "schema_version": 1,
  "event_id": "5ec0a13d-1f7d-4b5c-8d18-ef5e0a8a7b1a",
  "run_id": "7d2e2f80-4b42-4a42-9d20-b2c7d5a9e2d1",
  "session_id": "a8fda8b6-5c73-47ac-8bb5-2e4c5b4e7a10",
  "sequence": 42,
  "type": "tool.call_started",
  "created_at": "2026-12-12T08:00:00Z",
  "state_revision": null,
  "data": {
    "tool_call_id": "8a8a7c0d-8e14-4c39-bca5-7d2a3a2e1d10",
    "name": "filesystem.read_file"
  }
}
```

字段规则：

| 字段 | 规则 |
|---|---|
| `schema_version` | 当前为 1；结构变更必须显式升级版本 |
| `event_id` | Forge 生成的全局唯一 UUID；重试写入时沿用原 ID |
| `run_id` / `session_id` | 事件所属运行和会话 |
| `sequence` | 单个 run 内从 1 开始严格递增的正整数 |
| `type` | `RuntimeEventType` 中定义的事件名称 |
| `created_at` | 必须带时区，模型统一转换为 UTC |
| `state_revision` | 对应状态更新时必填，记录提交后的 RunState revision；非状态事件可为空 |
| `data` | 与 `type` 严格匹配的不可变类型化数据 |

事件序号是 **run-scoped**，数据库唯一约束为 `(run_id, sequence)`；不承诺不同 run 之间的全局顺序。第一版 SSE 端点按单个 run 订阅，因此 `Last-Event-ID` 使用该 run 的整数 sequence。未来如需会话级聚合事件流，应另行定义 session-scoped 序号，不得把多个 run 的 sequence 混用。

### 8.3 持久化、发布与重放语义

1. `RuntimeEvent` 负责验证信封、事件类型、类型化数据和时间戳；它不自行分配 sequence。sequence 必须由 EventStore 在数据库事务内分配。
2. 当事件对应 RunState 或消息变更时，状态、消息、事件记录和 Outbox 记录必须在同一个数据库事务中提交。事件发布失败不能回滚已经提交的任务状态，也不能丢失待发布事件。
3. Outbox Publisher 读取待发布记录，发布成功后再标记为已发送。若发布成功但标记前进程崩溃，允许重复投递；系统提供 **at-least-once**，不宣称跨数据库和消息传输层的 exactly-once。
4. 下游消费者以 `event_id` 去重；事件记录不可原地修改，修正信息必须追加新事件。
5. EventStore 是事件重放的权威来源。内存 EventBus 只能作为唤醒订阅者的通知机制，不能作为唯一事件存储。

### 8.4 SQLite EventStore 与 Outbox

第一版使用 Python 标准库 `sqlite3`，不引入 ORM 或消息代理依赖。schema migration 版本从 1 开始，核心表如下：

| 表 | 作用 | 关键约束 |
|---|---|---|
| `runtime_events` | 不可变事件日志 | `event_id` 主键、`(run_id, sequence)` 唯一、sequence 大于 0 |
| `outbox` | 待发布事件队列 | `event_id` 主键并外键关联事件；记录可用时间、尝试次数、租约和发布时间 |
| `schema_migrations` | 数据库迁移版本 | version 主键 |

`RuntimeEventDraft` 不包含 sequence。EventStore 在 `BEGIN IMMEDIATE` 写事务中读取该 run 的最大 sequence 并加一，再插入事件和 Outbox 记录；SQLite 写锁将并发写事务串行化，`UNIQUE(run_id, sequence)` 是最终完整性约束。不同 run 的序号彼此独立。相同 `event_id` 和相同内容的重试返回已存事件，不重复插入 Outbox；相同 ID 对应不同内容时返回冲突。

`append_many` 在一个事务中追加整批事件。持久化状态仓储可使用 EventStore 提供的共享事务上下文，并通过 `append_many_in_transaction` 将状态、消息、事件和 Outbox 写入同一个 SQLite 事务；调用方负责提交或回滚。不得先提交状态、再单独追加事件。

Outbox Publisher 的工作流程：

1. 使用 `BEGIN IMMEDIATE` 领取一批到期记录，并为每条记录生成唯一 lease token。
2. 将 `locked_by`、`lease_token`、`locked_until` 和递增后的 `attempts` 原子写入。
3. 在事务外调用发布回调，避免网络或用户代码占用 SQLite 写锁。
4. 成功后使用 lease token 确认发布；失败则释放租约并设置下一次 `available_at`。
5. 过期租约可被其他 worker 接管；旧 worker 的 token 随即失效，不能确认新 worker 的投递结果。

失败重试采用有上限的指数退避。数据库只保存稳定的错误代码，不保存异常文本、堆栈或可能含密钥的传输错误。Publisher 的投递回调应以 `event_id` 作为消费者幂等键。

数据库使用 WAL 和 FULL synchronous。文件数据库每次操作使用独立连接；`:memory:` 仅用于单进程测试。事件表不提供原地更新接口。事件保留与清理策略暂不实现。

### 8.4.1 SQLiteRuntimeStore

`SQLiteRuntimeStore` 复用 `SQLiteEventStore` 的数据库连接和写事务，管理 `runtime_runs`、`session_messages`、`tool_invocations` 与 `tool_approvals`：

- `runtime_runs` 以 `run_id` 为主键保存 RunState JSON、revision、session_id 和状态索引字段。
- `session_messages` 使用 `(session_id, sequence)` 作为会话内主键，并对全局 `message_id` 建唯一约束；每条消息同时记录所属 run_id。
- `tool_invocations` 以 `(run_id, tool_call_id)` 为主键，并以 assistant 消息序号和 `call_index` 保留原始调用顺序；外键关联 assistant 请求消息和最终 tool 结果消息，保存参数摘要、重放策略、阶段时间及结构化 ToolResult。
- `tool_approvals` 以 `approval_id` 为主键，并对 `(run_id, tool_call_id)` 建唯一约束；保存不可变 PermissionRequestBinding、pending/approved/rejected 状态、决策时间、已认证审批人标识和 `consumed_at`；外键要求审批必须引用已持久化的 prepared 调用。
- `runtime_workers` 以 `worker_id` 为主键保存 Worker fencing token、注册时间、最近心跳和租约过期时间。
- `runtime_run_leases` 以 `run_id` 为主键保存当前 Worker、Worker token、Run token、generation、认领时间、心跳时间和租约过期时间。
- `save_run` 使用 `WHERE run_id = ? AND revision = ?` 执行 compare-and-swap；新快照 revision 必须恰好递增 1。
- `append_messages` 在 `BEGIN IMMEDIATE` 事务中分配连续会话序号；可传入 `expected_session_sequence` 拒绝过期写入。相同 message_id 和相同内容的重试返回原记录，不重复插入；内容或归属不同则冲突。
- `commit_run_update` 在同一个 SQLite 写事务中提交 RunState、消息、工具调用、审批请求/决策、RuntimeEvent 和 Outbox，并将本次运行最后一条消息的 session sequence 写入 message_cursor。审批事件与审批记录必须一一对应；任何一步失败都会整体回滚。
- 最终回答专用路径在一次 `commit_run_update` 中提交 assistant 消息、`completed` RunState、`RUN_COMPLETED` 事件和 Outbox；最终文本为空时，则原子提交 assistant 消息、`failed` 状态与 `RUN_FAILED` 事件。提交前任何一步失败都会整体回滚；事务提交后即使进程在收到返回值前崩溃，重启后仍能直接读取一致的终态和最终消息，不会重新请求模型。
- `RuntimeStore` 使用独立的 schema migration 表，避免与 EventStore 的迁移版本耦合。RuntimeStore 不拥有 EventStore；应用关闭时由最外层统一关闭数据库仓储。

单独调用 `append_message` 不会自动推进 RunState.message_cursor。需要保证状态、消息、工具调用记录、事件和 Outbox 一致时，应使用 `commit_run_update`。工具调用的 `prepared` 记录与 assistant 消息一起创建；`executing` 标记与开始事件一起提交；若调用存在审批记录，则必须提供完全匹配的批准绑定，并在同一事务中将 `consumed_at` 写入；最终结果记录与 tool 消息及完成 / 失败事件一起提交。持久化模式逐个调度调用，并在启动下一项前保存上一项结果；`mark_tool_invocation_started` 负责处理函数启动前的执行边界。

#### Worker 租约、心跳与 fencing

RuntimeStore schema version 3 增加 Worker 与运行租约表；schema version 4 重建工具调用表的状态约束，新增人工确认无副作用后的 `not_executed` 状态；schema version 5 新增工具审批账本；schema version 6 新增不可变工作区审查/验证账本；schema version 7 新增按 owner_id 隔离的工作区登记表，支持重启恢复和一次性软注销。工作区名称与根路径的唯一约束按 owner_id 生效，登记身份字段不可更新，历史记录不可删除。审批决策只能从 pending 转换一次为 approved 或 rejected；approved 凭据只能在工具执行开始边界消费一次。租约时间统一使用 UTC；调用方可注入时钟以进行确定性测试。

- `register_worker` 创建 Worker 租约。相同 worker_id 在租约有效时不能被第二个进程注册；过期后重新注册会轮换 Worker token。
- `claim_run` 只允许有效 Worker 认领 queued 任务，并为每次认领生成独立 Run token 和递增 generation。已有有效租约时拒绝第二个 Worker。
- `heartbeat_worker` 只有在当前 Worker token 匹配且租约尚未过期时才续租，并同步续租该 Worker 当前所有 running 任务。过期租约不能通过迟到心跳复活。
- AgentRuntime 在每个持久化运行期间启动心跳协程。心跳丢失时取消当前执行；所有状态提交和工具执行开始标记都会在 SQLite 写事务内验证 Worker token、Run token 与租约有效期，形成 fencing 边界。
- `release_run_lease` 只允许非 running 状态释放租约，并保留 generation 历史；下一次认领会递增 generation。终态和 interrupted 状态不会被心跳重新续租。
- `reap_expired_runs` 在一个事务中扫描租约过期、Worker token 已轮换或缺少租约的 running 任务，将其迁移为 interrupted，并追加 RUN_INTERRUPTED 事件和 Outbox。扫描不会修改 queued、waiting_for_approval 或 waiting_for_input 任务。
- `WorkerLeaseReaper.run(stop_event)` 提供周期扫描后台循环；FastAPI lifespan 创建该 Task，并在应用关闭时设置 stop_event、等待 Task 退出后关闭数据库。

租约提供的是数据库写入 fencing 和失联检测，不代表外部工具副作用 exactly-once。若旧 Worker 已经向外部系统发送请求，租约过期无法撤销该请求；未知结果仍按既有 replay_safe / manual_review 规则处理。

### 8.5 SSE 断线续传

- 每个运行任务提供独立事件流；服务端按 `sequence` 升序发送持久化事件，并将 sequence 写入 SSE 的 `id` 字段。
- 客户端重连时发送 `Last-Event-ID`；服务端只重放该 run 中 `sequence > cursor` 的事件，不能只订阅新事件而遗漏断线期间已经持久化的事件。
- EventStore 的 `list_events(run_id, after_sequence, limit)` 提供按序游标读取能力，供后续 SSE API 使用。
- 初次连接没有 cursor 时，从约定的起始位置读取；客户端需要完整时间线时从最早保留事件开始。
- 如果 cursor 早于事件保留范围，服务端必须明确要求客户端重新获取 RunState 快照和可用事件范围，不能静默跳过缺失事件。
- 事件持久化与 SSE 推送解耦；客户端断线不影响运行任务，重连也不触发工具重放。

SSE endpoint、事件保留周期、会话级聚合流和压缩后的快照格式留待后续阶段实现。

## 9. 停止条件与预算

每次运行都必须强制执行可配置限制：

- 最大模型轮数。
- 最大运行时长。
- 最大工具调用次数。
- 最大并发工具数。
- 最大工具输出字节数或 Token 数。
- 在模型供应商提供用量信息时，限制最大输入和输出 Token。
- 配置了价格信息时，限制预估费用。

预算耗尽时，应发布明确说明触发了哪项限制的事件。运行时必须停止，不能静默继续或不断重试。

#### 9.1 StopController 第一阶段实现边界

StopController 在模型请求和工具调度的边界执行同步预检，不负责持久化状态或发布事件；检查失败时抛出带有结构化停止原因、预算名称、上限和观测值的 StopRequested。AgentRuntime 在持久化模式下负责将对应状态迁移和生命周期事件通过 RuntimeStore 原子提交。

- 模型请求前检查取消请求、运行时长、已消耗模型轮数，以及已配置的输入和输出 Token 上限。
- 工具调度前检查取消请求、运行时长，并将本批 requested_count 与已消耗工具次数合并预检；整批超限时全部拒绝，不部分放行。
- 运行时长从 RunState.started_at 计算。达到 max_runtime_seconds 时不再启动新操作；尚未启动的 queued 任务不累计运行时间。
- Token 用量为 None 时代表未知，不代表零。第一次模型请求前尚无历史用量，允许发出首个请求；至少完成一轮后，如果配置了对应 Token 上限但供应商没有提供该计数，则停止后续模型请求。
- Token 用量达到已配置上限时，不再发起可能继续增加用量的新模型请求。若当前用量低于上限，单次在途请求仍可能使实际用量越过上限；适配器需要在请求后回报用量，运行时在下一次请求前执行检查。
- max_concurrent_tools 和 max_tool_output_bytes 由后续 ToolDispatcher 在并发调度和结果收集时强制执行；预估费用上限也需要计价数据后才能可靠执行。
- StopController 的检查发生在执行边界，不能中断已发出的模型请求或正在运行的工具。对在途操作的取消和超时，必须由模型适配器及工具执行后端提供协作支持。

控制器使用可注入时钟计算运行时长，便于测试；生产默认使用 UTC 系统时间。

## 10. 错误处理

应对错误进行分类，不能把所有失败都视为可重试：

- `validation_error`：工具名称或参数无效；向模型返回有长度限制的错误信息。
- `permission_denied`：不执行操作，并返回权限决策结果。
- `approval_pending`：暂停运行，等待用户审批。
- `tool_timeout`：终止执行进程或容器，并返回超时信息。
- `tool_execution_error`：返回有限长度的诊断信息；只有工具声明幂等时才允许重试。
- `provider_error`：仅对临时性错误进行有限次数的退避重试。
- `budget_exceeded`：停止运行。
- `state_conflict`：拒绝冲突操作或将其串行化。
- `internal_error`：安全失败，并保留用于关联诊断的请求标识。

不得盲目重试提交代码或产生外部副作用等非幂等操作。

## 11. 取消与恢复（RecoveryPlanner 与 RecoveryCoordinator 已实现第一阶段）

- 用户取消必须成为持久化的状态变化。运行中的任务先进入 `cancelling`，再终止子进程或容器，最后进入 `cancelled`；取消后不得调度新工具。
- 排队中、等待审批或等待用户输入的任务可以直接进入 `cancelled`；终态不可逆。
- 在重要状态变化和工具执行结果产生后写入检查点，只有检查点内容持久化成功后才递增 `checkpoint_seq`。
- WorkerLeaseReaper 根据 Worker 心跳、Run 租约过期或 fencing token 失效，将失联的 `running` 标记为 `interrupted`；FastAPI lifespan 负责启动和停止回收后台循环。`queued` 保持排队，`waiting_for_approval` 和 `waiting_for_input` 保持等待状态。
- 如果进程在 `cancelling` 阶段退出，保留该状态；恢复 worker 只继续终止和清理流程，完成后转为 `cancelled`，绝不能重新调度任务。
- `RecoveryPlanner` 已提供纯恢复决策：校验消息与工具记录关联、参数摘要、结果消息、运行计数和可验证预算，并区分 `execute`、`replay`、`reuse_result` 与 `manual_review`；Planner 不执行任何副作用。
- RecoveryCoordinator 已读取完整快照、调用 Planner，并仅在 ResumeValidation 全部通过后调用 RunState.resume()，再以 revision CAS 将任务和 RUN_STATUS_CHANGED 事件原子提交。它只负责安全重新入队；AgentRuntime.resume() 负责接管任务并消费恢复动作。
- 如果某个修改类工具的执行结果未知，不得自动重放该操作；无法安全消除不确定性时，保持中断并要求人工处理，或记录明确的恢复失败。
- 审批决定必须绑定到具体工具调用及参数哈希；参数发生变化后，之前的审批立即失效。
- 对状态和进度的并发写入必须使用 revision compare-and-swap；冲突时重新加载状态，不得最后写入者覆盖。

## 12. 测试策略

当前自动化测试主要位于 `tests/unit/`，覆盖模型校验、状态迁移、停止控制、工具注册与调度、AgentRuntime 闭环、RecoveryPlanner、RecoveryCoordinator、EventStore、RuntimeStore 和 Worker 租约。`tests/integration/` 已增加 SQLite 重启恢复及 Worker 失联后恢复用例；`tests/e2e/` 仍只有目录占位文件。

当前单元测试覆盖消息与模型响应校验、状态迁移、预算控制、工具注册与调度、AgentRuntime 闭环、RecoveryPlanner 的快照校验与恢复决策、EventStore / RuntimeStore 事务、Worker 租约 fencing，以及独立 PermissionEngine 的默认拒绝、三种决策和审批请求绑定。集成测试覆盖 prepared 首次执行、replay_safe 重放、已提交结果复用、人工核对阻断、重新入队后的幂等接管，以及 Worker 心跳续租和失联任务回收。PermissionEngine 已接入 ToolDispatcher 和 AgentRuntime 审批暂停/恢复；审批持久化与一次性消费已实现。宿主身份认证、审批 UI、上下文选择、真实执行后端和端到端代码修改流程仍未实现；审批 HTTP API 已提供宿主注入点。后续集成测试应使用确定性的模拟模型和受控执行后端；端到端测试应在隔离沙箱中运行临时 Git 仓库，并验证实际代码差异和测试结果。
