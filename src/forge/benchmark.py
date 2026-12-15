"""File-edit benchmark. Never import or execute candidate files on the host."""

import json
import math
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from forge.execution.docker import DockerBackend, ExecutionRequest
from forge.execution.workspace import snapshot
from forge.models import Message, RunState, RunStatus
from forge.models.run_state import RunBudget
from forge.persistence import SQLiteEventStore, SQLiteRuntimeStore
from forge.runtime.openai_adapter import OpenAIAdapter
from forge.workspaces import WorkspaceRegistry, WorkspaceToolset

SUITE = "forge-edits-v1"
BUDGET = RunBudget(
    max_model_steps=8,
    max_runtime_seconds=120,
    max_tool_calls=12,
    max_concurrent_tools=1,
    max_tool_output_bytes=32768,
)


@dataclass(frozen=True)
class Case:
    name: str
    path: str
    prompt: str
    initial: str
    old: str
    new: str

    @property
    def expected(self):
        return self.initial.replace(self.old, self.new, 1)


CASES = (
    Case(
        "timeout",
        "pyproject.toml",
        "把请求超时从 5 改为 30，重试次数不变。",
        "[client]\ntimeout = 5\nretries = 5\n",
        "timeout = 5",
        "timeout = 30",
    ),
    Case(
        "boundary",
        "rules.py",
        "满 18 岁即可通过。仅修改比较运算符。",
        "def eligible(age):\n    return age > 18\n",
        "> 18",
        ">= 18",
    ),
    Case(
        "rename",
        "routes.py",
        "把函数 get_id 和它的调用统一重命名为 user_id。",
        "record = {'id': 7}\n\n"
        "def get_id(row):\n    return row['id']\n\n\nlookup = get_id(record)\n",
        "get_id(row):\n    return row['id']\n\n\nlookup = get_id(record)",
        "user_id(row):\n    return row['id']\n\n\nlookup = user_id(record)",
    ),
    Case(
        "long-read",
        "limits.py",
        "仅把末尾的 MAX_ROWS 值改为 500。",
        "# keep this line\n" * 400 + "MAX_ROWS = 50\n",
        "MAX_ROWS = 50",
        "MAX_ROWS = 500",
    ),
)


TESTS = {
    "timeout": """def test_config():
    import tomllib
    from pathlib import Path
    data = tomllib.loads(Path("pyproject.toml").read_text())
    assert data["client"] == {"timeout": 30, "retries": 5}
""",
    "boundary": """def test_age():
    from rules import eligible
    assert [eligible(n) for n in (17, 18, 19)] == [False, True, True]
""",
    "rename": """def test_user_id():
    from routes import lookup, user_id
    assert user_id({"id": 9}) == 9 and lookup == 7
""",
    "long-read": """def test_rows():
    from limits import MAX_ROWS
    assert MAX_ROWS == 500
""",
}


def replay(case, wid):
    """Fixed responses exercise the real HTTP adapter, dispatcher and SQLite store."""

    def respond(request):
        body = json.loads(request.content)
        last = body["messages"][-1]
        step = {"call-0": 1, "call-1": 2}.get(last.get("tool_call_id"), 0)
        msg = {"role": "assistant", "content": "done"}
        reason = "stop"
        if step < 2:
            args = {"workspace_id": str(wid), "path": case.path}
            action = "read_file" if step == 0 else "write_file"
            if step == 1:
                args.update(content=case.expected, overwrite=True)
            reason = "tool_calls"
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call-{step}",
                        "type": "function",
                        "function": {"name": "workspace__" + action, "arguments": json.dumps(args)},
                    }
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": reason}]})

    return httpx.AsyncClient(
        base_url="https://replay.invalid", transport=httpx.MockTransport(respond)
    )


async def run_case(case, model, client, retries, limit, docker):
    with (
        TemporaryDirectory(prefix="forge-eval-") as temp,
        closing(SQLiteEventStore(":memory:")) as events,
    ):
        root = Path(temp)
        target = root / case.path
        target.write_text(case.initial, encoding="utf8")
        store = SQLiteRuntimeStore(events)
        registry = WorkspaceRegistry()
        wid = registry.register(root).workspace_id

        def allowed(state, tool, call):
            return (
                tool.name
                in ("workspace.read_file", "workspace.write_file", "workspace.apply_patch")
                and call.arguments.get("path") == case.path
                and call.arguments.get("workspace_id") == str(wid)
            )

        toolset = WorkspaceToolset(registry, store, authorizer=allowed)
        stats = []
        adapter = OpenAIAdapter(
            client or replay(case, wid),
            model,
            retries=retries,
            context_tokens=limit,
            on_context=stats.append,
            system=f"workspace_id={wid}。只能读取和编辑 {case.path}。先读后改，保留其余字符。"
            "仅可使用 read_file、write_file 和 apply_patch。",
        )
        runtime = toolset.create_agent_runtime(adapter)
        start = time.perf_counter()
        try:
            result = await runtime.run(
                RunState(session_id=uuid4(), budget=BUDGET),
                [Message(role="user", content=case.prompt)],
            )
        finally:
            if client is None:
                await adapter.client.aclose()
        state = result.state
        elapsed = round((time.perf_counter() - start) * 1000, 2)
        calls = store.list_tool_invocations(state.run_id)
        passed = sum(c.status == "succeeded" for c in calls)
        exact = target.read_bytes() == case.expected.encode()
        read_first = bool(
            calls and calls[0].name == "workspace.read_file" and calls[0].status == "succeeded"
        )
        test_status = None
        if docker:
            test_status = "skipped"
            if exact:
                (root / "test_acceptance.py").write_text(TESTS[case.name], encoding="utf8")
                check = await DockerBackend().run(
                    ExecutionRequest(check="pytest"), snapshot(registry, wid)
                )
                test_status = check.status
        return dict(
            name=case.name,
            test_status=test_status,
            status=state.status.value,
            elapsed_ms=elapsed,
            success=state.status == RunStatus.COMPLETED
            and exact
            and read_first
            and (not docker or test_status == "passed"),
            checks={"read_first": read_first, "exact_edit": exact},
            tools=len(calls),
            tools_passed=passed,
            steps=state.step_count,
            input_tokens=state.token_usage.input_tokens,
            output_tokens=state.token_usage.output_tokens,
            estimated_input=sum(s.retained for s in stats),
            compressed_requests=sum(bool(s.omitted or s.shortened) for s in stats),
        )


def summarize(rows):
    def total(key):
        return None if any(row[key] is None for row in rows) else sum(row[key] for row in rows)

    checks = [val for row in rows for val in row["checks"].values()]
    return dict(
        task_rate=total("success") / len(rows),
        check_rate=sum(checks) / len(checks),
        test_rate=sum(row["test_status"] == "passed" for row in rows) / len(rows)
        if rows[0]["test_status"] is not None
        else None,
        tool_rate=total("tools_passed") / total("tools") if total("tools") else None,
        mean_ms=round(total("elapsed_ms") / len(rows), 2),
        input_tokens=total("input_tokens"),
        output_tokens=total("output_tokens"),
        estimated_input=total("estimated_input"),
    )


async def evaluate(limit, live_settings=None, docker=False):
    model, retries, client = live_settings or ("scripted", 0, None)
    try:
        rows = [await run_case(c, model, client, retries, limit, docker) for c in CASES]
    finally:
        if client is not None:
            await client.aclose()
    return dict(
        suite=SUITE,
        docker=docker,
        mode="live" if live_settings else "replay",
        model=model,
        context_limit=limit,
        summary=summarize(rows),
        cases=rows,
    )


def add_cost(report, input_price, output_price):
    """Use explicit USD rates per million tokens, never impute missing usage."""
    totals = report["summary"]
    report["usd_per_million"] = [input_price, output_price]
    if totals["input_tokens"] is not None and totals["output_tokens"] is not None:
        totals["estimated_usd"] = (
            totals["input_tokens"] * input_price + totals["output_tokens"] * output_price
        ) / 1_000_000


def validate_baseline(baseline, *, model, live, docker):
    """在任何付费请求或容器启动之前检查身份、任务和对比需要的字段。"""
    mode = "live" if live else "replay"
    if (
        not isinstance(baseline, dict)
        or baseline.get("suite") != SUITE
        or baseline.get("mode") != mode
        or baseline.get("model") != model
        or baseline.get("docker") is not docker
    ):
        raise ValueError("基线的任务集、模式、模型或 Docker 配置不同")
    rows = baseline.get("cases")
    if (
        not isinstance(rows, list)
        or len(rows) != len(CASES)
        or not all(
            isinstance(row, dict)
            and isinstance(row.get("name"), str)
            and isinstance(row.get("success"), bool)
            for row in rows
        )
    ):
        raise ValueError("基线任务数据无效")
    previous = {row["name"]: row for row in rows}
    if set(previous) != {c.name for c in CASES}:
        raise ValueError("基线任务不一致")
    summary = baseline.get("summary")
    if (
        not isinstance(summary, dict)
        or not {
            "task_rate",
            "check_rate",
            "tool_rate",
            "mean_ms",
            "test_rate",
            "input_tokens",
            "output_tokens",
            "estimated_input",
        }
        <= summary.keys()
    ):
        raise ValueError("缺少基线指标")
    for value in summary.values():
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError("基线指标必须是有限数值或空值")
    return previous


def compare(report, baseline):
    previous = validate_baseline(
        baseline, model=report["model"], live=report["mode"] == "live", docker=report["docker"]
    )
    report["regressions"] = [
        r["name"] for r in report["cases"] if previous[r["name"]]["success"] and not r["success"]
    ]
    report["delta"] = {
        k: round(v - baseline["summary"][k], 4)
        for k, v in report["summary"].items()
        if v is not None
        and baseline["summary"].get(k) is not None
        and (
            k != "estimated_usd" or report.get("usd_per_million") == baseline.get("usd_per_million")
        )
    }
