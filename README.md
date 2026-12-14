# Forge

**Forge 是一个本地优先的通用智能体工作平台，第一阶段专注于软件工程任务。** 项目采用 Python 构建可独立运行的智能体核心，未来提供本地 API 和 Web 工作台。

> **当前状态（2026-12-14）：** 项目已完成核心数据协议、最小 Agent 执行循环、工具注册与调度，以及 SQLite 事件和运行状态仓储。AgentRuntime 已可选接入 SQLiteRuntimeStore，原子保存用户输入、模型响应、工具调用执行日志、工具结果、运行状态和生命周期事件。
> 工具调用具有 prepared / executing / succeeded / failed 阶段；已新增纯 RecoveryPlanner，验证消息游标、assistant 调用、参数摘要、工具结果、运行计数和剩余预算，并为未知结果生成安全处理建议。
> 当前仍未实现恢复协调器、实际重放入口、人工对账工作流、真实模型供应商、内置编程工具、工作区安全边界、执行沙箱、FastAPI 或 Web 前端。

## 项目方向

- **通用底座，先做编程：** 底层构建通用智能体框架，首个应用场景是代码开发。
- **自研运行时：** 自主实现智能体循环、工具协议、上下文引擎、权限控制、会话管理和任务执行生命周期；不把现成编程智能体产品或 SDK 作为核心运行时。
- **本地优先：** 目标是让 API 和智能体服务运行在开发者自己的设备上，只访问用户明确授权的工作区。

## 当前实现状态

| 模块 | 已实现内容 | 当前边界 |
|---|---|---|
| 核心模型 | 不可变消息、工具调用/结果、模型响应、Token 用量、运行状态与预算模型 | 仅定义协议和状态迁移，不代表完整产品流程已接通 |
| 运行事件 | 带类型约束的 RuntimeEvent 与事件载荷 | 尚无 SSE endpoint 或实时事件总线 |
| 模型适配 | 与供应商无关的异步 ModelAdapter 协议 | 没有真实供应商适配器；测试使用 ScriptedModelAdapter |
| AgentRuntime | 模型响应、工具调用、工具结果和最终回答组成的执行闭环；可选接入 SQLiteRuntimeStore 原子保存输入、消息、工具调用阶段、状态及生命周期事件 | 持久化模式只接受 queued，并逐个执行和提交工具结果；不支持 running 任务恢复，也不重新导入调用方提供的历史上下文 |
| RecoveryPlanner | 对 interrupted 快照进行纯校验和恢复决策；输出首次执行、安全重放、复用结果或人工核对建议 | 不访问数据库、不修改任务状态、不执行工具；尚无 RecoveryCoordinator |
| StopController | 模型轮数、运行时长、Token 预算及取消请求的执行边界检查 | 不能单独中断已经发出的模型请求或正在执行的工具 |
| ToolRegistry / ToolDispatcher | 工具定义注册、JSON Schema 参数校验、授权回调、超时、输出大小限制；只读并发与 replay_safe 重放策略分别声明 | 没有内置文件、搜索、Shell 或 Git 工具；授权回调不包含审批工作流 |
| SQLiteEventStore | RuntimeEvent 顺序持久化、游标读取、事务性 Outbox 和重试发布器 | 尚未接入 SSE 推送 |
| SQLiteRuntimeStore | RunState revision compare-and-swap、会话消息顺序存储、工具调用执行日志，以及状态、消息、事件和 Outbox 的原子提交；已接入 AgentRuntime | 尚无检查点恢复协调器、未完成工具调用对账和进程重启恢复 |

以上状态以 `src/forge/` 中的实现和自动化测试为准；设计文档中的目标能力不等于已经交付的功能。

## 尚未实现的主要能力

- 真实模型供应商适配器和流式生成。
- 只读文件系统、代码搜索、补丁应用及 Git 工具。
- 工作区登记、路径边界检查和完整的 PermissionEngine / 用户审批流程。
- Docker 或其他隔离执行后端。
- RecoveryCoordinator、恢复执行入口，以及对执行结果未知的非 replay_safe 工具进行人工对账。
- SSE 事件流、断线续传和本地 API 身份认证。
- FastAPI 服务、React + TypeScript Web 应用。
- 上下文构建、压缩和效果评测。

## 技术选型

| 领域 | 技术选型 |
|---|---|
| 后端与运行时 | Python 3.12+、asyncio |
| Python 环境管理 | uv |
| 数据校验 | Pydantic |
| JSON Schema 校验 | jsonschema |
| 数据持久化 | SQLite |
| 测试与静态检查 | pytest、pytest-asyncio、Ruff |
| 未来 API | FastAPI（尚未实现） |
| 未来前端 | React、TypeScript、Vite（尚未实现） |
| 未来执行隔离 | Docker 沙箱（尚未实现） |

## 仓库结构

```text
forge/
├── docs/                    # 架构、运行时、安全设计与开发路线图
├── src/forge/
│   ├── models/              # 消息、运行状态、工具调用与结果模型
│   ├── events/              # 运行事件协议
│   ├── runtime/             # AgentRuntime、恢复决策器、ModelAdapter 与停止控制器
│   ├── tools/               # 工具定义、注册表与调度器
│   ├── persistence/         # SQLite EventStore、Outbox 与 RuntimeStore
│   ├── context/             # 预留包，尚无上下文引擎实现
│   ├── execution/           # 预留包，尚无执行后端实现
│   ├── security/             # 预留包，尚无完整安全策略引擎
│   ├── sessions/             # 预留包，尚无会话协调器
│   ├── workspaces/           # 预留包，尚无工作区管理器
│   ├── base.py               # 不可变数据模型基类
│   └── validation.py         # 跨模块校验函数
├── tests/
│   ├── unit/                 # 当前自动化测试
│   ├── integration/          # 预留目录，尚无集成测试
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

RecoveryPlanner 提交 `efcdaa7` 的 GitHub Actions Push #150 已通过：406 项测试通过，Ruff 检查通过，Python compileall 检查通过。后续提交仍以各自对应的 CI 结果为准。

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
