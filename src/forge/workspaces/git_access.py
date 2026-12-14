"""受限的只读 Git 工作区检查能力。"""

import math
import os
import re
import shutil
import stat
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import Field

from forge.base import ImmutableModel
from forge.workspaces.file_access import WorkspaceCodeSearcher
from forge.workspaces.registry import (
    WorkspaceError,
    WorkspacePathResolver,
    WorkspaceRegistry,
)


class WorkspaceGitError(WorkspaceError):
    """工作区 Git 检查失败。"""


class WorkspaceGitNotRepositoryError(WorkspaceGitError):
    """工作区根目录不是受支持的 Git 工作树。"""


class WorkspaceGitUnavailableError(WorkspaceGitError):
    """宿主机没有可用的 Git 可执行文件。"""


class WorkspaceGitCommandError(WorkspaceGitError):
    """固定的只读 Git 命令执行失败。"""


class WorkspaceGitTimeoutError(WorkspaceGitError, TimeoutError):
    """Git 命令超过配置的执行时限。"""


class WorkspaceGitOutputTooLargeError(WorkspaceGitError, ValueError):
    """Git 命令输出超过配置的字节数上限。"""


class WorkspaceGitMetadataError(WorkspaceGitNotRepositoryError):
    """Git 元数据包含外部引用、符号链接或其他不受支持的结构。"""


class WorkspaceGitChange(ImmutableModel):
    """Git porcelain v2 中的一条文件状态记录。"""

    path: str = Field(min_length=1, description="工作区内相对文件路径")
    index_status: str = Field(min_length=1, max_length=1, description="暂存区状态字符")
    worktree_status: str = Field(min_length=1, max_length=1, description="工作区状态字符")
    untracked: bool = Field(description="是否为未跟踪文件")
    conflicted: bool = Field(description="是否处于未合并冲突状态")
    head_mode: str | None = Field(default=None, max_length=6, description="HEAD 文件模式")
    index_mode: str | None = Field(default=None, max_length=6, description="暂存区文件模式")
    worktree_mode: str | None = Field(default=None, max_length=6, description="工作区文件模式")
    head_blob_oid: str | None = Field(
        default=None,
        pattern="^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
        description="HEAD 中的 Git blob object ID",
    )
    index_blob_oid: str | None = Field(
        default=None,
        pattern="^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
        description="暂存区中的 Git blob object ID",
    )


class WorkspaceGitStatus(ImmutableModel):
    """工作区当前分支与文件变更状态。"""

    branch: str | None = Field(default=None, description="当前分支；分离 HEAD 时为空")
    head_sha: str | None = Field(default=None, description="当前 HEAD 提交；尚无提交时为空")
    upstream: str | None = Field(default=None, description="配置的上游分支")
    ahead: int = Field(ge=0, strict=True, description="领先上游的提交数")
    behind: int = Field(ge=0, strict=True, description="落后上游的提交数")
    changes: tuple[WorkspaceGitChange, ...] = Field(description="文件状态；默认省略敏感路径")
    sensitive_changes_omitted: int = Field(
        ge=0,
        strict=True,
        description="因敏感路径或默认忽略目录而省略的状态记录数",
    )


class WorkspaceGitDiff(ImmutableModel):
    """单一 Git 差异视图；不会包含默认排除的凭据路径。"""

    staged: bool = Field(description="true 表示暂存区与 HEAD 的差异")
    diff: str = Field(description="Git Unified Diff；内容应视为不可信数据")
    bytes_read: int = Field(ge=0, strict=True, description="Git 原始差异输出字节数")


class WorkspaceGitFileStat(ImmutableModel):
    """单个文件在暂存区或工作区差异中的行数摘要。"""

    path: str = Field(min_length=1, description="工作区内相对文件路径")
    additions: int | None = Field(
        default=None, ge=0, strict=True, description="新增行数；二进制文件为空"
    )
    deletions: int | None = Field(
        default=None, ge=0, strict=True, description="删除行数；二进制文件为空"
    )
    binary: bool = Field(description="Git 是否将该文件识别为二进制")


class WorkspaceGitCommit(ImmutableModel):
    """Git 提交历史中的一条提交摘要。"""

    sha: str = Field(pattern="^[0-9a-f]{40,64}$", description="提交对象 SHA")
    author: str = Field(description="提交作者")
    committed_at: str = Field(description="作者时间，ISO 8601 格式")
    subject: str = Field(description="提交主题行")


class WorkspaceGitLog(ImmutableModel):
    """最近提交的有界摘要列表。"""

    commits: tuple[WorkspaceGitCommit, ...] = Field(description="从 HEAD 开始的提交摘要")


class WorkspaceGitInspector:
    """只允许固定 Git 子命令访问登记工作区，不提供任意命令执行接口。

    只支持工作区根目录本身就是 Git 工作树根目录，且 .git 是工作区内的
    普通目录。拒绝 linked worktree、外置 gitdir、对象 alternates、配置
    include 和 Git 元数据符号链接，避免 Git 将读取范围扩展到授权目录之外。

    所有调用都使用参数数组而非 Shell；清理 Git 环境变量，禁用系统/全局
    配置、fsmonitor、hooks、external diff、textconv、pager 和 lazy fetch。
    工作区不得由不可信外部进程并发修改；Registry 锁只串行化 Forge 内部访问。
    """

    _DEFAULT_TIMEOUT_SECONDS = 5.0
    _MAX_TIMEOUT_SECONDS = 30.0
    _DEFAULT_MAX_OUTPUT_BYTES = 4 * 1_024
    _MAX_CONFIGURED_OUTPUT_BYTES = 1 * 1_048_576
    _MAX_STDERR_BYTES = 8 * 1_024
    _MAX_METADATA_CONFIG_BYTES = 256 * 1_024
    _DEFAULT_MAX_METADATA_ENTRIES = 100_000
    _MAX_METADATA_ENTRIES = 500_000
    _PIPE_READ_BYTES = 64 * 1_024
    _CONFLICT_CODES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
    _STATUS_HEADER = re.compile(rb"^# ([a-z.]+) (.*)$")
    _BRANCH_AHEAD_BEHIND = re.compile(rb"^\+(\d+) -(\d+)$")
    _LOG_SHA = re.compile(r"^[0-9a-f]{40,64}$")

    def __init__(
        self,
        registry: WorkspaceRegistry,
        *,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
        max_metadata_entries: int = _DEFAULT_MAX_METADATA_ENTRIES,
    ) -> None:
        if not isinstance(registry, WorkspaceRegistry):
            raise TypeError("registry 必须是 WorkspaceRegistry 实例")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or not 0.05 <= timeout_seconds <= self._MAX_TIMEOUT_SECONDS
        ):
            raise ValueError(
                f"timeout_seconds 必须在 0.05 到 {self._MAX_TIMEOUT_SECONDS} 秒之间"
            )
        self._validate_limit(
            "max_output_bytes",
            max_output_bytes,
            256,
            self._MAX_CONFIGURED_OUTPUT_BYTES,
        )
        self._validate_limit(
            "max_metadata_entries",
            max_metadata_entries,
            100,
            self._MAX_METADATA_ENTRIES,
        )

        self._registry = registry
        self._path_resolver = WorkspacePathResolver()
        self._timeout_seconds = float(timeout_seconds)
        self._max_output_bytes = max_output_bytes
        self._max_metadata_entries = max_metadata_entries
        self._git_executable = shutil.which("git")

    @property
    def timeout_seconds(self) -> float:
        """返回单次 Git 命令允许的最长执行时间。"""
        return self._timeout_seconds

    @property
    def max_output_bytes(self) -> int:
        """返回单次 Git 命令允许的最大标准输出字节数。"""
        return self._max_output_bytes

    @property
    def registry(self) -> WorkspaceRegistry:
        """返回该检查器使用的工作区登记表，供同边界服务组合使用。"""
        return self._registry

    def status(
        self,
        workspace_id: UUID,
        *,
        include_sensitive_metadata: bool = False,
        include_untracked_files: bool = False,
    ) -> WorkspaceGitStatus:
        """读取分支和文件状态；审查模式可展开未跟踪目录并只读取敏感路径元数据。"""
        if not isinstance(include_sensitive_metadata, bool):
            raise ValueError("include_sensitive_metadata 必须是布尔值")
        if not isinstance(include_untracked_files, bool):
            raise ValueError("include_untracked_files 必须是布尔值")
        untracked_mode = "all" if include_untracked_files else "normal"
        with self._registered_repository(workspace_id) as root:
            output = self._run_git(
                root,
                [
                    "status",
                    "--porcelain=v2",
                    "--branch",
                    "--null",
                    f"--untracked-files={untracked_mode}",
                    "--no-renames",
                    "--ignore-submodules=all",
                ],
            )
        return self._parse_status(
            output,
            include_sensitive_metadata=include_sensitive_metadata,
        )

    def diff_stats(
        self,
        workspace_id: UUID,
        *,
        staged: bool = False,
    ) -> tuple[WorkspaceGitFileStat, ...]:
        """返回每个文件的增删行数，不读取或输出文件内容。"""
        if not isinstance(staged, bool):
            raise ValueError("staged 必须是布尔值")
        arguments = [
            "diff",
            "--numstat",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=all",
        ]
        if staged:
            arguments.append("--cached")
        arguments.append("--")
        arguments.append(".")
        arguments.extend(self._sensitive_pathspec_exclusions())

        with self._registered_repository(workspace_id) as root:
            output = self._run_git(root, arguments)
        return self._parse_numstat(output)

    def diff(self, workspace_id: UUID, *, staged: bool = False) -> WorkspaceGitDiff:
        """读取暂存区或工作区差异；默认排除敏感路径和生成目录。"""
        if not isinstance(staged, bool):
            raise ValueError("staged 必须是布尔值")
        arguments = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-renames",
            "--no-relative",
            "--ignore-submodules=all",
            "--unified=3",
        ]
        if staged:
            arguments.append("--cached")
        arguments.append("--")
        arguments.append(".")
        arguments.extend(self._sensitive_pathspec_exclusions())

        with self._registered_repository(workspace_id) as root:
            output = self._run_git(root, arguments)
        return WorkspaceGitDiff(
            staged=staged,
            diff=output.decode("utf-8", errors="replace"),
            bytes_read=len(output),
        )

    def log(self, workspace_id: UUID, *, limit: int = 10) -> WorkspaceGitLog:
        """读取 HEAD 可达的最近提交摘要，不读取提交文件内容。"""
        self._validate_limit("limit", limit, 1, 50)
        format_string = "%H%x1f%an%x1f%aI%x1f%s%x1e"
        with self._registered_repository(workspace_id) as root:
            output = self._run_git(
                root,
                [
                    "log",
                    f"--max-count={limit}",
                    f"--format={format_string}",
                    "--no-decorate",
                    "--no-show-signature",
                    "--no-color",
                ],
            )
        return self._parse_log(output)

    @staticmethod
    def _validate_limit(name: str, value: int, minimum: int, maximum: int) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"{name} 必须是 {minimum} 到 {maximum} 之间的整数")

    @staticmethod
    def _is_sensitive_path(path: str) -> bool:
        """复用工作区搜索器的凭据和生成目录排除规则。"""
        parts = tuple(part for part in path.replace("\\", "/").split("/") if part)
        if not parts:
            return True
        if any(
            WorkspaceCodeSearcher._is_ignored_directory(part) for part in parts
        ):
            return True
        return any(WorkspaceCodeSearcher._is_ignored_file(part) for part in parts)

    @classmethod
    def _sensitive_pathspec_exclusions(cls) -> list[str]:
        """生成 Git pathspec 排除项，避免 diff 将敏感文件内容送入模型上下文。"""
        patterns = [
            ".env",
            "**/.env",
            ".env/**",
            "**/.env/**",
            ".env.*",
            "**/.env.*",
        ]
        for directory in sorted(WorkspaceCodeSearcher._IGNORED_DIRECTORIES):
            patterns.extend((f"{directory}/**", f"**/{directory}/**"))
        for filename in sorted(WorkspaceCodeSearcher._IGNORED_FILENAMES):
            patterns.extend((filename, f"**/{filename}"))
        for suffix in WorkspaceCodeSearcher._IGNORED_SUFFIXES:
            patterns.extend((f"*{suffix}", f"**/*{suffix}"))
        return [f":(exclude,glob){pattern}" for pattern in patterns]

    @staticmethod
    def _normalize_mode(value: bytes) -> str | None:
        """验证 Git 文件模式；全零表示该状态层中不存在文件。"""
        if value == b"000000":
            return None
        if re.fullmatch(rb"[0-7]{6}", value) is None:
            raise WorkspaceGitCommandError("Git status 返回无效的文件模式")
        return value.decode("ascii")

    @staticmethod
    def _normalize_blob_oid(value: bytes) -> str | None:
        """验证 Git blob object ID；全零表示该状态层中不存在 blob。"""
        if value and not value.strip(b"0"):
            return None
        decoded = value.decode("ascii", errors="replace")
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", decoded) is None:
            raise WorkspaceGitCommandError("Git status 返回无效的 blob object ID")
        return decoded

    @classmethod
    def _parse_numstat(cls, output: bytes) -> tuple[WorkspaceGitFileStat, ...]:
        """解析 NUL 分隔的 numstat，兼容文件名中的空格、制表符和换行。"""
        results: list[WorkspaceGitFileStat] = []
        for record in output.split(b"\x00"):
            if not record:
                continue
            fields = record.split(b"\t", 2)
            if len(fields) != 3 or not fields[2]:
                raise WorkspaceGitCommandError("Git numstat 返回无法识别的文件记录")
            try:
                additions = None if fields[0] == b"-" else int(fields[0])
                deletions = None if fields[1] == b"-" else int(fields[1])
            except ValueError as error:
                raise WorkspaceGitCommandError("Git numstat 返回无效的行数") from error
            binary = additions is None or deletions is None
            if binary:
                additions = None
                deletions = None
            results.append(
                WorkspaceGitFileStat(
                    path=fields[2].decode("utf-8", errors="replace"),
                    additions=additions,
                    deletions=deletions,
                    binary=binary,
                )
            )
        return tuple(results)

    @classmethod
    def _parse_status(
        cls,
        output: bytes,
        *,
        include_sensitive_metadata: bool = False,
    ) -> WorkspaceGitStatus:
        """解析 Git porcelain v2 -z 输出；不解析含义不明的状态记录。"""
        branch: str | None = None
        head_sha: str | None = None
        upstream: str | None = None
        ahead = 0
        behind = 0
        changes: list[WorkspaceGitChange] = []
        sensitive_omitted = 0

        for record in output.split(b"\x00"):
            if not record:
                continue
            if record.startswith(b"# "):
                match = cls._STATUS_HEADER.fullmatch(record)
                if match is None:
                    raise WorkspaceGitCommandError("Git status 返回无法识别的分支元数据")
                key = match.group(1)
                value = match.group(2)
                if key == b"branch.head":
                    decoded = value.decode("utf-8", errors="replace")
                    branch = None if decoded == "(detached)" else decoded
                elif key == b"branch.oid" and value not in (b"(initial)", b"(unknown)"):
                    head_sha = value.decode("ascii", errors="replace")
                elif key == b"branch.upstream":
                    upstream = value.decode("utf-8", errors="replace")
                elif key == b"branch.ab":
                    ahead_behind = cls._BRANCH_AHEAD_BEHIND.fullmatch(value)
                    if ahead_behind is not None:
                        ahead = int(ahead_behind.group(1))
                        behind = int(ahead_behind.group(2))
                continue

            if record.startswith(b"1 "):
                fields = record.split(b" ", 8)
                if len(fields) != 9 or len(fields[1]) != 2:
                    raise WorkspaceGitCommandError("Git status 返回格式错误")
                xy = fields[1].decode("ascii", errors="replace")
                head_mode = cls._normalize_mode(fields[3])
                index_mode = cls._normalize_mode(fields[4])
                worktree_mode = cls._normalize_mode(fields[5])
                head_blob_oid = cls._normalize_blob_oid(fields[6])
                index_blob_oid = cls._normalize_blob_oid(fields[7])
                path = fields[8].decode("utf-8", errors="replace")
            elif record.startswith(b"u "):
                fields = record.split(b" ", 10)
                if len(fields) != 11 or len(fields[1]) != 2:
                    raise WorkspaceGitCommandError("Git status 冲突记录格式错误")
                xy = fields[1].decode("ascii", errors="replace")
                head_mode = None
                index_mode = None
                worktree_mode = cls._normalize_mode(fields[6])
                head_blob_oid = None
                index_blob_oid = None
                path = fields[10].decode("utf-8", errors="replace")
            elif record.startswith(b"? "):
                xy = "??"
                head_mode = None
                index_mode = None
                worktree_mode = None
                head_blob_oid = None
                index_blob_oid = None
                path = record[2:].decode("utf-8", errors="replace")
            else:
                # --no-renames 应避免 type 2；未知记录一律失败关闭。
                raise WorkspaceGitCommandError("Git status 返回不支持的文件状态记录")

            if cls._is_sensitive_path(path) and not include_sensitive_metadata:
                sensitive_omitted += 1
                continue
            changes.append(
                WorkspaceGitChange(
                    path=path,
                    index_status=xy[0],
                    worktree_status=xy[1],
                    untracked=xy == "??",
                    conflicted=xy in cls._CONFLICT_CODES or "U" in xy,
                    head_mode=head_mode,
                    index_mode=index_mode,
                    worktree_mode=worktree_mode,
                    head_blob_oid=head_blob_oid,
                    index_blob_oid=index_blob_oid,
                )
            )

        return WorkspaceGitStatus(
            branch=branch,
            head_sha=head_sha,
            upstream=upstream,
            ahead=ahead,
            behind=behind,
            changes=tuple(changes),
            sensitive_changes_omitted=sensitive_omitted,
        )

    @classmethod
    def _parse_log(cls, output: bytes) -> WorkspaceGitLog:
        """解析固定字段格式的日志；提交主题按单行显示。"""
        commits: list[WorkspaceGitCommit] = []
        for raw_record in output.split(b"\x1e"):
            record = raw_record.strip(b"\r\n")
            if not record:
                continue
            fields = record.split(b"\x1f", 3)
            if len(fields) != 4:
                raise WorkspaceGitCommandError("Git log 返回无法识别的提交记录")
            sha = fields[0].decode("ascii", errors="replace")
            if not cls._LOG_SHA.fullmatch(sha):
                raise WorkspaceGitCommandError("Git log 返回无效的提交 SHA")
            commits.append(
                WorkspaceGitCommit(
                    sha=sha,
                    author=fields[1].decode("utf-8", errors="replace"),
                    committed_at=fields[2].decode("ascii", errors="replace"),
                    subject=fields[3].decode("utf-8", errors="replace"),
                )
            )
        return WorkspaceGitLog(commits=tuple(commits))

    @staticmethod
    def _read_git_config(git_dir: Path) -> bytes:
        """读取有界的普通本地配置文件，并拒绝会扩展读取范围的 include。"""
        config_path = git_dir / "config"
        try:
            metadata = config_path.lstat()
        except OSError as error:
            raise WorkspaceGitMetadataError("Git 配置文件不可访问") from error
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > (
            WorkspaceGitInspector._MAX_METADATA_CONFIG_BYTES
        ):
            raise WorkspaceGitMetadataError("Git 配置文件类型或大小不受支持")
        config_fd: int | None = None
        try:
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            config_fd = os.open(config_path, flags)
            opened = os.fstat(config_fd)
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_dev != metadata.st_dev
                or opened.st_ino != metadata.st_ino
            ):
                raise WorkspaceGitMetadataError("Git 配置文件在打开期间发生替换")
            content_buffer = bytearray()
            while len(content_buffer) <= WorkspaceGitInspector._MAX_METADATA_CONFIG_BYTES:
                remaining = WorkspaceGitInspector._MAX_METADATA_CONFIG_BYTES + 1 - len(
                    content_buffer
                )
                chunk = os.read(config_fd, min(64 * 1_024, remaining))
                if not chunk:
                    break
                content_buffer.extend(chunk)
            if len(content_buffer) > WorkspaceGitInspector._MAX_METADATA_CONFIG_BYTES:
                raise WorkspaceGitMetadataError("Git 配置文件超过允许的大小")
            content = bytes(content_buffer)
        except WorkspaceGitMetadataError:
            raise
        except OSError as error:
            raise WorkspaceGitMetadataError("无法读取 Git 配置文件") from error
        finally:
            if config_fd is not None:
                os.close(config_fd)
        for line in content.decode("utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith(("#", ";")):
                continue
            if re.match(
                r"^\[\s*include(?:if)?(?:\s+[^]]*)?\s*\]$",
                stripped,
                flags=re.IGNORECASE,
            ):
                raise WorkspaceGitMetadataError("Git 配置 include 可能读取工作区外文件")
        return content

    def _validate_git_metadata(self, git_dir: Path) -> None:
        """拒绝 .git 树内的链接、特殊文件和外部对象数据库引用。"""
        if (git_dir / "commondir").exists() or (git_dir / "config.worktree").exists():
            raise WorkspaceGitMetadataError("暂不支持 linked worktree 或独立 worktree 配置")
        for name in ("alternates", "http-alternates"):
            if (git_dir / "objects" / "info" / name).exists():
                raise WorkspaceGitMetadataError("Git 对象 alternates 可能引用授权工作区之外")
        self._read_git_config(git_dir)

        pending = [git_dir]
        entries_seen = 0
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        entries_seen += 1
                        if entries_seen > self._max_metadata_entries:
                            raise WorkspaceGitMetadataError(
                                "Git 元数据目录项超过安全检查上限"
                            )
                        try:
                            metadata = entry.stat(follow_symlinks=False)
                        except OSError as error:
                            raise WorkspaceGitMetadataError(
                                "Git 元数据在检查期间发生变化"
                            ) from error
                        if stat.S_ISLNK(metadata.st_mode):
                            raise WorkspaceGitMetadataError(
                                "Git 元数据包含符号链接，拒绝访问"
                            )
                        if stat.S_ISDIR(metadata.st_mode):
                            pending.append(Path(entry.path))
                        elif not stat.S_ISREG(metadata.st_mode):
                            raise WorkspaceGitMetadataError(
                                "Git 元数据包含特殊文件，拒绝访问"
                            )
            except WorkspaceGitMetadataError:
                raise
            except OSError as error:
                raise WorkspaceGitMetadataError(
                    "无法安全检查 Git 元数据目录"
                ) from error

    @contextmanager
    def _registered_repository(self, workspace_id: UUID) -> Iterator[Path]:
        """持有 Registry 访问锁，验证 Git 根目录和元数据边界。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        with self._registry.access(workspace_id) as workspace:
            root = self._path_resolver.resolve(workspace, ".")
            git_dir = root / ".git"
            try:
                metadata = git_dir.lstat()
            except FileNotFoundError as error:
                raise WorkspaceGitNotRepositoryError("工作区根目录不是 Git 工作树") from error
            except OSError as error:
                raise WorkspaceGitNotRepositoryError("无法检查工作区 Git 元数据") from error
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                raise WorkspaceGitMetadataError(
                    "仅支持 .git 位于工作区内的普通目录；不支持符号链接和外置 gitdir"
                )
            self._validate_git_metadata(git_dir)
            if self._git_executable is None:
                raise WorkspaceGitUnavailableError("当前宿主机没有安装 Git")
            output = self._run_git(
                root,
                ["rev-parse", "--show-toplevel", "--absolute-git-dir"],
                output_limit=4_096,
            )
            lines = output.decode("utf-8", errors="replace").splitlines()
            if len(lines) != 2:
                raise WorkspaceGitNotRepositoryError("Git 未返回预期的工作树根目录信息")
            try:
                top_level = Path(lines[0]).resolve(strict=True)
                actual_git_dir = Path(lines[1]).resolve(strict=True)
            except (OSError, RuntimeError) as error:
                raise WorkspaceGitMetadataError("Git 工作树元数据无法规范化") from error
            if top_level != root or actual_git_dir != git_dir.resolve(strict=True):
                raise WorkspaceGitMetadataError("Git 工作树或元数据目录超出授权工作区")
            yield root

    def _run_git(
        self,
        root: Path,
        arguments: list[str],
        *,
        output_limit: int | None = None,
    ) -> bytes:
        """执行固定参数数组，并对时间、stdout 和 stderr 设置硬限制。"""
        if self._git_executable is None:
            raise WorkspaceGitUnavailableError("当前宿主机没有安装 Git")
        stdout_limit = self._max_output_bytes if output_limit is None else output_limit
        environment = {
            key: os.environ[key]
            for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
            if key in os.environ
        }
        environment.update(
            {
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "safe.directory",
                "GIT_CONFIG_VALUE_0": os.fspath(root),
                "GIT_ATTR_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_PAGER": "cat",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_NO_LAZY_FETCH": "1",
            }
        )
        command = [
            self._git_executable,
            "--no-optional-locks",
            "-C",
            os.fspath(root),
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            f"core.excludesFile={os.devnull}",
            "-c",
            f"core.attributesFile={os.devnull}",
            "-c",
            "core.pager=cat",
            "-c",
            "diff.external=",
            "-c",
            "color.ui=false",
            *arguments,
        ]
        try:
            process = subprocess.Popen(
                command,
                cwd=root,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
            )
        except OSError as error:
            raise WorkspaceGitUnavailableError("无法启动宿主机 Git 可执行文件") from error

        stdout = bytearray()
        stderr = bytearray()
        output_too_large = threading.Event()

        def drain(
            stream: Any,
            destination: bytearray,
            limit: int,
            *,
            terminate_on_overflow: bool,
        ) -> None:
            """并行排空管道，避免子进程阻塞；stdout 超限时立即终止 Git。"""
            while True:
                try:
                    chunk = stream.read(self._PIPE_READ_BYTES)
                except OSError:
                    return
                if not chunk:
                    return
                remaining = limit - len(destination)
                if len(chunk) > remaining:
                    if remaining > 0:
                        destination.extend(chunk[:remaining])
                    if terminate_on_overflow:
                        output_too_large.set()
                        try:
                            process.kill()
                        except OSError:
                            pass
                        return
                else:
                    destination.extend(chunk)

        stdout_thread = threading.Thread(
            target=drain,
            args=(process.stdout, stdout, stdout_limit),
            kwargs={"terminate_on_overflow": True},
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=drain,
            args=(process.stderr, stderr, self._MAX_STDERR_BYTES),
            kwargs={"terminate_on_overflow": False},
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()
        timed_out = False
        try:
            process.wait(timeout=self._timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                process.kill()
            except OSError:
                pass
            process.wait()
        finally:
            stdout_thread.join()
            stderr_thread.join()
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()

        if timed_out:
            raise WorkspaceGitTimeoutError("Git 命令超过允许的执行时间")
        if output_too_large.is_set():
            raise WorkspaceGitOutputTooLargeError("Git 输出超过允许的最大字节数")
        if process.returncode != 0:
            raise WorkspaceGitCommandError(
                f"Git {arguments[0]} 命令失败（退出码 {process.returncode}）"
            )
        return bytes(stdout)
