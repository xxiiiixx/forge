# Forge

**Forge 是一个本地优先的通用智能体工作平台，第一阶段专注于软件工程任务。** 项目采用 Python 构建可独立运行的智能体核心；当前已提供最小 FastAPI 应用入口，后续逐步扩展本地 API 和 Web 工作台。

> **当前状态（2026-12-15）：** 项目已完成核心数据协议、最小 Agent 执行循环、工具注册与调度，以及 SQLite 事件和运行状态仓储。AgentRuntime 已可选接入 SQLiteRuntimeStore，原子保存用户输入、模型响应、工具调用执行日志、工具结果、运行状态和生命周期事件。
> RecoveryPlanner、RecoveryCoordinator 与 AgentRuntime.resume() 已完成安全恢复执行闭环。Worker 租约与心跳也已接入：AgentRuntime 认领任务后持续续租，所有运行状态和工具执行边界都验证 fencing token；WorkerLeaseReaper 会原子回收心跳过期或租约失效的 running 任务，并生成 interrupted 事件。最终回答消息、completed 状态、RUN_COMPLETED 事件及 Outbox 也在同一 SQLite 事务中提交，避免进程崩溃后留下不一致的半完成记录。
> 当前已提供 FastAPI 应用工厂、`/health` 健康检查、审批查询/决策 API，以及 `GET/POST/DELETE /workspaces` 工作区管理 API。审批 API 要求宿主注入身份解析、运行访问授权和 AgentRuntime 提供器；工作区 API 要求宿主注入主体绑定的持久化 Registry、目录登记授权和工作区访问授权，缺少依赖时默认拒绝。应用 lifespan 会启动/停止 WorkerLeaseReaper。工作区登记默认可使用进程内模式，也可通过 SQLiteRuntimeStore schema v7 按可信 owner_id 持久化；重启后只恢复当前主体登记，注销保留历史记录并立即阻断旧 Registry 的访问。owner_id 必须来自宿主身份解析器。工作区还提供跨平台路径边界解析和安全文件工具：`workspace.read_file`、`workspace.search`、`workspace.write_file`、`workspace.apply_patch` 已接入 ToolDispatcher；写入和补丁工具必须获得明确权限。补丁应用要求原文件 SHA-256 和逐行上下文完全匹配，并通过原子写入器发布。`WorkspaceGitInspector` 现提供只读的 `workspace.git_status`、`workspace.git_diff` 和 `workspace.git_log`，固定 Git 子命令、限制执行时间与输出，并拒绝外置 gitdir、配置 include、对象 alternates 和 Git 元数据符号链接。`WorkspaceChangeReviewer` 现提供 `workspace.review_changes` 和 `workspace.verify_changes`：生成不可变审查快照，汇总暂存/未暂存状态、Git blob object ID、当前普通文件 SHA-256、增删行数和确定性风险标记；敏感文件只记录元数据，不读取内容。`create_workspace_review_ledger_handlers` 可将快照和验证结果写入 SQLite schema v6 审计账本，使用调度器注入的 run/tool-call 身份绑定原始调用；同一调用在崩溃恢复时返回原始记录，数据库触发器禁止更新/删除历史证据。审查工具因写入账本而标记为非只读，但具备幂等 replay-safe 语义。新增 `WorkspaceToolset` 将全部 9 个工作区工具定义、普通处理函数和审查账本上下文处理函数组合到同一 `ToolDispatcher`，并提供 `create_agent_runtime` 确保运行时与审查账本共享 `SQLiteRuntimeStore`；未配置权限时默认拒绝。宿主仍需从认证主体创建 `WorkspaceRegistry(runtime_store=..., owner_id=...)`，并在 `AgentRuntimeProvider` 中构造对应工具集；工作区 API 会验证 Registry 的 owner_id 和 RuntimeStore 与当前请求一致，不会暴露进程级全局目录表。Git 提交/推送、隔离工作树、多文件补丁事务、Shell 等能力尚未实现。会话和运行任务 API、内置身份认证与 Host/Origin 防护、审批 UI、人工对账 UI、真实模型供应商、执行沙箱及 Web 前端仍未实现。

## 项目方向

- **通用底座，先做编程：** 底层构建通用智能体框架，首个应用场景是代码开发。
- **自研运行时：** 自主实现智能体循环、工具协议、上下文引擎、权限控制、会话管理和任务执行生命周期；不把现成编程智能体产品或 SDK 作为核心运行时。
- **本地优先：** 目标是让 API 和智能体服务运行在开发者自己的设备上，只访问用户明确授权的工作区。

## 当前实现状态

| 模块 | 已实现内容 | 当前边界 |
|---|---|---|
| 核心模型 | 不可变消息、工具调用/结果、模型响应、Token 用量、运行状态与预算模型 | 仅定义协议和状态迁移，不代表完整产品流程已接通 |
| 运行事件 | 带类型约束的 RuntimeEvent 与事件载荷 | 尚无 SSE endpoint 或实时事件总线 |
| 模型适配 | 与供应商无关的异步 ModelAdapter 协议 | 提供 OpenAI 兼容 Chat Completions 适配器，暂不支持流式输出 |
| AgentRuntime | 模型响应、工具调用、工具结果和最终回答组成的执行闭环；持久化模式自动认领任务、维持 Worker 心跳，并在每次状态/工具提交时验证运行租约；已支持审批暂停、批准/拒绝及原始调用批次恢复 | 宿主身份认证与审批 UI 尚未实现；审批 API 已提供宿主注入点 |
| RecoveryPlanner | 校验消息游标、完整会话历史、工具调用关联、参数摘要、执行结果和剩余预算；生成 execute / replay / reuse_result / manual_review 动作 | 纯逻辑组件，不访问数据库、不修改状态、不执行工具 |
| RecoveryCoordinator | 读取 SQLite 快照、运行恢复校验并原子重新入队；提供默认拒绝、注入授权策略的人工工具结果核对，支持确认未执行/成功/失败 | 不执行工具；尚无人工对账 UI/API 和宿主身份认证 |
| WorkspaceRegistry / WorkspaceFileReader / WorkspaceCodeSearcher / WorkspaceFileWriter / WorkspacePatchApplier / WorkspaceGitInspector / WorkspaceChangeReviewer | 支持进程内登记或 SQLite schema v7 按 owner_id 持久化；安全文件操作、只读 Git 状态/差异/日志和不可变变更审查已提供 ToolDispatcher 处理函数 | `WorkspaceToolset` 已组合 9 个工具及审查账本，并可创建共享仓储的 `AgentRuntime`；`GET/POST/DELETE /workspaces` 已接入宿主注入的主体、Registry 和授权策略；宿主仍须从可信认证主体创建 owner-scoped Registry 并注入工具权限；尚无多文件补丁事务、Git 提交/推送和隔离工作树；拒绝符号链接与外置 Git 元数据 |
| FastAPI 应用入口 | `src/forge/api/app.py`：提供应用工厂、健康检查、审批查询/决策和工作区列表/登记/注销接口，并在 lifespan 中管理 SQLite 仓储与 WorkerLeaseReaper | 尚无会话/运行任务 API、内置身份认证、Host/Origin 防护或 SSE endpoint；审批与工作区路由依赖宿主注入认证/授权回调 |
| WorkerLeaseReaper | 周期检测 Worker/运行租约失效，原子将失联 running 任务标记为 interrupted 并写入事件 | 由 FastAPI lifespan 启动和停止；只回收 running，不处理审批/输入等待任务 |
| StopController | 模型轮数、运行时长、Token 预算及取消请求的执行边界检查 | 不能单独中断已经发出的模型请求或正在执行的工具 |
| ToolRegistry / ToolDispatcher | 工具定义注册、JSON Schema 参数校验、PermissionEngine 授权、审批绑定校验、超时和输出限制；只读并发与 replay_safe 重放策略分别声明 | 已通过 `WorkspaceToolset` 装配工作区读写、搜索、补丁、Git 检查及持久化审查工具；未配置权限时默认拒绝，写入和补丁仍需显式授权/审批；尚无 Shell 工具 |
| SQLiteEventStore | RuntimeEvent 顺序持久化、游标读取、事务性 Outbox 和重试发布器 | 尚未接入 SSE 推送 |
| SQLiteRuntimeStore | RunState revision compare-and-swap、会话消息、工具调用日志、审批请求和一次性决策；schema v6 增加不可变工作区审查/验证账本，schema v7 增加 owner-scoped 工作区登记；支持状态、消息、事件、审批与 Outbox 的事务提交，以及 Worker/Run 双层租约和 fencing | 检查点仓储尚未实现 |

以上状态以 `src/forge/` 中的实现和自动化测试为准；设计文档中的目标能力不等于已经交付的功能。

## 终端快速开始

使用 Python 3.12+ 和 uv。在 Forge 仓库执行 `uv tool install .`，再进入允许模型读取的项目目录。开发时也可以在仓库根目录使用 `uv sync --dev` 和 `uv run forge --help`。

```bash
# Bash。也可复用已配置的 OPENAI_API_KEY
export FORGE_MODEL="gpt-4o-mini"
read -rs -p "API key: " FORGE_API_KEY
export FORGE_API_KEY
forge init
forge run "读取 README.md，概括项目用途"
forge chat
forge sessions
forge resume <session-id>
```

- 使用支持工具调用的 Chat Completions 模型。默认地址为 `https://api.openai.com/v1`。可用 `FORGE_BASE_URL` 指定可信 HTTPS 服务或本机 HTTP 服务，路径应包含供应商所需的版本前缀。配置自定义地址时请同时设置专用密钥。客户端不使用环境代理。
- `FORGE_TIMEOUT` 默认 60 秒，按 HTTP 操作计时。`FORGE_RETRIES` 默认 2，允许 0–5，适用于网络错误、超时、408、429 及部分 5xx。重试可能产生额外费用。每轮显示供应商返回的输入和输出 Token 用量。
- 启动任务即授权读取当前目录。工具结果、对话和相关代码会发送给模型服务。仅在可信项目中运行。写文件和单文件补丁需要终端确认，默认拒绝，管道模式拒绝写入。默认关闭 Docker 检查，不提供任意 Shell 命令。
- 输入 `/exit` 退出。用 `forge resume` 继续已完成的对话或处理待审批任务。异常退出后等待租约到期，再由运行时判断能否安全恢复。失败或取消的任务请新建会话。每个目录同一时间只运行一个 CLI。
- 会话和工具日志以明文 SQLite 文件保存在工作区外的 `~/.forge`，可通过 `FORGE_HOME` 修改。请保护该目录。恢复时会重新发送历史，切换模型服务前请确认数据授权。

运行 `uv run pytest tests/integration/test_cli.py` 验证模拟 HTTP 与真实本地文件、审批、会话恢复流程。配置模型密钥后可运行 `FORGE_LIVE_TEST=1 uv run pytest tests/integration/test_cli.py -k live`，会向模型发送临时测试目录中的样例数据并产生 API 费用。

## 可选 Docker 检查

在 Linux 主机上使用本机 Docker Engine（`/var/run/docker.sock`）。在 Forge 源码根目录构建受信任镜像。构建需要联网，执行检查时不联网。更新 Forge 后请重新安装 CLI。

```bash
docker build -t forge-sandbox:py312 - < sandbox/Dockerfile
uv tool install --force .
export FORGE_SANDBOX=docker
# 进入待检查的 Python 项目后
forge run "用 pytest 复现失败，读取相关源码，提出最小补丁，获批后复测并报告结果"
```

- 默认关闭。启用后模型可以请求 `workspace.run_check`，仅接受 `pytest` 和 `ruff`。每次执行和修改都单独审批。模型收到退出码、检查状态和标准输出、错误输出（各最多保留前 4096 字节）。检查失败后，模型可在单次运行预算内提出修复并复测。拒绝、超时或缺少镜像时不会改在宿主执行。
- 每次检查重新复制当前工作区中的 .py、.pyi、pyproject.toml、pytest.ini、ruff.toml、setup.cfg、tox.ini。排除隐藏路径、常见依赖和构建目录、符号链接及多硬链接文件。最多 2048 个文件、总计 16 MiB、单文件 1 MiB。不要在执行时并发修改工作区。只有 Python 3.12、pytest、Ruff 和其依赖，缺少额外依赖或数据文件的项目可能无法运行。
- 容器非 root，文件系统只读，工作区副本放在 128 MiB 临时内存盘。限制 1 CPU、512 MiB、64 个进程及 20 秒执行时间。退出自动删除容器，超时或取消时额外请求强制删除。容器内修改不写回。宿主补丁仍经过原有工具审批。
- 只用于可信的本地项目。pytest 会执行项目代码，日志可能包含敏感信息，并会发送给配置的模型。Docker 与宿主共享内核，不提供多租户安全保证。取消请用 Ctrl+C。宿主崩溃或 Docker 服务故障时可能需要检查残留容器。
- `FORGE_DOCKER_TEST=1 uv run pytest tests/integration/test_docker_sandbox.py` 会重新构建上述镜像并测试隔离、超时和修复流程。GitHub Actions 自动启用，模型响应由测试提供。

## 上下文与评测

`uv run forge benchmark` 默认在临时目录离线回放四个编辑任务，无需密钥。可选 `--docker` 运行 pytest 验收，`--live` 调用真实模型并产生费用。参见[终端演示、基线数据和版本对比](docs/benchmarks/README.md)。

- `FORGE_CONTEXT_TOKENS` 默认 65536，控制单次模型请求的估算输入预算。按紧凑 JSON 的 UTF-8 字节数与每条消息额外开销保守估算，包含系统消息和工具定义。该近似值会高估很多英文请求，不能替代供应商分词器。请为输出预留空间。
- 优先保留系统指令、当前用户问题和最近工具批次。超长工具结果保留头尾，旧工具调用与结果成组移除，空间允许时附带最近被移除的请求、回答摘录和工具名。必要内容仍超限时请求在本地失败。SQLite 保留完整历史，恢复时重新计算预算。
- `FORGE_PROJECT_CONTEXT=1` 允许额外读取项目并向模型发送根目录 AGENTS.md 摘录、相对文件路径和关键词命中行。默认关闭。只在可信目录开启，代码和文件名可能包含敏感信息。按请求构建临时索引，最多扫描 4096 项，优先考虑匹配标识符的路径，检查前 64 个候选文件，发送至多 24 条路径和 8 条代码命中。跳过隐藏路径、常见依赖目录和链接。项目资料仅作参考，无法改变工具授权。

## 尚未实现的主要能力

- 流式生成。
- 多文件补丁事务；Git 提交/推送和隔离工作树。工作区登记与基础管理 API 已支持按可信 owner_id 持久化和授权。单文件严格 Unified Diff、只读 Git 状态/差异/日志及不可变变更审查均已提供工具处理函数；WorkspaceToolset 已提供完整装配，但宿主仍需按主体隔离登记表并注入权限策略。
- 宿主 API 身份认证、Host/Origin 校验、审批 UI 和 reviewer_id 的可信身份注入；审批 API 路由已实现，AgentRuntime 已负责审批请求创建、持久化决策、暂停和恢复。
- 人工对账 UI/API、宿主身份认证和完整审批工作流；底层人工工具结果核对服务已经实现。
- 自定义依赖环境与多语言执行后端。
- SSE 事件流、断线续传、本地 API 身份认证与会话/运行任务 API。
- React + TypeScript Web 应用。
- 精确的供应商分词计数、语义检索和大规模真实仓库评测。

## 技术选型

| 领域 | 技术选型 |
|---|---|
| 后端与运行时 | Python 3.12+、asyncio |
| Python 环境管理 | uv |
| 数据校验 | Pydantic |
| JSON Schema 校验 | jsonschema |
| 数据持久化 | SQLite |
| 测试与静态检查 | pytest、pytest-asyncio、Ruff |
| API | FastAPI（已实现应用工厂、lifespan、`/health`、宿主注入认证/授权的审批 API 和工作区管理 API；会话与运行任务 API、内置认证和 SSE 尚未实现） |
| 未来前端 | React、TypeScript、Vite（尚未实现） |
| 执行隔离 | 可选 Docker 沙箱（pytest、Ruff） |

## 仓库结构

```text
forge/
├── docs/                    # 架构、运行时、安全设计与开发路线图
├── src/forge/
│   ├── models/              # 消息、运行状态、工具调用与结果模型
│   ├── events/              # 运行事件协议
│   ├── runtime/             # AgentRuntime、恢复决策器、Worker 租约回收、ModelAdapter 与停止控制器
│   ├── tools/               # 工具定义、注册表与调度器
│   ├── persistence/         # SQLite EventStore、Outbox 与 RuntimeStore
│   ├── context/             # 上下文预算、历史压缩与项目检索
│   ├── execution/           # Docker 执行后端和工作区副本
│   ├── security/             # 工具权限策略与审批绑定
│   ├── sessions/             # 预留包，尚无会话协调器
│   ├── workspaces/           # 工作区登记、路径边界、安全文件读写、搜索、补丁与只读 Git 检查
│   ├── base.py               # 不可变数据模型基类
│   └── validation.py         # 跨模块校验函数
├── tests/
│   ├── unit/                 # 当前自动化测试
│   ├── integration/          # SQLite 重启恢复与 Worker 失联恢复集成测试
│   ├── e2e/                  # 预留目录，尚无端到端测试
│   └── conftest.py           # 确定性测试替身
├── pyproject.toml
└── uv.lock
```

当前仓库尚未包含 `apps/api` 或 `apps/web`；它们属于后续阶段，不应视为已有应用入口。

## 开始开发

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync --dev
uv run pytest
uv run ruff check .
uv run python -m compileall -q src tests
```

Worker 租约与恢复（PR #22–26）、工作区安全边界与文件工具（PR #27–31、#38、#40–#42）、确定性权限策略与审批运行时（PR #33–36）、宿主注入认证/授权的审批 API（PR #39）均已合并到 main。PR #42 的 GitHub Actions 验证 `593 passed`，Ruff 与 Python compileall 均通过。

## 设计文档

- [系统总体架构](docs/ARCHITECTURE.md)
- [智能体运行时设计](docs/RUNTIME_DESIGN.md)
- [安全设计](docs/SECURITY_DESIGN.md)
- [开发路线图](docs/ROADMAP.md)

## 核心原则

1. 智能体运行时独立于 Web 框架和前端界面。
2. 模型只能提出操作建议，实际授权和执行由确定性的策略代码控制。
3. 工具执行必须可观测、有限制、可取消并且可恢复。
4. 工作区访问必须经过明确授权，默认遵循最小权限原则。
5. 只有经过可观察结果验证的任务才算完成，不能仅凭模型自称成功。
6. 文档中的“已实现”必须对应实际代码和自动化测试；设计提案不能标记为已交付。
