import json
import os
import re
from uuid import UUID

import httpx
import pytest
from typer.testing import CliRunner

from forge import cli


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "home"))
    return root


def invoke(*args, input="", code=0):
    result = CliRunner().invoke(cli.app, list(args), input=input, catch_exceptions=False)
    assert result.exit_code == code, result.output
    return result.output


@pytest.mark.parametrize("approved", [False, True])
def test_resume(project, monkeypatch, approved):
    monkeypatch.setenv("FORGE_API_KEY", "test-only")
    monkeypatch.setenv("FORGE_MODEL", "fake")
    seen = []

    def reply(request):
        body = json.loads(request.content)
        assert request.url.path.endswith("/chat/completions")
        assert request.headers["authorization"] == "Bearer test-only"
        messages = body["messages"]
        seen.append(messages)
        assert all("." not in t["function"]["name"] for t in body["tools"])
        msg = {"role": "assistant", "content": "ok"}
        reason = "stop"
        if len(seen) == 1:
            wid = re.search(r"[a-f0-9-]{36}", messages[0]["content"])[0]
            reason = "tool_calls"
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "workspace__write_file",
                            "arguments": json.dumps(
                                {"path": "hello.txt", "content": "hello", "workspace_id": wid}
                            ),
                        },
                    }
                ],
            }
        elif len(seen) == 2:
            assert messages[-1]["tool_call_id"] == "call-1"
        else:
            assert messages[1]["content"] == "create"
            assert messages[-1]["content"] == "continue"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": msg, "finish_reason": reason}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(reply))
    )
    invoke("init")

    def pause(*args):
        raise cli.typer.Exit(3)

    monkeypatch.setattr(cli, "confirm", pause)
    invoke("run", "create", code=3)
    sid, status = invoke("sessions").split()
    assert status == "waiting_for_approval"
    assert not (project / "hello.txt").exists()
    monkeypatch.setattr(cli, "confirm", lambda *args: approved)
    output = invoke("resume", sid, input="continue\n/exit\n")
    assert "in=6 out=4" in output
    assert len(seen) == 3
    assert (project / "hello.txt").exists() == approved
    assert "completed" in invoke("sessions")
    invoke("resume", str(UUID(int=1)), code=2)


@pytest.mark.skipif(os.getenv("FORGE_LIVE_TEST") != "1", reason="requires opt-in provider")
def test_live(project):
    (project / "sample.txt").write_text("pineapple-734", encoding="utf8")
    assert "pineapple-734" in invoke("run", "Use read_file to read sample.txt and quote its text.")


@pytest.mark.parametrize("status", [401, 429, 503])
async def test_retry(status):
    from forge.runtime import ModelAdapterError

    attempts = []

    def reply(request):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(status, text="sensitive")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ]
            },
        )

    async with httpx.AsyncClient(
        base_url="https://example.org", transport=httpx.MockTransport(reply)
    ) as client:
        model = cli.OpenAIAdapter(client, "test", retries=1)
        if status == 401:
            with pytest.raises(ModelAdapterError, match="401") as caught:
                await model.generate(messages=[])
            assert "sensitive" not in str(caught.value)
            assert len(attempts) == 1
        else:
            assert (await model.generate(messages=[])).message.content == "ok"
            assert len(attempts) == 2


def test_preview(project, monkeypatch, capsys):
    from forge.models import ToolCall

    registry = cli.WorkspaceRegistry()
    wid = registry.register(project).workspace_id
    (project / "file.txt").write_text("old\n", encoding="utf8")
    call = ToolCall(
        name="workspace.write_file",
        arguments={
            "workspace_id": str(wid),
            "path": "file.txt",
            "overwrite": True,
            "content": "new\n",
        },
    )
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert not cli.confirm(call, registry)
    output = capsys.readouterr().out
    assert "-old" in output and "+new" in output
    assert (project / "file.txt").read_text() == "old\n"


def test_config(project, monkeypatch):
    monkeypatch.setenv("FORGE_MODEL", "fake")
    monkeypatch.setenv("FORGE_API_KEY", "secret")
    monkeypatch.setenv("FORGE_BASE_URL", "http://example.org")
    assert "secret" not in invoke("chat", code=2)
    monkeypatch.setenv("FORGE_BASE_URL", "https://example.org")
    monkeypatch.setenv("FORGE_TIMEOUT", "nan")
    invoke("run", "query", code=2)
