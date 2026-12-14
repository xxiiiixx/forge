"""Local Docker CLI backend. No host bind mounts or command strings from the model."""

import asyncio
from typing import Literal, Protocol
from uuid import uuid4

from forge.base import ImmutableModel

IMAGE = "forge-sandbox:py312"
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
CHECKS = {"pytest": ("python", "-m", "pytest", "-q", "--tb=short"), "ruff": ("ruff", "check", ".")}
# The archive is generated from regular files by the host. No project code runs
# before extraction. -I ignores the project PYTHONPATH during bootstrapping.
BOOTSTRAP = """
import io,os,sys,zipfile
os.mkdir('/tmp/project')
os.chdir('/tmp/project')
with zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())) as archive:
    archive.extractall()
os.execvp(sys.argv[1],sys.argv[1:])
"""


class ExecutionRequest(ImmutableModel):
    check: Literal["pytest", "ruff"]


class ExecutionResult(ImmutableModel):
    status: Literal["passed", "failed", "timeout", "unavailable"]
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False


class ExecutionBackend(Protocol):
    async def run(self, request: ExecutionRequest, snapshot: bytes) -> ExecutionResult: ...


async def _feed(writer, snapshot):
    try:
        writer.write(snapshot)
        await writer.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        writer.close()


async def _drain(reader, limit=4096):
    data = bytearray()
    truncated = False
    while chunk := await reader.read(16384):
        remaining = limit - len(data)
        data.extend(chunk[:remaining])
        truncated |= len(chunk) > remaining
    return data.decode(errors="replace"), truncated


async def _remove(name):
    try:
        proc = await asyncio.create_subprocess_exec(
            *DOCKER,
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except TimeoutError:
            proc.kill()
            await proc.wait()
    except OSError:
        pass


class DockerBackend:
    def __init__(self, timeout: float = 20):
        if not 0 < timeout <= 60:
            raise ValueError("invalid sandbox timeout")
        self.timeout = timeout

    async def run(self, request: ExecutionRequest, snapshot: bytes) -> ExecutionResult:
        name = "forge-" + uuid4().hex
        args = (
            *DOCKER,
            "run",
            "--rm",
            "-i",
            "--init",
            "--name",
            name,
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--pids-limit=64",
            "--memory=512m",
            "--memory-swap=512m",
            "--cpus=1",
            "--log-driver=none",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777",
            "--entrypoint=/usr/local/bin/python",
            IMAGE,
            "-I",
            "-c",
            BOOTSTRAP,
            *CHECKS[request.check],
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return ExecutionResult(status="unavailable", stderr="无法启动 Docker CLI")
        completed = False
        try:
            async with asyncio.timeout(self.timeout):
                _, out, err, code = await asyncio.gather(
                    _feed(proc.stdin, snapshot),
                    _drain(proc.stdout),
                    _drain(proc.stderr),
                    proc.wait(),
                )
            completed = True
            if code in (125, 126, 127):
                return ExecutionResult(
                    status="unavailable",
                    exit_code=code,
                    stderr="检查 Docker 服务和本地 forge-sandbox:py312 镜像",
                )
            return ExecutionResult(
                status="passed" if code == 0 else "failed",
                exit_code=code,
                stdout=out[0],
                stderr=err[0],
                truncated=out[1] or err[1],
            )
        except TimeoutError:
            return ExecutionResult(status="timeout")
        finally:
            if not completed:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await _remove(name)
                await asyncio.gather(_drain(proc.stdout), _drain(proc.stderr), proc.wait())
