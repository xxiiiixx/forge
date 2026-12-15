# 智能体运行时

本文说明运行时行为。字段、枚举和校验以 [models](../src/forge/models) 与 [events](../src/forge/events) 中的不可变模型为准。宿主接入见[架构](ARCHITECTURE.md)，数据与执行限制见[安全边界](SECURITY_DESIGN.md)。

## 运行与会话

一个 session_id 下可以有多个 run_id。消息按会话分配 sequence，事件按运行分配 sequence，两者的游标不可混用。RunState.revision 用于并发写入校验，message_cursor 指向已纳入当前状态的消息位置。

[AgentRuntime.run](../src/forge/runtime/agent_runtime.py) 接受 RunState 和消息序列。持久化新任务从 queued、revision=0、message_cursor=0 开始，最后一条输入必须是 user。宿主负责提供已有历史，只有本轮新输入会再次写入。无持久化仓储时也可从 running 开始，但不能配置需要审批的策略。

| 状态 | 含义与下一步 |
| --- | --- |
| queued | 新任务或已通过专用恢复流程的任务，认领后进入 running |
| running | 请求模型、执行工具或等待下一个运行边界 |
| waiting_for_approval | 当前批次存在未决审批，全部处理后才能恢复 |
| waiting_for_input | 协议支持补充输入，CLI 没有独立的补充输入恢复流程 |
| cancelling | 已请求取消，待执行路径结束 |
| interrupted | Worker 失联或执行被中断，需要检查历史、策略和预算 |
| completed、failed、cancelled | 终态不可重新执行。CLI 对 completed 会话的续聊会创建新运行 |

状态迁移通过 [RunState](../src/forge/models/run_state.py) 的方法生成新快照。恢复、审批和补充输入必须走各自校验逻辑，不能直接跳转状态。

## 模型循环

1. StopController 在模型请求前检查取消、时间、轮数和已配置的 Token 上限。
2. 异步 ModelAdapter.generate 接收消息和工具定义，返回包含 assistant 消息的 ModelResponse。当前 [OpenAIAdapter](../src/forge/runtime/openai_adapter.py) 使用完整的 Chat Completions 响应，不提供流式输出。
3. 工具请求必须带有调用列表。每个 ToolCall 使用内部 UUID，供应商 ID 保存在 source_id。一个调用批次内 ID 不得重复。模型请求失败也计入轮数，适配器异常原文不写入运行失败信息。
4. 先预检整批工具预算，记录响应与已准备的调用，再评估审批。结果通过 tool_call_id 和工具名关联。工具错误可反馈模型，调度异常或结果错配会使运行失败。
5. 正常结束要求非空回答。输出截断、内容过滤或未知结束原因走失败路径。已返回的模型用量即使在时间耗尽时也要先记录。

CLI 默认每次运行最多 20 轮、600 秒、50 次工具调用，单工具输出最多 65,536 字节，并发上限为 1。停止检查发生在执行边界，不保证立刻中止进行中的网络请求。配置累计 Token 上限后，首轮之后缺失的用量不能当作零。在线计费估算与执行预算各自独立。

## 请求上下文

[build_request](../src/forge/context/budget.py) 按紧凑 JSON 的 UTF-8 字节数加消息开销估算输入，模型名和工具定义也占预算。该估算无法代替特定供应商的分词与计费。

- 保留系统消息、最近的用户输入和最新调用批次。校验调用与结果一一对应，孤立结果或缺失关联会使请求失败。
- 超长工具结果按预算共享剩余空间，优先容纳较短结果，截断时保留头尾并标记。必要指令、问题或调用参数仍超限时，适配器不会发出请求。
- 可选项目资料在空间足够时加入。较早消息从近到远成组选择。被省略的内容可提取最近六条非工具消息中的文本片段或工具名，每条最多 120 个字符。没有额外的摘要模型请求。
- 压缩只影响本次请求。SQLite 保留原消息，调大预算或恢复会话可重新获取完整历史。CLI 显示压缩统计，不代表已经发布 context.compacted 事件。

[项目检索](../src/forge/context/project.py) 默认关闭。开启后按请求临时扫描最多 4096 个目录项，最大深度 12 层。用户问题前 2048 个字符中的英文标识符用于排序路径和匹配源码。最多列出 24 条路径，从前 64 个候选文件中选取至多 8 条命中行。根目录 AGENTS.md 最多取 1200 个字符。单文件读取上限 64 KiB。该功能没有向量索引，也不改变权限策略。

## 调度与审批

ToolRegistry 负责注册和导出参数 Schema。ToolDispatcher 校验调用批次、工具名称、参数和权限，执行前同步通知宿主。内存模式仅在整个批次均为可处理的只读调用时允许受限并发，结果顺序保持不变。持久化模式逐个调用，完成一项就提交一项。

PermissionEngine 依据精确工具名及策略快照给出 allow、deny 或 require_approval。额外 authorizer 只能收紧已配置的策略。WorkspaceToolset 只装配工具，不自动授予权限。CLI 对文件读取、搜索、Git 和审查工具提供显式放行，其余默认要求审批。

需要审批的调用先校验参数 Schema。缺少必填参数时，运行时按原调用顺序返回工具错误，不生成审批单。旧会话中无法预览的请求会被 CLI 拒绝。覆盖写入尚不存在的文件时，预览按空文件生成，仍需批准。

1. 运行时将请求绑定到运行 ID、内部调用 ID、工具名、参数 SHA-256、策略 ID 和版本，并记录相关工作区。审批本身有独立 ID。
2. resolve_tool_approval 校验审批归属、当前策略、调用内容和宿主提供的审核人。相反决定冲突，同一决定的重试不重复消费权限。
3. 一个批次全部决策完成后，按原始顺序继续。拒绝、策略失效或已消费的审批产生工具错误。以前批次的批准不能授权新调用。恢复会话时已移除的工具只能拒绝。关闭 Docker 后，CLI 会拒绝待审批的沙盒请求，其他请求仍单独处理。
4. 真正进入处理函数前，仓储校验租约、消费所需凭据并记录执行开始。工具返回后，结果、tool 消息、事件和计数在同一事务提交。提交失败必须向上报告。

## 持久化与发布

[SQLiteEventStore](../src/forge/persistence/event_store.py) 管理数据库连接、事件和 Outbox。[SQLiteRuntimeStore](../src/forge/persistence/runtime_store.py) 共享事务，管理运行、消息、租约、工具、审批、审查和工作区登记。两套仓储独立维护迁移版本。运行仓储的[迁移序列](../src/forge/persistence/migrations.py)只应追加，遇到高于当前支持范围的版本时拒绝打开。

- 运行更新检查预期 revision、会话归属和消息游标。最终回答、completed、run.completed 和 Outbox 必须原子提交。
- 每个事件有 event_id。按运行通过 list_events 的 after_sequence 进行增量读取，事件记录和待发布记录一同落库。
- OutboxPublisher 认领待发布项，在事务外调用发布函数，再确认或安排重试。发布后确认前的中断可能导致重复投递，消费端应按事件 ID 去重。
- 事件模型包含流式片段、检查点等扩展类型。当前没有 SSE 客户端重连服务，也没有独立检查点仓储。

## 租约及中断恢复

Worker 心跳续租，运行租约令牌在受保护的写入和工具执行边界校验。旧 Worker 失去租约后无法继续提交。API 的 WorkerLeaseReaper 默认每 5 秒扫描一批，最多 100 项。CLI 在查询或运行时执行过期回收。过期的 running 任务转为 interrupted，并产生事件。

恢复由 [RecoveryPlanner](../src/forge/runtime/recovery_planner.py) 分析，由 [RecoveryCoordinator](../src/forge/runtime/recovery_coordinator.py) 校验并重新排队。AgentRuntime.resume 在执行前重新读取状态，检查版本、游标、当前工具策略和预算。已批准的待恢复批次与中断恢复分别处理。

| 计划动作 | 条件和处理 |
| --- | --- |
| execute | prepared 或已核实 not_executed，可首次执行 |
| reuse_result | 已有成功或失败结果，关联正确后沿用持久化消息 |
| replay | 已越过开始边界，持久化记录和当前工具均允许安全重放，还需通过权限检查 |
| manual_review | 结果未知且不能安全重放，暂停并核对外部证据 |

核对入口 reconcile_tool_call 默认拒绝。授权人员需提交身份、证据摘要及确认结论。确认成功或失败时应附对应结果，确认未执行才可重新安排首次执行。当前 CLI 没有通用人工核对命令。

历史不完整、非零且无法核验的检查点、费用上限无法验证、预算耗尽或调用关联不一致时，都可能阻止恢复。数据库事务无法撤销已经发生的外部文件操作。
