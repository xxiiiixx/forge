# 系统总体架构

- 文档状态：**架构基线（目标架构与当前实现边界）**
- 最后更新：2026-12-15
- 适用范围：本地优先的首个版本，首先支持编程智能体场景

## 1. 产品定义

Forge 是一个由自研通用智能体底座驱动的 Web 工作平台。第一阶段面向软件工程任务，同时预留扩展能力，未来可以支持文档处理、数据分析、浏览器自动化及其他工具场景，而不需要重写运行时。

Forge 不以 Claude Code、Codex CLI 或其他完整编程智能体作为底层执行引擎。可以通过适配层接入模型供应商和底层开发库，但智能体循环、工具生命周期、上下文策略、权限检查、会话模型和任务执行语义都由 Forge 自己掌控。

## 2. 项目目标

1. 在用户明确授权的本地代码仓库中执行多步骤编程任务。
2. 能够读取和搜索代码、生成并应用补丁、运行命令和测试，并报告经过验证的结果。
3. 向 Web 前端实时推送结构化执行事件。
4. 在执行受策略保护的操作前暂停任务并请求用户审批。
5. 持久化会话和检查点，使中断的任务能够安全恢复。
6. 保证运行时可以脱离 FastAPI 和 React 独立复用。
7. 通过稳定的工具接口扩展新的工具领域，避免将具体业务逻辑写入运行时。

## 3. 第一版暂不包含的内容

- 通用办公自动化（Word、Excel、PowerPoint）。
- 浏览器自动化和远程桌面控制。
- 多租户托管服务及组织计费。
- 不受限制的自主 Shell 执行或网络访问。
- 第三方插件市场。
- 将多智能体协作作为完成基础编程任务的前置条件。
- 基础模型训练或微调。

## 4. 系统总体结构

```mermaid
flowchart TB
    Browser[React + TypeScript 前端]
    API[FastAPI 接口层 / SSE]
    Runtime[Forge 智能体运行时]
    Model[模型供应商适配器]
    Context[上下文引擎]
    Tools[工具注册表与调度器]
    Policy[权限控制引擎]
    Sessions[会话与检查点存储]
    Workspace[工作区管理器]
    Sandbox[执行沙箱]
    Git[Git / 工作树]
    FS[已授权的工作区文件]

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

以上图示描述的是目标模块边界，不代表每一层都已实现。目前已经落地的是核心数据模型、事件协议、AgentRuntime 模型—工具执行循环、工具注册与调度、PermissionEngine 与 ToolDispatcher 集成、SQLite EventStore / RuntimeStore 及审批持久化原语、RecoveryPlanner / RecoveryCoordinator、Worker 租约与心跳，以及 FastAPI 应用入口。AgentRuntime.resume() 已能从 interrupted 或恢复后 queued 状态重建会话历史并消费恢复动作；WorkerLeaseReaper 会将失联 Worker 持有的 running 任务原子标记为 interrupted，并由 FastAPI lifespan 负责启动和停止。RecoveryCoordinator 还提供默认拒绝、可注入授权策略的工具结果人工对账服务。WorkspaceRegistry 已实现进程内目录登记与路径边界解析，并可通过 RuntimeStore schema v7 按可信 owner_id 持久化和恢复登记；WorkspaceFileReader 已使用 dirfd/O_NOFOLLOW 提供有字节数限制的只读普通文件访问；`workspace.read_file` 已接入 ToolDispatcher。受限只读代码搜索已通过 `workspace.search` 接入；`WorkspaceFileWriter` 已通过 dirfd/no-follow 和原子发布实现 `workspace.write_file`；`WorkspacePatchApplier` 已提供要求原文件 SHA-256 与精确 hunk 上下文的单文件 `workspace.apply_patch`。`WorkspaceGitInspector` 现提供固定子命令、执行超时和输出上限保护的 `workspace.git_status`、`workspace.git_diff` 与 `workspace.git_log`；拒绝外置 gitdir、配置 include、对象 alternates 和 Git 元数据符号链接，并从 diff 中排除凭据和生成目录。`WorkspaceChangeReviewer` 通过 `workspace.review_changes` / `workspace.verify_changes` 生成不可变审查快照，汇总 Git 状态、HEAD/index blob OID、工作区文件 SHA-256、暂存/未暂存行数和确定性风险标记；敏感文件只输出路径元数据，冲突、敏感文件、无法读取的大文件和 Git submodule 会阻止快照验证。SQLiteRuntimeStore schema v6 已提供审查/验证追加式账本及不可变触发器；`create_workspace_review_ledger_handlers` 通过 ToolDispatcher 注入的可信运行/调用身份绑定记录，并支持崩溃后幂等重放。新增 `WorkspaceToolset` 已将全部工作区工具定义、普通/上下文处理函数和审查账本统一装配到同一 `ToolDispatcher`，并提供 `create_agent_runtime` 确保共享 `SQLiteRuntimeStore`；工具集默认拒绝未授权调用。宿主仍需从可信身份解析器取得 owner_id，创建主体隔离的持久化 `WorkspaceRegistry`，并通过 `AgentRuntimeProvider` 构造运行时；新增 `GET/POST/DELETE /workspaces` 管理路由，要求宿主注入主体解析器、owner-scoped 持久化 Registry、目录登记授权器和工作区访问授权器；路由会校验 Registry.owner_id 与应用 RuntimeStore 实例一致，缺少安全依赖时 fail closed。默认 API 不创建跨用户共享的全局目录表，也不提供内置身份认证。写入和补丁工具仍须获得明确权限；Git 提交/推送、隔离工作树和多文件补丁事务尚未实现。会话/运行任务 API、SSE、人工对账 UI、内置宿主身份认证、Host/Origin 防护、审批 UI、真实模型供应商、上下文引擎、执行沙箱和 Web 前端尚未实现。审批查询/决策 API 已实现，但必须由宿主注入身份解析、运行访问授权和 AgentRuntime 提供器。具体进度以 [开发路线图](ROADMAP.md) 为准。

## 5. 分层架构

### 5.1 表现层

React + TypeScript 负责项目导航、会话管理、任务状态、实时事件、审批交互、终端输出和代码差异审查。前端不得直接执行任意本地命令，也不得直接访问任意本地文件。

### 5.2 接口层

FastAPI 已提供健康检查、宿主注入认证/授权的审批接口，以及 owner-scoped 工作区列表、登记和注销接口；后续再增加会话、运行任务和事件流。接口层负责请求校验、调用宿主认证/授权策略、生命周期协调和数据序列化。接口层不应包含智能体推理逻辑或具体工具的业务实现。

### 5.3 智能体运行时层

Python 核心模块负责：

- 智能体循环和停止条件。
- 模型适配器协议。
- 消息协议与工具调用协议。
- 工具注册和调度。
- 上下文构建与压缩。
- 权限决策和审批生命周期。
- 会话状态、检查点、取消与恢复。
- 结构化事件发布。

运行时应当可以在不启动 FastAPI 的情况下直接进行单元测试。

### 5.4 工具与执行层

工具是具体能力的适配器，例如文件系统、代码搜索、Shell、Git 和测试工具。调度器负责校验参数、检查策略、选择正确的执行环境、限制输出、记录结果并发布生命周期事件。工具本身不负责做权限决策。

### 5.5 基础设施层

第一版基础设施运行在本地，包括 SQLite 持久化、经过明确授权的工作区目录、Git 工作树以及基于 Docker 的命令执行。沙箱必须是独立的安全边界，而不能只是对普通子进程的简单封装。

## 6. 核心模块职责

| 模块 | 当前实现与目标职责 | 当前未覆盖的边界 |
|---|---|---|
| AgentRuntime | 已实现模型请求、工具调用、工具结果和最终回答的执行循环；持久化运行自动认领任务、续租 Worker，并在状态与工具执行边界执行 fencing；已接入审批暂停、批准/拒绝及原始工具调用批次恢复 | SSE 发布和宿主审批身份认证/API/UI 尚未实现 |
| RecoveryCoordinator | 安全恢复校验与原子重新入队；提供默认拒绝、可注入授权策略的工具结果人工对账 | 人工对账 UI/API 和宿主身份认证尚未实现 |
| WorkspaceRegistry / WorkspaceFileReader / WorkspaceCodeSearcher / WorkspaceFileWriter / WorkspacePatchApplier / WorkspaceGitInspector / WorkspaceChangeReviewer | 支持进程内登记或 RuntimeStore schema v7 按 owner_id 持久化恢复；安全文件操作、只读 Git 状态/差异/日志及不可变变更审查均提供工具处理函数；schema v6 审查账本已由 WorkspaceToolset 装配 | `WorkspaceToolset` 已统一装配 9 个工具及持久化审查账本；owner_id 必须来自可信主体；工作区 API 已提供宿主注入的目录登记与访问授权，工具权限策略仍由宿主负责；尚无多文件补丁事务、Git 提交/推送和隔离工作树；并发目录重命名仍需更强防护 |
| FastAPI 应用入口 | `src/forge/api/app.py`：应用工厂、健康检查、审批查询/决策及工作区列表/登记/注销路由，并在 lifespan 中管理 SQLite 仓储和 WorkerLeaseReaper | 尚无会话/运行任务 API、SSE、内置身份认证和 Host/Origin 防护；审批与工作区 API 依赖宿主注入认证/授权 |
| WorkerLeaseReaper | `src/forge/runtime/worker.py`：周期检测租约过期并原子回收 running 任务 | 由 FastAPI lifespan 启动与停止；只回收 running 任务 |
| ModelAdapter | 已定义供应商无关的异步协议 | 尚无真实供应商适配器，也没有流式生成实现 |
| ToolRegistry | 已实现工具元数据注册、查询和 Schema 导出 | 不保存可执行函数，也不决定权限 |
| ToolDispatcher | 已实现参数 Schema 校验、PermissionEngine allow/deny/require_approval 决策、审批绑定校验、超时、输出限制和执行开始钩子；已由 `WorkspaceToolset` 装配工作区读写、搜索、补丁、Git 检查和持久化审查工具 | 尚无 Shell 工具或隔离执行后端 |
| ContextEngine | 目标职责是选择上下文、控制 Token 预算和压缩历史 | 尚未实现，当前仅有预留包目录 |
| PermissionEngine / ToolDispatcher | 已实现第一版集成：精确工具规则、默认拒绝及 allow/deny/require_approval 决策；审批绑定由 Dispatcher 严格校验，AgentRuntime 负责持久化审批、暂停和恢复 | 审批人身份认证与 UI/API 由宿主层实现 |
| SessionManager | 目标职责是协调会话、运行记录、消息和检查点 | 尚未实现；SQLiteRuntimeStore 已提供运行、消息、工具调用、审批及工作区审查账本的底层存储原语 |
| WorkspaceManager | 目标职责是登记工作区并校验路径边界 | 尚未实现 |
| ExecutionBackend | 目标职责是在隔离环境中执行受限命令 | 尚未实现 |
| EventBus | 已实现 RuntimeEvent 协议、SQLite EventStore 和事务性 Outbox / Publisher 原语 | 尚无统一事件总线或 SSE 推送集成 |

## 7. 任务主要生命周期

```mermaid
stateDiagram-v2
    [*] --> queued: 进入队列
    queued --> running: 开始执行
    queued --> cancelled: 开始前取消

    running --> waiting_for_approval: 等待审批
    waiting_for_approval --> queued: 全部审批已处理，等待 Worker 重新认领
    waiting_for_approval --> cancelled: 用户取消

    running --> waiting_for_input: 等待用户补充信息
    waiting_for_input --> running: 补充消息已持久化
    waiting_for_input --> cancelled: 用户取消

    running --> cancelling: 请求取消
    cancelling --> cancelled: 子进程与容器已终止
    running --> completed: 执行完成
    running --> failed: 执行失败
    running --> interrupted: 进程异常中断

    interrupted --> queued: 恢复校验通过
    interrupted --> failed: 无法安全恢复
    interrupted --> cancelled: 用户取消

    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

`waiting_for_approval` 中的拒绝决定只拒绝对应工具调用，不自动取消整个运行；所有待审批调用处理完毕后，运行时将拒绝结果作为工具结果反馈给模型，再恢复执行。运行中的取消采用 `running → cancelling → cancelled`，确保有机会终止子进程或容器。

`interrupted` 不是失败或取消。只有恢复协调器验证检查点、未完成工具调用和剩余预算后，才允许将它重新放入 `queued`；正常调度器随后再将它转为 `running`。失败任务重试时创建新的运行记录，并通过 `retry_of_run_id` 关联原任务，不复用终态记录。

运行任务（Run）与会话（Session）是两个不同概念。会话用于组织对话和工作历史；一次运行代表一个具体执行过程，拥有独立的状态、预算、事件和检查点序列。

## 8. 本地优先部署方式

第一版采用浏览器界面连接本地 Forge API 服务：

```text
浏览器（本地 Web 界面）
       │ HTTP / SSE
       ▼
本地 FastAPI + 智能体运行时
       ├── SQLite 状态数据库
       ├── 已授权的项目目录
       └── 受限执行沙箱
```

本地 API 默认只能绑定回环地址，并且必须使用每次安装生成的本地访问令牌，同时校验请求来源。不能把 CORS 当作身份认证。不得向局域网暴露未经认证的服务接口。

这种架构可以避免将整个代码仓库上传到托管服务。但发送给模型供应商的请求仍可能包含选中的代码和上下文；界面与文档必须明确说明这类数据流向。

## 9. 数据与事件流

1. 用户在某个项目会话中创建运行任务。
2. API 验证项目已经登记，并且当前操作具有授权。
3. 运行时加载会话或检查点，并构建有大小限制的上下文。
4. 模型返回面向用户的文本，或结构化工具调用请求。
5. 每个工具调用都必须经过参数校验和权限引擎。
6. 如果需要审批，任务暂停并发布审批事件。
7. 用户批准后，工具通过选定的执行后端运行。
8. EventStore 将 RuntimeEvent 与 Outbox 记录在同一数据库事务中持久化，再由 Outbox Publisher 向界面事件流发布；发布采用至少一次语义，客户端按 event_id 去重。RunState 和 MessageStore 落地后，相关状态、消息、事件与 Outbox 必须复用同一事务。
9. 运行时持续执行，直到完成、失败、取消或进入等待状态。
10. 任务是否完成应依据可观察的检查结果（例如测试结果和代码差异），不能只依据模型的自我判断。

## 10. 第一阶段技术选型

| 领域 | 初始选择 | 选择原因 |
|---|---|---|
| 后端语言 | Python 3.12+ | 生态成熟，适合异步任务与 AI 应用 |
| Python 环境管理 | uv | 便于依赖管理和环境复现 |
| API 框架 | FastAPI | 支持异步接口和类型化请求 |
| 前端 | React + TypeScript | 适合构建交互丰富的工作台 |
| 流式传输 | 优先采用 SSE | 服务端向浏览器推送事件足够简单 |
| 数据校验 | Pydantic | 明确描述协议和配置结构 |
| 持久化 | SQLite | 适合本地优先部署 |
| 代码搜索 | 优先采用 ripgrep | 搜索速度快且结果可预测 |
| 语法索引 | 后续引入 Tree-sitter | 支持结构化代码导航 |
| 执行隔离 | Docker 沙箱 | 提供隔离与资源限制 |
| 版本管理 | Git 命令行工具与工作树 | 贴近原生代码仓库工作流 |

## 11. 架构约束

- 尽可能保证 `src/forge` 不依赖 FastAPI。
- 将模型输出视为不可信输入。
- 工具协议必须有版本，并且每次调用都要进行参数校验。
- 运行任务必须支持取消，并且强制执行时长、步骤数、输出量和 Token 预算。
- 对可能重试的 API 操作使用幂等键。
- 发布表示持久化进度的事件前，必须先保存状态变化。
- 不得将 API 密钥或供应商凭据存入项目记录、会话记录或 Git 仓库。
- 未来增加远程执行时，应使用显式的执行后端，而不是悄悄改变本地执行语义。

## 12. 待定设计事项

以下事项将在相关开发阶段再作决定：

- 模型流式输出的具体抽象，以及供应商故障切换策略。
- 检查点载荷的序列化格式、兼容性与保留策略。
- 初期 API 与运行时是在同一进程运行，还是拆分为独立工作进程。
- Docker 不可用时的处理方式，以及不同操作系统的兼容策略。
- Git 工作树是自动创建，还是仅在用户要求隔离时创建。
- 事件保留周期与日志脱敏策略。
