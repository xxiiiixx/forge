"""Build bounded Python project snapshots and expose the sandbox tool."""

import asyncio
import io
import os
import stat
import zipfile
from uuid import UUID

from forge.execution.docker import ExecutionBackend, ExecutionRequest
from forge.tools.registry import ToolDefinition
from forge.workspaces.file_access import WorkspaceCodeSearcher, WorkspaceFileReader
from forge.workspaces.registry import WorkspaceRegistry

SANDBOX = ToolDefinition(
    name="workspace.run_check",
    description=(
        "在离线 Docker 副本执行 pytest 或 ruff check，需要人工审批。只包含 Python 源文件和"
        "常用项目配置，预装 pytest 与 ruff。检查失败时根据输出读取源码、提议最小补丁并重新检查。"
        "不要修改测试来掩盖失败。只有 status=passed 才表示检查通过。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "workspace_id": {"type": "string", "format": "uuid", "maxLength": 36},
            "check": {"type": "string", "enum": ["pytest", "ruff"]},
        },
        "required": ["workspace_id", "check"],
        "additionalProperties": False,
    },
)

CONFIGS = {"pyproject.toml", "pytest.ini", "ruff.toml", "setup.cfg", "tox.ini"}


def snapshot(registry: WorkspaceRegistry, wid: UUID) -> bytes:
    reader = WorkspaceFileReader(registry)
    buf = io.BytesIO()
    count = 0
    total = 0

    def fail(error):
        raise error

    with registry.access(wid) as ws, zipfile.ZipFile(buf, "w") as archive:
        for root, dirs, files, fd in os.fwalk(ws.root_path, onerror=fail, follow_symlinks=False):
            relative = os.path.relpath(root, ws.root_path)
            if relative == ".":
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != (ws.root_device, ws.root_inode):
                    raise ValueError("工作区已变化")
            if relative.count(os.sep) >= 32:
                raise ValueError("项目目录层级过深")
            count += len(files) + len(dirs)
            if count > 10000:
                raise ValueError("目录条目超限")
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".")
                and "\\" not in d
                and not WorkspaceCodeSearcher._is_ignored_directory(d)
            ]
            for name in files:
                if (
                    name.startswith(".")
                    or "\\" in name
                    or not (name.endswith((".py", ".pyi")) or name in CONFIGS)
                ):
                    continue
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                path = name if relative == "." else relative + "/" + name
                data = reader.read_bytes(wid, path)
                total += len(data)
                if total > 16 * 1024 * 1024 or len(archive.filelist) >= 2048:
                    raise ValueError("工作区副本超限")
                archive.writestr(path, data)
    return buf.getvalue()


def check_handler(registry: WorkspaceRegistry, backend: ExecutionBackend):
    async def run(arguments):
        request = ExecutionRequest(check=arguments["check"])
        wid = UUID(arguments["workspace_id"])
        data = await asyncio.to_thread(snapshot, registry, wid)
        result = await backend.run(request, data)
        return result.model_dump_json()

    return run
