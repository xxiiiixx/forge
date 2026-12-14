"""严格应用单文件 Unified Diff 的工作区补丁能力。"""

import hashlib
import re
from os import PathLike
from uuid import UUID

from pydantic import Field

from forge.base import ImmutableModel
from forge.workspaces.file_access import (
    WorkspaceCodeSearcher,
    WorkspaceFileReader,
    WorkspaceFileWriter,
    WorkspaceWriteTooLargeError,
)
from forge.workspaces.registry import (
    WorkspaceError,
    WorkspacePathError,
    WorkspacePathResolver,
    WorkspaceRegistry,
)


class WorkspacePatchError(WorkspaceError, ValueError):
    """补丁格式、目标文件或补丁内容不符合安全应用要求。"""


class WorkspacePatchConflictError(WorkspacePatchError):
    """目标文件内容已变化，补丁基于过期版本，拒绝覆盖。"""


class WorkspacePatchTooLargeError(WorkspacePatchError):
    """补丁文本超过应用器配置的最大字节数。"""


class WorkspacePatchResult(ImmutableModel):
    """一次成功补丁应用的审计摘要，不包含修改后的文件内容。"""

    path: str = Field(min_length=1, description="工作区内相对文件路径")
    original_sha256: str = Field(
        pattern="^[0-9a-f]{64}$",
        description="应用前文件内容的 SHA-256",
    )
    new_sha256: str = Field(
        pattern="^[0-9a-f]{64}$",
        description="应用后文件内容的 SHA-256",
    )
    bytes_written: int = Field(ge=0, strict=True, description="原子写入的 UTF-8 字节数")
    additions: int = Field(ge=0, strict=True, description="补丁新增的行数")
    deletions: int = Field(ge=0, strict=True, description="补丁删除的行数")
    hunks: int = Field(ge=1, strict=True, description="成功应用的补丁块数量")


class WorkspacePatchApplier:
    """将严格匹配的单文件 Unified Diff 原子应用到已登记工作区。

    补丁必须同时匹配调用方提供的目标路径、文件 SHA-256 和每一行上下文。
    应用器不做模糊匹配，不创建/删除/重命名文件，也不接受二进制或模式变更。
    修改最终交给 WorkspaceFileWriter 在目标目录内原子发布。

    registry 的访问锁会覆盖读取、校验和写入，避免同一 Registry 中的 Forge
    文件工具并发修改同一工作区；工作区仍不得由不可信外部进程并发重命名或写入。
    """

    _DEFAULT_MAX_PATCH_BYTES = 1_048_576
    _MAX_CONFIGURED_PATCH_BYTES = 4 * 1_048_576
    _HUNK_HEADER = re.compile(
        r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$"
    )
    _NO_NEWLINE_MARKER = r"\ No newline at end of file"
    _UNSUPPORTED_METADATA = (
        "new file mode ",
        "deleted file mode ",
        "old mode ",
        "new mode ",
        "rename from ",
        "rename to ",
        "copy from ",
        "copy to ",
        "Binary files ",
        "GIT binary patch",
    )

    def __init__(
        self,
        registry: WorkspaceRegistry,
        *,
        max_patch_bytes: int = _DEFAULT_MAX_PATCH_BYTES,
        max_file_bytes: int = WorkspaceFileReader._DEFAULT_MAX_READ_BYTES,
    ) -> None:
        if not isinstance(registry, WorkspaceRegistry):
            raise TypeError("registry 必须是 WorkspaceRegistry 实例")
        if (
            isinstance(max_patch_bytes, bool)
            or not isinstance(max_patch_bytes, int)
            or not 1 <= max_patch_bytes <= self._MAX_CONFIGURED_PATCH_BYTES
        ):
            raise ValueError(
                f"max_patch_bytes 必须在 1 到 {self._MAX_CONFIGURED_PATCH_BYTES} 之间"
            )

        self._registry = registry
        self._reader = WorkspaceFileReader(registry, max_read_bytes=max_file_bytes)
        self._writer = WorkspaceFileWriter(registry, max_write_bytes=max_file_bytes)
        self._max_patch_bytes = max_patch_bytes

    @property
    def max_patch_bytes(self) -> int:
        """返回单次补丁允许的最大 UTF-8 字节数。"""
        return self._max_patch_bytes

    def apply_unified_diff(
        self,
        workspace_id: UUID,
        relative_path: str | PathLike[str],
        patch: str,
        *,
        expected_sha256: str,
    ) -> WorkspacePatchResult:
        """校验文件版本并原子应用只修改该文件的 Unified Diff。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        if not isinstance(patch, str) or not patch.strip():
            raise ValueError("patch 必须是非空 Unified Diff 文本")
        if "\x00" in patch:
            raise WorkspacePatchError("补丁不能包含 NUL 字符")
        if not isinstance(expected_sha256, str) or not re.fullmatch(
            r"[0-9a-fA-F]{64}", expected_sha256
        ):
            raise ValueError("expected_sha256 必须是 64 位十六进制 SHA-256")

        try:
            patch_size = len(patch.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise WorkspacePatchError("补丁文本不能编码为 UTF-8") from error
        if patch_size > self._max_patch_bytes:
            raise WorkspacePatchTooLargeError("补丁文本超过允许的最大字节数")

        parts = WorkspacePathResolver.relative_parts(relative_path)
        if not parts:
            raise WorkspacePathError("必须指定工作区内的普通文件路径")
        if any(
            WorkspaceCodeSearcher._is_ignored_directory(part) for part in parts[:-1]
        ) or WorkspaceCodeSearcher._is_ignored_file(parts[-1]):
            raise WorkspacePathError("拒绝修改依赖、构建、版本控制或凭据路径")
        normalized_path = "/".join(parts)

        # Registry 使用 RLock；reader/writer 的嵌套 access 是可重入的。
        # 持锁范围覆盖读取、哈希校验、补丁计算和原子写入，串行化 Forge 内部访问。
        with self._registry.access(workspace_id):
            original_bytes = self._reader.read_bytes(workspace_id, normalized_path)
            original_sha256 = hashlib.sha256(original_bytes).hexdigest()
            if original_sha256 != expected_sha256.lower():
                raise WorkspacePatchConflictError(
                    "目标文件已变化；请重新读取文件并基于最新内容生成补丁"
                )

            try:
                original_text = original_bytes.decode("utf-8")
            except UnicodeDecodeError as error:
                raise WorkspacePatchError("补丁仅支持 UTF-8 文本文件") from error
            if "\x00" in original_text:
                raise WorkspacePatchError("拒绝修改包含 NUL 字符的文件")

            new_text, additions, deletions, hunk_count = self._apply_patch_text(
                original_text,
                patch,
                normalized_path,
            )
            try:
                new_bytes = new_text.encode("utf-8")
            except UnicodeEncodeError as error:
                raise WorkspacePatchError("补丁结果不能编码为 UTF-8") from error
            if len(new_bytes) > self._writer.max_write_bytes:
                raise WorkspaceWriteTooLargeError("补丁结果超过允许的最大文件字节数")

            write_result = self._writer.write_bytes(
                workspace_id,
                normalized_path,
                new_bytes,
                overwrite=True,
            )

        return WorkspacePatchResult(
            path=write_result.path,
            original_sha256=original_sha256,
            new_sha256=write_result.sha256,
            bytes_written=write_result.bytes_written,
            additions=additions,
            deletions=deletions,
            hunks=hunk_count,
        )

    @classmethod
    def _apply_patch_text(
        cls,
        original_text: str,
        patch: str,
        expected_path: str,
    ) -> tuple[str, int, int, int]:
        """按行号和精确上下文应用补丁；不提供 offset/fuzz 自动修正。"""
        patch_lines = patch.splitlines(keepends=True)
        if not patch_lines:
            raise WorkspacePatchError("补丁内容为空")

        index = 0
        first_line = cls._strip_line_ending(patch_lines[0])
        if first_line.startswith("diff --git "):
            index += 1
            while index < len(patch_lines):
                metadata = cls._strip_line_ending(patch_lines[index])
                if metadata.startswith("index "):
                    index += 1
                    continue
                if metadata.startswith(cls._UNSUPPORTED_METADATA):
                    raise WorkspacePatchError("不支持新增、删除、重命名、模式或二进制补丁")
                break

        if index + 1 >= len(patch_lines):
            raise WorkspacePatchError("补丁缺少 --- / +++ 文件头")
        old_header = cls._strip_line_ending(patch_lines[index])
        new_header = cls._strip_line_ending(patch_lines[index + 1])
        if not old_header.startswith("--- ") or not new_header.startswith("+++ "):
            raise WorkspacePatchError("补丁必须包含 --- / +++ 文件头")

        old_path = old_header[4:].split("\t", 1)[0]
        new_path = new_header[4:].split("\t", 1)[0]
        if old_path != f"a/{expected_path}" or new_path != f"b/{expected_path}":
            raise WorkspacePatchError("补丁文件路径必须与授权目标路径完全一致")

        index += 2
        original_lines = original_text.splitlines(keepends=True)
        output_lines: list[str] = []
        old_cursor = 0
        additions = 0
        deletions = 0
        hunk_count = 0
        newline_match = re.search(r"\r\n|\n|\r", original_text)
        newline = newline_match.group(0) if newline_match is not None else "\n"

        while index < len(patch_lines):
            header = cls._strip_line_ending(patch_lines[index])
            match = cls._HUNK_HEADER.fullmatch(header)
            if match is None:
                raise WorkspacePatchError("补丁包含无法识别的内容或多个文件")
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            if (old_count and old_start < 1) or (new_count and new_start < 1):
                raise WorkspacePatchError("补丁块起始行号无效")
            if old_count == 0 and new_count == 0:
                raise WorkspacePatchError("补丁块不能同时没有旧行和新行")

            old_index = old_start if old_count == 0 else old_start - 1
            new_index = new_start if new_count == 0 else new_start - 1
            if old_index < old_cursor or old_index > len(original_lines):
                raise WorkspacePatchError("补丁块位置重叠或超出原文件范围")

            output_lines.extend(original_lines[old_cursor:old_index])
            old_cursor = old_index
            if len(output_lines) != new_index:
                raise WorkspacePatchError("补丁块新旧行号不一致，拒绝模糊应用")

            index += 1
            old_used = 0
            new_used = 0
            while old_used < old_count or new_used < new_count:
                if index >= len(patch_lines):
                    raise WorkspacePatchError("补丁块内容不完整")
                raw_line = patch_lines[index]
                if raw_line.startswith("@@ "):
                    raise WorkspacePatchError("补丁块行数与头部声明不一致")
                if not raw_line or raw_line[0] not in " +-":
                    raise WorkspacePatchError("补丁块包含无效行前缀")

                kind = raw_line[0]
                body = raw_line[1:]
                body_text = cls._strip_line_ending(body)
                body_has_eol = cls._has_line_ending(body)
                marker_follows = (
                    index + 1 < len(patch_lines)
                    and cls._strip_line_ending(patch_lines[index + 1])
                    == cls._NO_NEWLINE_MARKER
                )
                original_line: str | None = None
                output_line_index: int | None = None

                if kind in (" ", "-"):
                    if old_used >= old_count or old_cursor >= len(original_lines):
                        raise WorkspacePatchError("补丁删除或上下文行超出原文件范围")
                    original_line = original_lines[old_cursor]
                    if cls._strip_line_ending(original_line) != body_text:
                        raise WorkspacePatchConflictError(
                            "补丁上下文与当前文件不一致；请重新生成补丁"
                        )
                    original_has_eol = cls._has_line_ending(original_line)
                    if marker_follows:
                        if original_has_eol:
                            raise WorkspacePatchError("无换行标记与原文件内容不一致")
                    elif body_has_eol != original_has_eol:
                        raise WorkspacePatchConflictError(
                            "补丁行结束符与当前文件不一致；请重新生成补丁"
                        )
                    old_cursor += 1
                    old_used += 1

                if kind == " ":
                    output_lines.append(original_line)  # type: ignore[arg-type]
                    output_line_index = len(output_lines) - 1
                    new_used += 1
                elif kind == "+":
                    output_lines.append(body_text + newline if body_has_eol else body_text)
                    output_line_index = len(output_lines) - 1
                    new_used += 1
                    additions += 1
                elif kind == "-":
                    deletions += 1

                index += 1
                if marker_follows:
                    if kind in (" ", "+") and output_line_index is not None:
                        output_lines[output_line_index] = cls._strip_line_ending(
                            output_lines[output_line_index]
                        )
                    index += 1

            hunk_count += 1

        output_lines.extend(original_lines[old_cursor:])
        if hunk_count == 0 or (additions == 0 and deletions == 0):
            raise WorkspacePatchError("补丁必须至少包含一个实际文件修改")
        return "".join(output_lines), additions, deletions, hunk_count

    @staticmethod
    def _strip_line_ending(line: str) -> str:
        """去掉一个 LF、CRLF 或 CR 行结束符，不改动行内文本。"""
        if line.endswith("\r\n"):
            return line[:-2]
        if line.endswith(("\n", "\r")):
            return line[:-1]
        return line

    @staticmethod
    def _has_line_ending(line: str) -> bool:
        """判断文本行是否以 LF、CRLF 或 CR 结束。"""
        return line.endswith(("\n", "\r"))
