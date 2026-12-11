# 智能体运行时设计

- 文档状态：**初稿 / 协议设计提案**
- 最后更新：2026-12-11
- 适用范围：单智能体运行循环、工具执行、事件流、暂停与恢复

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
| `step_count` / `tool_call_count` | 已消耗的模型轮数和工具调用次数 |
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
| `waiting_for_approval` | `running`、`cancelled` | 所有待审批调用都已处理后恢复；用户取消则取消运行 |
| `waiting_for_input` | `running`、`cancelled` | 用户补充消息已持久化后恢复；用户取消则取消运行 |
| `cancelling` | `cancelled` | 停止新调度并完成正在运行的子进程或容器终止 |
| `interrupted` | `queued`、`failed`、`cancelled` | 仅通过恢复校验重新入队；无法安全恢复时失败或由用户取消 |
| `completed`、`failed`、`cancelled` | 无 | 终态，不允许原地重新启动 |

状态模型提供专用操作，避免绕过等待与恢复语义：

- `resolve_approval(tool_call_id)` 逐个移除已处理的审批；只有最后一个审批处理完毕后才回到 `running`。用户拒绝某个工具调用时，应将拒绝记录为该调用的权限结果，再让运行时继续，而不是自动取消整个任务。
- `provide_input(message_sequence)` 只在用户补充消息已经写入 MessageStore 后调用，并在同一数据库事务中推进 `message_cursor` 和恢复 `running`。
- 正在执行的任务收到取消请求后先进入 `cancelling`，不再调度新工具；子进程或容器终止后再进入 `cancelled`。排队或等待中的任务可以直接取消。
- `completed`、`failed`、`cancelled` 是终态。重试失败任务时创建新的 `run_id`，并通过 `retry_of_run_id` 关联原运行，不复用已终结的状态记录。

#### 3.1.3 中断恢复

`interrupted` 表示执行进程意外消失，不代表任务失败。恢复协调器必须在重新入队前完成三项检查，并通过 `ResumeValidation` 明确报告结果：

1. **检查点有效：** 验证最近检查点的结构版本、完整性和引用的数据；如果尚未创建检查点，必须验证可从初始持久化输入安全重建。
2. **工具调用已对账：** 对每个未完成调用确认它尚未开始、已经完成且结果已持久化，或具备可靠幂等键可安全重试。结果未知的非幂等修改操作不得自动重放。
3. **预算仍有效：** 重新计算已消耗步骤、Token、工具调用及运行时长，确认剩余预算足够继续执行。

三项检查全部通过后，`resume()` 才能将任务转为 `queued`，由正常调度器重新启动；任一检查失败时保持中断状态，或由恢复协调器记录失败原因后转为 `failed`。恢复过程不直接将状态改成 `running`。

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

整个 `usage` 对象可以为空，单个计数也可以为空。已提供的计数必须是非负整数。总 Token 数由两个计数相加得到，不重复存储。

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

## 4. 智能体执行循环

以下为概念算法，并非可直接用于生产环境的完整实现：

```python
async def run(run_id):
    state = await sessions.load_run(run_id)
    await stop_controller.check(state)

    while state.status == "running":
        context = await context_engine.build(state)
        response = await model.generate(context.messages, tools=registry.schemas())
        await sessions.append_assistant_response(state, response)
        await events.publish(response_events(response))

        if response.finish_reason == "tool_calls":
            outcomes = await dispatcher.dispatch_many(
                response.message.tool_calls,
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

实际实现还必须处理取消、模型供应商错误、格式异常的响应、预算耗尽、审批暂停、执行超时和进程中断。

## 5. 工具调度生命周期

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

## 7. 上下文引擎接口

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

事件必须有明确类型、顺序，并关联 `run_id`、`session_id` 和单调递增的序号。初期事件类型如下：

| 事件 | 用途 |
|---|---|
| `run.started` | 运行任务开始 |
| `run.status_changed` | 持久化的状态发生变化 |
| `assistant.delta` | 模型文本流式片段 |
| `tool.call_started` | 工具开始执行 |
| `tool.approval_required` | 工具调用需要用户审批 |
| `tool.call_completed` | 工具执行成功 |
| `tool.call_failed` | 工具执行失败 |
| `context.compacted` | 上下文摘要或检查点已更新 |
| `run.checkpointed` | 已创建持久化检查点 |
| `run.completed` | 运行任务完成 |
| `run.failed` | 运行任务失败 |
| `run.cancelled` | 运行任务已取消 |

事件信封示例：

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

第一版采用 SSE 作为传输方式。客户端应携带最后接收的事件序号重新连接。持久化状态才是权威数据源，不能用内存事件队列替代任务状态存储。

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

## 11. 取消与恢复

- 用户取消必须成为持久化的状态变化。运行中的任务先进入 `cancelling`，再终止子进程或容器，最后进入 `cancelled`；取消后不得调度新工具。
- 排队中、等待审批或等待用户输入的任务可以直接进入 `cancelled`；终态不可逆。
- 在重要状态变化和工具执行结果产生后写入检查点，只有检查点内容持久化成功后才递增 `checkpoint_seq`。
- 进程异常退出且持久化状态为 `running` 时，将任务标记为 `interrupted`；不要把它误记为 `failed`。`queued` 保持排队，`waiting_for_approval` 和 `waiting_for_input` 保持等待状态。
- 如果进程在 `cancelling` 阶段退出，保留该状态；恢复 worker 只继续终止和清理流程，完成后转为 `cancelled`，绝不能重新调度任务。
- 恢复协调器必须验证检查点、对账所有未完成工具调用，并重新检查剩余预算；全部通过后将任务重新放入 `queued`，由正常调度器执行。
- 如果某个修改类工具的执行结果未知，不得自动重放该操作；无法安全消除不确定性时，保持中断并要求人工处理，或记录明确的恢复失败。
- 审批决定必须绑定到具体工具调用及参数哈希；参数发生变化后，之前的审批立即失效。
- 对状态和进度的并发写入必须使用 revision compare-and-swap；冲突时重新加载状态，不得最后写入者覆盖。

## 12. 测试策略

单元测试覆盖消息规范化、状态迁移、预算控制、上下文选择、权限决策和事件顺序。集成测试使用确定性的模拟模型和模拟执行后端。端到端测试在沙箱中运行一个临时 Git 仓库，并验证实际结果（代码差异和测试结果），而不是相信模型自称完成。
