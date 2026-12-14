# 开发路线图

- 文档状态：**持续维护的实现进度**
- 最后更新：2026-12-15
- 进度口径：只有代码已落地并有自动化测试覆盖的能力才标记为完成；只有设计文档或空目录不算实现。

## 阶段 0：仓库与设计基线

- [x] 使用 `uv init` 初始化 Python 项目。
- [x] 建立 `docs/` 目录和首批架构设计文档。
- [x] 建立核心 Python 包目录骨架。
- [x] 创建 GitHub 远程仓库并提交初始内容。
- [ ] 评审并确认架构与安全设计。

## 阶段 1：最小可用智能体运行时

- [x] 定义带类型约束的消息、工具调用、工具结果、模型响应和运行状态模型。
- [x] 定义带类型约束的运行事件及事件载荷模型。
- [x] 定义与模型供应商无关的 ModelAdapter 异步接口，提供 OpenAI 兼容适配器和可选在线测试。
- [x] 实现单次 AgentRuntime 模型—工具执行循环（CLI 使用 SQLite 会话历史）。
- [x] 实现 StopController：模型轮数、运行时长、Token 预算和取消请求检查。
- [x] 实现 ToolRegistry 和 ToolDispatcher：参数 Schema 校验、授权回调、执行超时、输出大小限制及只读工具受限并发。
- [x] 实现确定性的 ScriptedModelAdapter，用于测试。
- [x] 为模型请求 → 工具执行 → 工具结果 → 最终回答的完整闭环增加单元测试。
- [x] 为完整运行流程增加独立集成测试。

**阶段验收标准：** 不启动 Web API，也能通过确定性测试证明模型请求调用工具、工具执行、工具结果返回模型并生成最终回复。CLI 集成测试使用模拟 HTTP 验证该闭环，在线测试需要显式启用。

## 阶段 2：编程工具与权限策略

- [x] 实现 WorkspaceRegistry：支持进程内登记及按可信 owner_id 持久化登记，用户显式授权已存在目录，保存规范化根路径并拒绝重复根目录/名称。
- [x] 实现 WorkspacePathResolver：拒绝 POSIX/Windows 绝对路径、路径遍历、Windows ADS 冒号和符号链接越界。
- [x] 实现 WorkspaceFileReader：通过目录文件描述符逐级打开路径，使用 O_NOFOLLOW、lstat/fstat 身份核对，拒绝符号链接和特殊文件，并限制读取字节数；不支持安全打开的平台直接拒绝。
- [x] 将 WorkspaceFileReader 接入 ToolDispatcher，提供 `workspace.read_file` UTF-8 只读工具；工作区 ID 与相对路径均经 JSON Schema 和读取器双重校验，授权仍由 ToolDispatcher 策略回调决定。
- [x] 增加基于目录文件描述符的只读字面文本搜索工具；限制目录深度、目录项数量、文件数量、单文件/总扫描字节数和结果数，并排除常见凭据与生成目录。
- [ ] 加强并发目录重命名防护（例如 Linux openat2 RESOLVE_BENEATH）；当前可移植 dirfd 方案仍要求工作区目录不被不可信进程并发修改。
- [x] 增加安全原子 `workspace.write_file`：目录文件描述符、no-follow、独占临时文件、fsync 和原子发布；默认禁止覆盖，写入内容有字节上限。
- [x] 实现严格单文件 Unified Diff 补丁应用：要求目标路径、原文件 SHA-256 和逐行上下文完全匹配；拒绝模糊应用、新增/删除/重命名/二进制/模式变更；通过 WorkspaceFileWriter 原子发布，并经 ToolDispatcher 权限策略控制。
- [x] 为 `workspace.read_file` 增加可选元数据输出，提供补丁应用所需的原文件 SHA-256，同时保持默认纯文本返回兼容。
- [ ] 多文件补丁事务。
- [x] 增加 `workspace.review_changes`：生成不可变内存快照，汇总 Git 状态、暂存/未暂存行数、Git blob OID、工作区文件 SHA-256 和确定性风险标记。
- [x] 增加 `workspace.verify_changes`：重新审查并比较快照摘要；敏感文件、冲突、submodule、超大或不可安全读取文件均 fail closed。
- [x] 将变更审查快照写入 SQLiteRuntimeStore schema v6 追加式审计账本，并与 executing 工具调用的 run_id/tool_call_id 关联；验证结果独立追加，更新/删除由 SQLite 触发器拒绝，崩溃重放返回原记录。
- [x] 新增 `WorkspaceToolset`，将工作区读写、搜索、补丁、Git 检查和持久化审查的 9 个工具定义/处理函数装配到同一 ToolDispatcher；提供共享 SQLiteRuntimeStore 的 AgentRuntime 构造入口，未配置权限时默认拒绝。
- [x] 实现独立 PermissionEngine：精确工具规则、默认拒绝、allow/deny/require_approval 决策及参数 SHA-256 审批请求绑定。
- [x] 将 PermissionEngine 接入 ToolDispatcher：allow/deny 决策直接控制执行；require_approval 未提供匹配当前调用和策略版本的绑定时 fail closed。
- [x] 为 SQLiteRuntimeStore 增加 schema version 5 审批账本：审批绑定与原始 prepared 工具调用关联；审批创建/决策与 RunState、RuntimeEvent、Outbox 在同一事务提交；批准凭据在工具执行开始边界原子消费，不能复用。
- [x] 将审批账本接入 AgentRuntime：创建请求、进入 waiting_for_approval、处理批准/拒绝、恢复原工具调用批次，并在执行前重新验证审批绑定与策略快照。
- [x] 提供审批查询与批准/拒绝 API；身份主体由宿主解析器注入 reviewer_id，运行访问由宿主授权器判定，缺少任一依赖时 fail closed。
- [ ] 提供内置本地身份认证、Host/Origin 校验和审批 UI。
- [x] 可选 Docker 隔离后端。CLI 按次审批 pytest 和 Ruff，检查输出可反馈给模型修复并复测。
- [x] 增加固定子命令的只读 Git 检查器：`workspace.git_status`、`workspace.git_diff`、`workspace.git_log`；限制执行时间和输出大小，禁用外部 diff/textconv/fsmonitor/hooks/lazy fetch，并拒绝外置 gitdir、配置 include、对象 alternates 和 Git 元数据符号链接。
- [x] Git diff 和状态输出默认排除凭据路径及常见生成目录；三个工具通过 ToolDispatcher 以只读、replay-safe 能力暴露。
- [ ] Git 提交/推送和隔离工作树。
- [x] ToolDispatcher 单次工具执行超时、输出字节数限制和 asyncio 取消传播。
- [x] StopController 在模型和工具执行边界检查取消请求。
- [ ] 运行中外部取消接口，以及对子进程/容器的协作式终止。

**阶段验收标准：** 智能体能够在受限环境中修改一个已授权的临时代码仓库、运行测试，并生成可审查的代码差异。

## 阶段 3：持久化与 API

- [x] SQLiteEventStore 数据表、独立 schema 迁移和事件顺序持久化。
- [x] SQLiteRuntimeStore 数据表和独立 schema 迁移。
- [x] 将 WorkspaceRegistry 的 owner-scoped 持久化登记接入 RuntimeStore schema v7：重启后恢复当前主体的登记，软注销保留历史，旧 Registry 在 get/access 时重新验证活动状态。
- [x] RunState 持久化及 revision compare-and-swap 并发保护。
- [x] 会话消息顺序分配、游标分页和幂等追加。
- [x] 在同一 SQLite 事务中原子提交 RunState、消息、RuntimeEvent 和 Outbox。
- [x] 将 SQLiteRuntimeStore 接入 AgentRuntime：原子保存本次用户输入、模型响应、工具结果、运行状态和生命周期事件。
- [x] 外部 asyncio 取消时将运行标记为 interrupted 并持久化中断事件。
- [x] 为每次工具调用持久化 prepared / executing / succeeded / failed 执行阶段、原始调用顺序及参数摘要。
- [x] 在处理函数启动前原子提交 executing 标记和 TOOL_CALL_STARTED 事件。
- [x] 将工具结果、tool 消息、RunState 计数、完成事件和 Outbox 原子提交。
- [x] 持久化模式逐个执行并提交工具结果，避免同批后续工具中断时丢失前序已知结果。
- [x] 为工具增加显式 replay_safe 声明，默认禁止结果未知时自动重放。
- [x] 实现纯 RecoveryPlanner：验证消息游标、assistant 工具调用、参数 SHA-256、结果消息、运行计数及可验证预算，并输出 execute / replay / reuse_result / manual_review 决策。
- [x] 实现 RecoveryCoordinator：读取 SQLite 运行快照、验证完整会话历史，并通过 revision CAS 将安全的 interrupted 任务重新入队。
- [x] 将恢复计划接入 AgentRuntime.resume()：重建完整会话历史，执行 prepared 调用、重放当前仍明确标记为 replay_safe 的 executing 调用，并复用已持久化结果。
- [x] 允许恢复后的 queued 任务在运行时接管前再次崩溃后幂等接管，不重复增加 resume_count。
- [x] 增加 SQLite 重启恢复集成测试，覆盖 prepared、replay_safe executing、结果已提交及非安全重放阻断。
- [x] 为 RuntimeStore 增加 Worker/Run 双层租约表（schema version 3）、人工核对状态约束（schema version 4）、审批请求账本（schema version 5）、工作区审查/验证账本（schema version 6）和 owner-scoped 工作区登记（schema version 7）；审批请求/决策与 RunState、RuntimeEvent、Outbox 原子提交，批准凭据在工具执行边界一次性消费。
- [x] 实现 Worker 注册、心跳续租和 queued 运行认领；过期 Worker token 不能通过迟到心跳复活。
- [x] 将 RunLease fencing 接入 AgentRuntime 状态提交和工具执行开始边界，阻止失去租约的旧 Worker 继续写入。
- [x] 实现 WorkerLeaseReaper 后台循环：原子回收心跳过期、Run 租约过期、Worker token 轮换及迁移前无租约的 running 任务。
- [x] 增加 Worker 心跳、租约冲突、fencing、过期回收和 SQLite 重启后完整恢复集成测试。
- [x] 建立 FastAPI 应用工厂与 lifespan，启动时打开 SQLite 仓储并运行 WorkerLeaseReaper，关闭时先停止回收循环再关闭数据库。
- [x] 实现默认拒绝、可注入授权策略的工具结果人工对账服务，支持确认未执行/成功/失败，并原子持久化 ToolResult、tool 消息、RunState、审计事件和 Outbox。
- [x] 将审批账本接入 AgentRuntime，实现自动创建审批请求、暂停运行、用户批准/拒绝及原始调用批次安全恢复；宿主仍需提供审批 API/UI 和身份认证。
- [x] 将最终回答消息、completed 状态、RUN_COMPLETED 事件和 Outbox 原子提交，并增加事务中断回滚、进程提交后崩溃及 SQLite 重启恢复集成测试。
- [x] EventStore 与 Outbox 的事务性写入、租约领取、失败重试和至少一次发布原语。
- [x] RuntimeEvent 按 run sequence 持久化，并支持按游标读取。
- [ ] SSE endpoint、Last-Event-ID 断线续传和客户端重放。
- [x] FastAPI 项目骨架、应用工厂、lifespan 和健康检查。\n- [x] 提供 `GET/POST/DELETE /workspaces`：宿主注入主体解析、owner-scoped 持久化 Registry、目录登记授权和工作区访问授权；路由验证 Registry.owner_id 与应用 RuntimeStore 一致，缺少安全依赖时 fail closed。
- [ ] 会话与运行任务 API 接口。
- [ ] 本地 API 身份认证、Host/Origin 校验和来源限制；当前审批 API 仅提供宿主注入认证/授权接口。

**阶段验收标准：** 用户可以创建、观察、审批和恢复运行任务；即使 API 进程重启，也能从持久化状态中安全恢复。当前 AgentRuntime 已能持久化执行、维护 Worker 心跳、使用 fencing token 保护状态写入，并通过 WorkerLeaseReaper 将失联任务标记为 interrupted，再由 resume() 安全恢复。已覆盖心跳续租、租约失效回收、SQLite 重启恢复、旧 Worker 写入阻断，以及最终回答事务提交前回滚和提交后进程崩溃恢复。最终 assistant 消息、completed 状态、RUN_COMPLETED 事件和 Outbox 原子提交。FastAPI lifespan 已负责启动和关闭 WorkerLeaseReaper；审批流程已接入 AgentRuntime，审批查询与决策 API 已提供宿主认证/授权注入点；宿主仍需接入真实身份认证、Host/Origin 防护和审批 UI。人工对账服务也仍需接入宿主身份认证、UI/API，会话/运行任务 API 和 SSE 尚未实现。

## 阶段 4：Web 应用

- [ ] React + TypeScript 应用框架。
- [ ] 项目与会话导航。
- [ ] 对话界面和实时事件时间线。
- [ ] 操作审批界面。
- [ ] 终端输出面板。
- [ ] 代码差异查看器与修改文件列表。
- [ ] 运行任务取消和恢复控制。

**阶段验收标准：** 用户无需额外使用命令行，就能完整完成当前支持的编程智能体工作流。

## 阶段 5：上下文管理与效果评测

- [x] 项目指令与仓库结构索引。
- [x] 基于 Token 预算的上下文构建。
- [x] 上下文压缩及恢复测试。
- [x] 编程任务基准测试集。
- [x] 任务成功率、测试通过率、工具成功率、延迟和 Token 成本指标。
- [x] 不同运行时版本之间的回归评测。

详见[四项文件编辑评测与终端回放](benchmarks/README.md)。当前采用保守字节估算与抽取式摘要。离线回放用于流程回归，真实模型表现需单独运行在线评测。

## 阶段 6：进阶能力

- [ ] Git 工作树隔离。
- [ ] 基于 Tree-sitter 的代码导航。
- [ ] 更完整的只读工具并发与资源调度策略。
- [ ] MCP 集成。
- [ ] 子智能体实验。
- [ ] 可选的浏览器和文档工具。

这些进阶能力不是首个可用版本的前置条件。

## 最近一次验证

- 对应 PR：#46（提供 owner-scoped 工作区列表、登记和注销 API）
- 相关前置合并：PR #22–#45（Worker 租约与恢复、工作区安全文件工具、只读 Git 检查、权限策略、审批账本、AgentRuntime 审批闭环、审批 API、持久化工作区审查账本、WorkspaceToolset 和 SQLite 持久化工作区登记）
- GitHub Actions：PR #46 Push #938
- pytest：`619 passed`
- Ruff：通过
- Python compileall：通过
- 本次新增覆盖：工作区 API 缺少宿主依赖时 fail closed、Registry owner/store 绑定校验、目录 allowlist 拒绝、主体可见性过滤、软注销、授权与登记之间目录被替换时回滚、相对路径拒绝及 FastAPI 路由挂载。

每次合并代码后，应根据最新 main 的实现和 CI 结果更新本路线图；不得仅因为 PR 合并就将尚未接通的端到端能力标记为完成。
