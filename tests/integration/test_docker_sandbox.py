"""Deterministic agent flow plus real container probes on Linux CI."""

import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from forge import cli
from forge.execution.docker import DOCKER, IMAGE, DockerBackend, ExecutionRequest, ExecutionResult
from forge.execution.workspace import SANDBOX, snapshot


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    registry = cli.WorkspaceRegistry()
    wid = registry.register(root).workspace_id
    return root, registry, wid


def test_snapshot(project):
    root, registry, wid = project
    (root / "ok.py").write_text("pass")
    (root / ".env").write_text("secret")
    (root / ".venv").mkdir()
    (root / ".venv" / "private.py").write_text("secret")
    (root / "link.py").symlink_to(root / ".env")
    (root / "other.py").hardlink_to(root / ".env")
    with zipfile.ZipFile(io.BytesIO(snapshot(registry, wid))) as archive:
        assert archive.namelist() == ["ok.py"]
    (root / "big.py").write_bytes(b"x" * 1048577)
    with pytest.raises(ValueError):
        snapshot(registry, wid)
    with pytest.raises(ValidationError):
        ExecutionRequest(check="bash")
    assert not SANDBOX.replay_safe and not SANDBOX.read_only


async def test_limits_and_output(monkeypatch):
    spawn = asyncio.create_subprocess_exec

    async def fake(*args, **kwargs):
        assert "--network=none" in args and "--read-only" in args
        assert "--user=65534:65534" in args and "--cap-drop=ALL" in args
        assert "--pids-limit=64" in args and "--cpus=1" in args and "--memory=512m" in args
        assert "--pull=never" in args and "-v" not in args
        return await spawn(
            sys.executable,
            "-c",
            "import sys;print('x'*100000);print('bad',file=sys.stderr);sys.exit(1)",
            **kwargs,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    result = await DockerBackend().run(ExecutionRequest(check="pytest"), b"")
    assert result.status == "failed" and result.exit_code == 1 and result.truncated
    assert len(result.stdout) == 4096 and result.stderr.strip() == "bad"


@pytest.mark.parametrize("cancel", [True, False])
async def test_cleanup(monkeypatch, cancel):
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    calls = []

    async def fake(*args, **kwargs):
        calls.append(args)
        if "rm" in args:
            return await spawn(sys.executable, "-c", "pass", **kwargs)
        proc = await spawn(sys.executable, "-c", "import time; time.sleep(10)", **kwargs)
        started.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    task = asyncio.create_task(DockerBackend(0.2).run(ExecutionRequest(check="pytest"), b""))
    await started.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task).status == "timeout"
    assert calls[1][-3:] == ("rm", "-f", calls[0][calls[0].index("--name") + 1])


@pytest.fixture(scope="module")
def image():
    if os.getenv("FORGE_DOCKER_TEST") != "1" and os.getenv("GITHUB_ACTIONS") != "true":
        pytest.skip("requires Docker Engine on Linux")
    dockerfile = Path(__file__).resolve().parents[2] / "sandbox" / "Dockerfile"
    subprocess.run(
        [*DOCKER, "build", "-t", IMAGE, "-"], input=dockerfile.read_bytes(), timeout=180, check=True
    )


async def test_live_isolation(project, image):
    root, registry, wid = project
    test = root / "test_sandbox.py"
    test.write_text("""import os
from pathlib import Path


def test_isolation():
    assert os.getuid() == 65534
    assert 'OPENAI_API_KEY' not in os.environ
    assert not Path('/var/run/docker.sock').exists()
    assert not Path('.env').exists()
    assert os.listdir('/sys/class/net') == ['lo']
    Path('marker').write_text('inside')
""")
    (root / ".env").write_text("secret")
    for check in ("pytest", "ruff"):
        result = await DockerBackend().run(ExecutionRequest(check=check), snapshot(registry, wid))
        assert result.status == "passed", result
    assert not (root / "marker").exists()
    test.write_text("def test_wait():\n    import time\n    time.sleep(30)\n")
    assert (
        await DockerBackend(2).run(ExecutionRequest(check="pytest"), snapshot(registry, wid))
    ).status == "timeout"


@pytest.mark.parametrize("approved", [True, False])
def test_repair(project, monkeypatch, approved, request):
    root, _, _ = project
    monkeypatch.chdir(root)
    monkeypatch.setenv("FORGE_HOME", str(root.parent / "home"))
    monkeypatch.setenv("FORGE_MODEL", "test")
    monkeypatch.setenv("FORGE_API_KEY", "test")
    monkeypatch.setenv("FORGE_SANDBOX", "docker")
    target = root / "answer.py"
    target.write_text("value = 1\n")
    (root / "test_answer.py").write_text(
        "from answer import value\ndef test_value(): assert value==2\n"
    )
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    outcomes = []
    approvals = []

    async def run(self, request, data):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            ok = archive.read("answer.py") == b"value = 2\n"
        outcomes.append(ok)
        return ExecutionResult(
            status="passed" if ok else "failed",
            exit_code=0 if ok else 1,
            stdout="ok" if ok else "assert 1 == 2",
        )

    if approved and (
        os.getenv("FORGE_DOCKER_TEST") == "1" or os.getenv("GITHUB_ACTIONS") == "true"
    ):
        request.getfixturevalue("image")
        original = DockerBackend.run

        async def real(self, check, data):
            result = await original(self, check, data)
            outcomes.append(result.status == "passed")
            return result

        monkeypatch.setattr(DockerBackend, "run", real)
    else:
        monkeypatch.setattr(DockerBackend, "run", run)

    def confirm(call, registry):
        approvals.append(call.name)
        return approved

    monkeypatch.setattr(cli, "confirm", confirm)

    def reply(request):
        messages = json.loads(request.content)["messages"]
        wid = re.search(r"[a-f0-9-]{36}", messages[0]["content"])[0]
        step = len(approvals)
        reason = "stop"
        msg = {"role": "assistant", "content": "finished"}
        if step == 0 or approved and step < 3:
            tool = "workspace__run_check"
            args = {"workspace_id": wid, "check": "pytest"}
            if step == 1:
                assert "assert 1 == 2" in messages[-1]["content"]
                tool = "workspace__apply_patch"
                args = {
                    "workspace_id": wid,
                    "path": "answer.py",
                    "expected_sha256": digest,
                    "patch": "--- a/answer.py\n+++ b/answer.py\n"
                    "@@ -1 +1 @@\n-value = 1\n+value = 2\n",
                }
            reason = "tool_calls"
            msg = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"c{step}",
                        "type": "function",
                        "function": {"name": tool, "arguments": json.dumps(args)},
                    }
                ],
            }
        elif approved:
            assert json.loads(messages[-1]["content"])["status"] == "passed"
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": reason}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(reply))
    )
    result = CliRunner().invoke(cli.app, ["run", "fix"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert outcomes == ([False, True] if approved else [])
    assert len(approvals) == (3 if approved else 1)
    assert target.read_text() == ("value = 2\n" if approved else "value = 1\n")


def test_sandbox_import_without_cli():
    subprocess.run(
        [sys.executable, "-c", "from forge.execution.workspace import SANDBOX"],
        check=True,
        timeout=15,
    )


async def test_benchmark_acceptance(image):
    from forge.benchmark import evaluate

    report = await evaluate(20000, docker=True)
    assert report["summary"]["test_rate"] == 1, report["cases"]
    assert report["summary"]["task_rate"] == 1
