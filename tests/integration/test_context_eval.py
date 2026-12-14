import json
import re
from copy import deepcopy

import httpx
import pytest
from typer.testing import CliRunner

from forge import cli
from forge.benchmark import CASES, compare, evaluate
from forge.context.budget import ContextOverflow, build_request, size
from forge.context.project import project_context


def exchange(name, content):
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": name, "function": {"name": "read_file"}}],
        },
        {"role": "tool", "tool_call_id": name, "content": content},
    ]


def test_budget_preserves_groups_and_source():
    body = {
        "tools": [{"name": "read_file"}],
        "messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "old question"},
            *exchange("old", "large" * 5000),
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "new question"},
            *exchange("new", "ok"),
        ],
    }
    before = deepcopy(body)
    compact, stats = build_request(body, 1500)
    assert stats.retained <= 1500 and stats.omitted == 3
    assert "old question" in compact["messages"][1]["content"]
    assert compact["messages"][-3:] == body["messages"][-3:]
    assert size(compact) <= 1500
    assert body == before
    assert build_request(body, 1500) == (compact, stats)


def test_parallel_tool_truncation():
    a, first = exchange("a", "中" * 2000 + "end")
    b, second = exchange("b", "x" * 6000 + "end")
    a["tool_calls"] += b["tool_calls"]
    body = {"messages": [{"role": "user", "content": "question"}, a, second, first]}
    result, stats = build_request(body, 1100)
    assert size(result) <= 1100 and stats.shortened == 2
    assert all(m["content"].endswith("end") for m in result["messages"][-2:])
    body["messages"].pop()
    with pytest.raises(ContextOverflow):
        build_request(body, 1100)


def test_cannot_drop_required_input():
    with pytest.raises(ContextOverflow):
        build_request(
            {"tools": ["schema" * 500], "messages": [{"role": "user", "content": "hi"}]}, 1024
        )


def test_repository_context(tmp_path):
    reg = cli.WorkspaceRegistry()
    wid = reg.register(tmp_path).workspace_id
    (tmp_path / "AGENTS.md").write_text("use pytest")
    (tmp_path / "lib.py").write_text("def find_user(): pass")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignored.py").write_text("find_user secret")
    (tmp_path / "link.py").symlink_to(tmp_path / ".venv" / "ignored.py")
    (tmp_path / ".env").write_text("find_user secret")
    text = project_context(reg, wid, "查找 find_user")
    assert "secret" not in text and "link.py" not in text
    result = json.loads(text)
    assert result["matches"] == [["lib.py", 1, "def find_user(): pass"]]
    assert result["AGENTS.md"] == "use pytest"


def test_resume_after_compression(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FORGE_MODEL", "fake")
    monkeypatch.setenv("FORGE_API_KEY", "test")
    monkeypatch.setenv("FORGE_CONTEXT_TOKENS", "11000")
    requests = []

    def reply(request):
        requests.append(json.loads(request.content))
        content = "long" * 4000 if len(requests) == 1 else "ok"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
                ]
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(reply))
    )
    runner = CliRunner()
    result = runner.invoke(cli.app, ["run", "hello"])
    assert result.exit_code == 0, result.output[:220]
    sid = re.search(r"[a-f0-9-]{36}", result.output)[0]
    result = runner.invoke(cli.app, ["resume", sid], input="short\n/exit\n")
    assert result.exit_code == 0 and "上下文估算" in result.output
    assert size(requests[-1]) <= 11000
    monkeypatch.setenv("FORGE_CONTEXT_TOKENS", "65536")
    result = runner.invoke(cli.app, ["resume", sid], input="again\n/exit\n")
    assert result.exit_code == 0
    assert requests[-1]["messages"][2]["content"] == "long" * 4000


async def test_regression():
    baseline = await evaluate(65536)
    compact = await evaluate(20000)
    compare(compact, baseline)
    assert compact["regressions"] == []
    assert compact["summary"]["task_rate"] == 1
    assert compact["summary"]["input_tokens"] is None
    assert compact["delta"]["estimated_input"] < 0
    compact["cases"][0]["success"] = False
    compare(compact, baseline)
    assert compact["regressions"] == [CASES[0].name]
    with pytest.raises(ValueError):
        compare(compact, {**baseline, "mode": "live"})


async def test_false_completion():
    def reply(request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "all done"},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )

    client = httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.MockTransport(reply)
    )
    report = await evaluate(65536, ("fake", 0, client))
    assert report["summary"]["task_rate"] == 0
    assert report["summary"]["input_tokens"] == len(CASES) * 10
    assert report["summary"]["tool_rate"] is None


def test_cli_benchmark(tmp_path):
    path = tmp_path / "report.json"
    runner = CliRunner()
    result = runner.invoke(cli.app, ["benchmark", "--output", str(path)])
    assert result.exit_code == 0
    assert json.loads(path.read_text())["mode"] == "replay"
    assert runner.invoke(cli.app, ["benchmark", "--output", str(path)]).exit_code != 0


def test_asymmetric_tool_batch_fits():
    a, first = exchange("a", "x" * 1000)
    b, second = exchange("b", "y")
    a["tool_calls"] += b["tool_calls"]
    body = {"messages": [{"role": "user", "content": "task"}, a, first, second]}
    result, stats = build_request(body, size(body) + 100)
    assert result == body and not stats.shortened


def test_explicit_cost():
    from forge.benchmark import add_cost

    report = {"summary": {"input_tokens": 2000, "output_tokens": 3000}}
    add_cost(report, 1, 2)
    assert report["summary"]["estimated_usd"] == pytest.approx(0.008)
