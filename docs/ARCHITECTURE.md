# Forge 架构

CLI 是当前用户入口。运行时可脱离 Web 服务运行。FastAPI 提供健康检查、审批和工作区管理，需要宿主提供身份及授权。仓库中的 apps 目录只是占位。

## 模块边界

| 模块 | 主要职责 | 边界 |
| --- | --- | --- |
| [cli](../src/forge/cli.py) | 读取配置、登记目录、加载历史、展示差异和审批 | 每个目录独立数据库和锁，不提供多用户认证 |
| [runtime](../src/forge/runtime) | 模型与工具循环、预算检查、心跳、恢复计划和执行 | 依赖 ModelAdapter 与 ToolDispatcher，模型没有直接执行权 |
| [models](../src/forge/models) 与 [events](../src/forge/events) | 不可变消息、调用、结果、运行状态和事件协议 | 协议中预留的状态与事件不代表已经开放用户入口 |
| [context](../src/forge/context) | 预算分配、历史摘录、可选项目检索 | 仅影响出站请求，不改写原消息 |
| [tools](../src/forge/tools) 与 [security](../src/forge/security) | 工具注册、Schema 校验、权限评估和调度 | 无显式授权默认拒绝 |
| [workspaces](../src/forge/workspaces) | 目录登记、文件和 Git 工具、审查与验证 | 所有操作绑定工作区 ID |
| [execution](../src/forge/execution) | 生成有限副本，执行获批的 pytest 或 Ruff 检查 | 不挂载宿主项目，不向宿主回写 |
| [persistence](../src/forge/persistence) | SQLite 运行仓储、事件及待发布记录 | 不持有真实用户身份，授权由宿主负责 |
| [benchmark](../src/forge/benchmark.py) | 在临时目录独立评测文件编辑 | 回放、真实模型和 Docker 验收分别标记 |

## 一轮任务

1. CLI 根据当前目录选择 SQLite 数据库。新任务使用新的 run_id，续聊沿用 session_id，按消息序号读取历史。
2. OpenAIAdapter 将内部工具名的点转为双下划线，映射供应商调用 ID，生成符合输入预算的非流式请求。
3. AgentRuntime 校验模型响应。要求审批时保存请求并暂停，批准或拒绝后按原调用顺序继续。
4. 工作区工具执行并返回文本。模型可根据结果继续请求工具，直到回答、失败或触发停止条件。
5. 持久化运行原子保存最终消息、状态、事件和 Outbox。详见[运行时](RUNTIME_DESIGN.md)。

## FastAPI 宿主

入口为 [forge.api.create_app](../src/forge/api/app.py)。默认数据库为当前目录下的 forge.sqlite3，与 CLI 的按目录数据库独立。应用生命周期负责初始化仓储、启动 WorkerLeaseReaper、停止回收器并关闭数据库。宿主可通过 ForgeApiSettings 调整路径及回收间隔和批量大小。

| 路由 | 行为与前提 |
| --- | --- |
| GET /health | 进程健康检查，不验证模型与 Docker 是否可用 |
| GET /runs/{run_id}/approvals | 需要可信身份和运行授权，按创建顺序返回审批摘要 |
| POST /runs/{run_id}/approvals/{approval_id} | 还需提供运行时。请求体仅含布尔字段 approved，审批人取自宿主 |
| GET /workspaces | 返回当前主体获准查看的登记项 |
| POST /workspaces | 接收本机绝对路径 root_path 和可选 name，需要目录授权 |
| DELETE /workspaces/{workspace_id} | 按主体和访问策略软注销，保留历史，不删除磁盘文件 |

缺失必要依赖时返回 503。无效主体返回 401，受保护的运行或工作区可通过 404 隐藏存在性。工作区登记策略拒绝返回 403，冲突返回 409，参数无效通常返回 422。具体请求和响应以路由生成的 OpenAPI 为准。

CLI 不通过这些 HTTP 路由运行。内置登录、会话与任务 API、SSE 和 Web 工作台仍未提供。
