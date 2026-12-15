# Forge 终端评测

[终端回放](demo.cast) · [默认预算报告](base.json) · [紧缩预算报告](compact.json)

在仓库根目录运行 `asciinema play docs/benchmarks/demo.cast` 可观看离线对比。录制使用了已配置 Python 路径的开发环境。新环境可按下列命令复现，输出文件必须尚不存在。

```bash
uv sync --dev
uv run forge benchmark --label base --output base.json
FORGE_CONTEXT_TOKENS=20000 uv run forge benchmark --label compact --baseline base.json --output compact.json
```

## 这次跑出了什么结果

| 离线指标 | 65,536 预算 | 20,000 预算 |
|---|---:|---:|
| 文件编辑任务通过 | 4/4 | 4/4 |
| 先读后改与精确文件断言通过 | 8/8 | 8/8 |
| 成功工具调用 | 8/8 | 8/8 |
| 全部请求累计估算输入 | 132,317 | 124,905 |
| 长文件任务累计估算输入 | 49,446 | 42,034 |
| 触发压缩的请求 | 0 | 1 |

四个任务各发出三次模拟请求。降低每次请求预算后，长文件任务最后一次请求省去了较早的读取结果，累计估算输入减少 7,412，约占该任务的 15.0%。这组数字基于序列化请求大小，不能换算为实际账单或推断真实模型质量。毫秒级耗时包含本机运行时和文件操作，单轮波动较大。

## 如何读报告

- 默认使用固定脚本模拟 Chat Completions 响应，答案预先给定。真实执行工具调度、会话存储、文件读取和写入，验证运行时流程。测试项为 TOML 超时配置、Python 年龄边界、函数及调用点重命名和长文件末行修改。
- 每道题创建独立临时目录和内存 SQLite 数据库。授权仅限该题目标文件的读取、写入和补丁。模型无法通过评测工具调用宿主命令，正常 CLI 的审批策略保持不变。
- 任务通过要求运行完成、先成功读取文件、文件逐字节匹配，开启 Docker 后还要求验收测试通过。等价实现如果改变额外空白也会失败。报告不能代表通用编程能力。
- `tool_rate` 统计成功调用占已记录调用的比例。工具调用成功不保证任务通过。每个任务的 `elapsed_ms` 计时从运行时启动至返回，包含模型等待，不含额外的 Docker 验收。
- `--docker` 使用本机预先构建的镜像，明确授权对精确匹配参考答案的副本运行固定 pytest 用例。每题一条测试，未达到执行条件的题计入分母。未启用时 `test_rate` 为 null。
- `--live` 使用已配置的真实模型，会发送合成任务并产生费用。每题最多 8 个模型步骤和 12 次工具调用。报告按供应商返回的用量汇总，任意步骤缺失用量时对应总量为 null。可同时配置 `FORGE_INPUT_USD_PER_M`、`FORGE_OUTPUT_USD_PER_M` 指定每百万输入、输出 Token 的美元单价。估算费用不含缓存优惠和无用量响应的重试消耗。
- 不同代码版本可用 `--label` 标记，保存第一份 JSON 后在另一版本用 `--baseline` 比较。启动模型或容器前会校验基线报告，要求任务集、模型、回放模式和 Docker 设置一致，并检查任务列表及汇总字段。报告列出本次减基线的指标差和从成功转为失败的任务。只要有任务失败即返回退出码 1，报告仍会保存。

```bash
# 本机 Docker 验收，无需模型密钥
docker build -t forge-sandbox:py312 - < sandbox/Dockerfile
uv run forge benchmark --docker --output docker-report.json

# 仅在已配置密钥且愿意产生模型费用时执行
uv run forge benchmark --live --docker --label candidate --output live-report.json
```
