# Forge

**Forge** 是一个本地优先的通用智能体工作平台，第一阶段专注于软件工程任务。产品采用 React + TypeScript Web 前端，并由 Python 智能体运行时提供核心能力。

> **项目状态：** 当前处于架构设计与项目初始化阶段。智能体运行时、API、Web 界面和沙箱尚未实现。[`docs/`](docs/) 中的内容是目标设计方案，不代表已有功能。

## 项目方向

- **通用底座，先做编程：** 底层构建通用智能体框架，首个应用场景是代码开发。
- **Web 产品：** 前端采用 React + TypeScript。
- **自研运行时：** 自主实现智能体循环、工具协议、上下文引擎、权限控制、会话管理和任务执行生命周期；不把现成编程智能体产品或 SDK 作为核心运行时。
- **本地优先：** 第一版 API 和智能体服务运行在开发者自己的设备上，只能访问用户明确授权的工作区。

## 计划采用的技术栈

| 领域 | 技术选型 |
|---|---|
| 后端与运行时 | Python 3.12+、asyncio、FastAPI |
| 前端 | React、TypeScript、Vite |
| 接口流式传输 | 第一阶段采用 Server-Sent Events（SSE） |
| 数据校验 | Pydantic |
| 数据持久化 | 初期使用 SQLite，未来可扩展到 PostgreSQL |
| 代码搜索 | 初期使用 ripgrep，后续可加入 Tree-sitter |
| 执行隔离 | Docker 沙箱，默认采用严格限制 |
| 版本管理 | Git 命令行工具与隔离工作树 |
| Python 工具链 | uv、pytest、Ruff |

## 仓库结构

```text
forge/
├── apps/
│   ├── api/                 # FastAPI 服务
│   └── web/                 # React + TypeScript 前端
├── docs/                    # 架构设计与技术方案
├── src/forge/               # 可复用的智能体运行时与核心模块
│   ├── runtime/             # 智能体运行循环
│   ├── models/              # 模型适配层
│   ├── tools/               # 工具定义、注册与调度
│   ├── context/             # 上下文构建与压缩
│   ├── security/            # 权限策略与安全控制
│   ├── sessions/            # 会话、运行记录与检查点
│   ├── workspaces/          # 工作区管理
│   ├── execution/           # 沙箱与命令执行
│   ├── persistence/         # 数据持久化
│   └── events/              # 运行事件
├── tests/                   # 自动化测试
├── evals/                   # 智能体效果评测
└── docker/                  # 容器与沙箱配置
```

## 开始开发

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync --dev
uv run pytest
uv run ruff check .
```

以上命令用于安装开发依赖并运行当前测试和代码检查。应用入口将在后续开发阶段逐步添加。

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
