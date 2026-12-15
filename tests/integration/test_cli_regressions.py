"""Approval and benchmark regressions with real persistence and no external API calls."""

import json
import re
from unittest.mock import Mock

import httpx
import pytest
from typer.testing import CliRunner

from forge import cli
from forge.tools.dispatcher import ToolDispatcher


@pytest.fixture
def project(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FORGE_API_KEY", "test-only")
    monkeypatch.setenv("FORGE_MODEL", "test")
    return repo


def invoke(*args, code=0):
    r = CliRunner().invoke(cli.app, list(args), input="/exit\n", catch_exceptions=False)
    assert r.exit_code == code, r.output
    return r.output


def script(monkeypatch, *requests):
    seen = []

    def reply(request):
        messages = json.loads(request.content)["messages"]
        seen.append(messages)
        reason = "stop"
        msg = {"role": "assistant", "content": "done"}
        if len(seen) == 1:
            wid = re.search(r"[a-f0-9-]{36}", messages[0]["content"])[0]
            reason = "tool_calls"
            msg = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": f"id{i}",
                        "type": "function",
                        "function": {
                            "name": "workspace__" + name,
                            "arguments": json.dumps({"workspace_id": wid, **args}),
                        },
                    }
                    for i, (name, args) in enumerate(requests)
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": reason}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(reply))
    )
    return seen


def pause(*_):
    raise cli.typer.Exit(3)


def test_preview_new_file_with_overwrite(project, monkeypatch):
    script(
        monkeypatch, ("write_file", {"path": "new.txt", "content": "new data", "overwrite": True})
    )
    output = invoke("run", "write")
    assert "+new data" in output and "非交互终端" in output
    assert not (project / "new.txt").exists()
    assert "completed" in invoke("sessions")


def test_invalid_arguments_never_enter_approval(project, monkeypatch):
    seen = script(monkeypatch, ("write_file", {"path": "new.txt"}))
    monkeypatch.setattr(cli, "confirm", lambda *_: pytest.fail("invalid request prompted"))
    invoke("run", "write")
    assert "JSON Schema" in seen[-1][-1]["content"]
    assert not (project / "new.txt").exists()
    assert "completed" in invoke("sessions")


def test_batch_keeps_valid_approval_and_preserves_order(project, monkeypatch):
    seen = script(
        monkeypatch,
        ("write_file", {"path": "bad.txt"}),
        ("write_file", {"path": "ok.txt", "content": "ok", "overwrite": True}),
    )
    approve = Mock(return_value=True)
    monkeypatch.setattr(cli, "confirm", approve)
    invoke("run", "write")
    assert approve.call_count == 1
    assert approve.call_args.args[0].arguments["path"] == "ok.txt"
    assert not (project / "bad.txt").exists()
    assert (project / "ok.txt").read_text() == "ok"
    assert [m["tool_call_id"] for m in seen[-1][-2:]] == ["id0", "id1"]
    assert "JSON Schema" in seen[-1][-2]["content"]


def test_old_malformed_pending_call_is_rejected(project, monkeypatch):
    script(monkeypatch, ("write_file", {"path": "old.txt"}))
    with monkeypatch.context() as old:
        old.setattr(ToolDispatcher, "argument_error", lambda *_: None)
        old.setattr(cli, "confirm", pause)
        invoke("run", "write", code=3)
    sid, status = invoke("sessions").split()
    assert status == "waiting_for_approval"
    assert "拒绝执行" in invoke("resume", sid)
    assert "completed" in invoke("sessions")
    assert not (project / "old.txt").exists()


def test_resume_without_docker_rejects_only_removed_tool(project, monkeypatch):
    monkeypatch.setenv("FORGE_SANDBOX", "docker")
    seen = script(
        monkeypatch,
        ("run_check", {"check": "pytest"}),
        ("write_file", {"path": "untouched.txt", "content": "no"}),
    )
    with monkeypatch.context() as first:
        first.setattr(cli, "confirm", pause)
        invoke("run", "check", code=3)
    sid, status = invoke("sessions").split()
    assert status == "waiting_for_approval"
    monkeypatch.delenv("FORGE_SANDBOX")
    output = invoke("resume", sid)
    assert "Docker 已关闭" in output and "非交互终端" in output
    assert "completed" in invoke("sessions")
    assert not (project / "untouched.txt").exists()
    assert len(seen) == 2
    assert "未执行" in seen[-1][-2]["content"]


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "replay"},
        {"docker": True},
        {"model": "wrong"},
        {"suite": "wrong"},
        {"cases": []},
        {"summary": {"task_rate": "bad"}},
    ],
)
def test_reject_bad_baseline_before_provider(project, monkeypatch, change):
    from forge.benchmark import CASES, SUITE

    baseline = {
        "mode": "live",
        "docker": False,
        "model": "test",
        "suite": SUITE,
        "cases": [{"name": c.name, "success": True} for c in CASES],
        "summary": {
            "task_rate": 1,
            "check_rate": 1,
            "tool_rate": 1,
            "test_rate": None,
            "mean_ms": 1,
            "input_tokens": 1,
            "output_tokens": 1,
            "estimated_input": 1,
        },
    }
    (project / "base.json").write_text(json.dumps({**baseline, **change}))
    monkeypatch.setattr(cli, "settings", lambda: pytest.fail("must not configure provider"))
    output = invoke(
        "benchmark", "--live", "--baseline", "base.json", "--output", "out.json", code=2
    )
    assert "未执行评测" in output
    assert not (project / "out.json").exists()


def test_missing_tool_cannot_be_approved(project, monkeypatch):
    monkeypatch.setenv("FORGE_SANDBOX", "docker")
    script(monkeypatch, ("run_check", {"check": "pytest"}))
    monkeypatch.setattr(cli, "confirm", pause)
    invoke("run", "test", code=3)
    sid, _ = invoke("sessions").split()
    monkeypatch.delenv("FORGE_SANDBOX")
    monkeypatch.setattr(cli, "confirm", lambda *_: True)
    assert "ToolApprovalConflictError" in invoke("resume", sid, code=1)
    assert "waiting_for_approval" in invoke("sessions")


def test_valid_baseline_still_writes_comparison(project):
    invoke("benchmark", "--output", "base.json")
    invoke("benchmark", "--baseline", "base.json", "--output", "comparison.json")
    report = json.loads((project / "comparison.json").read_text())
    assert report["regressions"] == []
    assert report["delta"]["task_rate"] == 0
