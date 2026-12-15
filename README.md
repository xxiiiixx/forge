# Forge

Forge 是本地运行的 Python 编程智能体。它通过终端接受任务，调用兼容 OpenAI Chat Completions 的模型，读取项目、提出补丁，并在你批准后修改文件或运行 Docker 检查。SQLite 记录对话、运行状态、工具调用和审批决定。

**先选择可信的项目目录。** 模型服务会收到对话及工具返回的内容。直接读文件可以访问工作区内的凭据文件，搜索过滤无法替代密钥隔离。请把密钥移出项目并阅读[安全边界](docs/SECURITY_DESIGN.md)。

## 快速开始

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。文件工具依赖 POSIX 安全打开能力，Docker 检查使用 Linux 本机引擎。在 Forge 仓库根目录安装，或用离线评测先验证运行流程。

```bash
uv sync --dev
uv run forge benchmark
uv tool install .
```

进入待处理的项目目录，在 Bash 中配置支持工具调用的模型。已有 OPENAI_API_KEY 时可跳过读取密钥的两行。

```bash
export FORGE_MODEL="gpt-4o-mini"
read -rs -p "API key: " FORGE_API_KEY
export FORGE_API_KEY
forge init
forge run "读取 README.md，概括项目用途"
forge chat
```

| 命令 | 用途 |
| --- | --- |
| `forge init` | 登记当前目录。首次运行时也会自动登记 |
| `forge run "任务"` | 执行一轮任务，可包含多次工具调用 |
| `forge chat` | 多轮对话，输入 `/exit` 或 `/quit` 退出 |
| `forge sessions` | 列出当前目录的会话 ID 和最近状态 |
| `forge resume SESSION_ID` | 将 SESSION_ID 换成实际 UUID，续聊、处理审批或尝试恢复中断任务 |
| `forge benchmark --help` | 查看离线、在线、Docker 验收与基线对比选项 |

CLI 按目录加锁，同一目录一次只运行一个实例。写文件、应用补丁和启动沙盒都需逐次确认。非交互终端会拒绝这些操作。崩溃后请等运行租约过期再恢复，失败或已取消的任务请新建会话。

## 配置

| 环境变量 | 默认值与限制 |
| --- | --- |
| `FORGE_MODEL` | 必填，填写供应商提供的模型名 |
| `FORGE_API_KEY` | 优先使用，留空时读取 `OPENAI_API_KEY` |
| `FORGE_BASE_URL` | `https://api.openai.com/v1`。自定义地址应含版本前缀，仅支持 HTTPS 或本机 HTTP。客户端忽略环境代理 |
| `FORGE_TIMEOUT` | HTTP 操作超时 60 秒，可设大于 0 且不超过 600 的数 |
| `FORGE_RETRIES` | 默认重试 2 次，允许 0–5。网络异常、超时、408、429 和部分 5xx 可重试，可能产生额外费用 |
| `FORGE_HOME` | 默认 `~/.forge`，必须在工作区外。会话明文保存在本机 |
| `FORGE_CONTEXT_TOKENS` | 估算输入预算 65536，允许 1024–2000000。请为输出留空间 |
| `FORGE_PROJECT_CONTEXT=1` | 开启额外的项目文件名、AGENTS.md 和关键词命中行检索，默认关闭 |
| `FORGE_SANDBOX=docker` | 开启本地 Docker 工具，默认关闭 |

## 用 Docker 验证修复

在 Forge 仓库构建镜像。构建需要网络，执行检查时容器禁网。

```bash
docker build -t forge-sandbox:py312 - < sandbox/Dockerfile
export FORGE_SANDBOX=docker
# 进入目标项目后
forge run "用 pytest 复现失败，提出最小修复，获批后复测并总结结果"
```

容器仅接收 Python 源文件及指定配置的副本，只有 pytest、Ruff 和它们的依赖。依赖外部服务、额外包或数据文件的项目可能无法测试。检查状态、退出码和截断后的输出会显示在终端并返回模型。请核对复测结果，任务完成状态本身不证明测试通过。

## 开发与验证

```bash
uv run pytest -q
uv run ruff check .
uv run python -m compileall -q src tests
```

Linux 上设 `FORGE_DOCKER_TEST=1` 可构建镜像并验证容器隔离与修复流程。GitHub Actions 自动启用。配置密钥后可用 `FORGE_LIVE_TEST=1 uv run pytest tests/integration/test_cli.py -k live` 运行会产生费用的在线测试。

- [架构和 API](docs/ARCHITECTURE.md) · [运行、审批与恢复](docs/RUNTIME_DESIGN.md)
- [安全边界](docs/SECURITY_DESIGN.md) · [开发路线](docs/ROADMAP.md)
- [评测方法、示例报告与终端回放](docs/benchmarks/README.md) · [审计记录](docs/AUDIT.md)
