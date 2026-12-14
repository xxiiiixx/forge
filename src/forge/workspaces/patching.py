"""严格应用单文件 Unified Diff 的工作区补丁能力。"""

import hashlib
import json
import re
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from os import PathLike
from uuid import UUID, uuid4

from pydantic import Field

from forge.base import ImmutableModel
from forge.persistence.runtime_store import (
    WorkspacePatchTransactionItem,
    WorkspacePatchTransactionRecord,
    WorkspacePatchTransactionStatus,
)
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


class WorkspacePatchRecoveryError(WorkspacePatchError):
    """补丁事务需要恢复或人工处理；工作区文件访问保持 fail closed。"""


class WorkspacePatchSpec(ImmutableModel):
    """一个现有文件的版本绑定 Unified Diff。"""

    path: str = Field(min_length=1, max_length=4096, description="工作区相对路径")
    expected_sha256: str = Field(
        pattern=r"^[0-9a-fA-F]{64}$",
        description="读取原文件时获得的 SHA-256",
    )
    patch: str = Field(min_length=1, description="只修改该文件的 Unified Diff")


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


class WorkspacePatchTransactionResult(ImmutableModel):
    """已提交多文件补丁事务的最小审计摘要。"""

    transaction_id: UUID = Field(description="事务唯一标识")
    workspace_id: UUID = Field(description="所属工作区标识")
    manifest_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="规范化事务清单摘要",
    )
    files: tuple[WorkspacePatchResult, ...] = Field(description="按事务顺序排列的文件结果")
    total_bytes_written: int = Field(ge=0, strict=True, description="所有目标文件的总字节数")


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
    _MIN_TRANSACTION_FILES = 2
    _MAX_TRANSACTION_FILES = 16
    _MAX_TRANSACTION_PATCH_BYTES = 4 * 1_048_576
    _MAX_TRANSACTION_STORAGE_BYTES = 16 * 1_048_576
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

        # Registry 访问锁覆盖文件校验和写入；持久化模式再取得 SQLite 写锁，
        # 与普通文件写入及多文件补丁事务串行化。
        with self._registry.access(workspace_id) as workspace:
            runtime_store = self._registry.runtime_store
            write_lock = (
                runtime_store.workspace_patch_write_lock()
                if runtime_store is not None
                else nullcontext()
            )
            with write_lock:
                original_bytes = self._reader._read_registered_file(workspace, parts)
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
                    raise WorkspaceWriteTooLargeError(
                        "补丁结果超过允许的最大文件字节数"
                    )

                write_result = self._writer._write_registered_file(
                    workspace,
                    parts,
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

    def apply_unified_diffs(
        self,
        workspace_id: UUID,
        patches: Sequence[WorkspacePatchSpec],
    ) -> WorkspacePatchTransactionResult:
        """先校验整个补丁集合，再通过 SQLite 恢复日志提交多文件修改。

        多文件事务仅在持久化 Registry 中开放。SQLite 在写入任何文件前保存
        原始/目标字节；逐文件发布仍是原子替换，但进程中断后下一次工作区访问
        会按日志继续完成提交。外部内容与原始/目标摘要都不匹配时拒绝覆盖。
        """
        runtime_store = self._registry.runtime_store
        owner_id = self._registry.owner_id
        if runtime_store is None or owner_id is None:
            raise WorkspacePatchError("多文件补丁事务要求按可信 owner_id 持久化的工作区")
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        if isinstance(patches, (str, bytes)) or not isinstance(patches, Sequence):
            raise TypeError("patches 必须是 WorkspacePatchSpec 序列")
        if not self._MIN_TRANSACTION_FILES <= len(patches) <= self._MAX_TRANSACTION_FILES:
            raise ValueError(
                f"patches 数量必须在 {self._MIN_TRANSACTION_FILES} 到 "
                f"{self._MAX_TRANSACTION_FILES} 之间"
            )

        normalized_specs: list[tuple[WorkspacePatchSpec, tuple[str, ...], str]] = []
        total_patch_bytes = 0
        seen_paths: set[str] = set()
        for value in patches:
            if not isinstance(value, WorkspacePatchSpec):
                raise TypeError("patches 中的每一项都必须是 WorkspacePatchSpec")
            spec = WorkspacePatchSpec.model_validate(value.model_dump())
            try:
                patch_bytes = len(spec.patch.encode("utf-8"))
            except UnicodeEncodeError as error:
                raise WorkspacePatchError("补丁文本不能编码为 UTF-8") from error
            if not spec.patch.strip() or "\x00" in spec.patch:
                raise WorkspacePatchError("每个补丁都必须是非空且不含 NUL 的文本")
            if patch_bytes > self._max_patch_bytes:
                raise WorkspacePatchTooLargeError("单个补丁文本超过允许的最大字节数")
            total_patch_bytes += patch_bytes
            if total_patch_bytes > self._MAX_TRANSACTION_PATCH_BYTES:
                raise WorkspacePatchTooLargeError("补丁集合超过允许的最大总字节数")

            parts = WorkspacePathResolver.relative_parts(spec.path)
            if not parts:
                raise WorkspacePathError("必须指定工作区内的普通文件路径")
            if any(
                WorkspaceCodeSearcher._is_ignored_directory(part) for part in parts[:-1]
            ) or WorkspaceCodeSearcher._is_ignored_file(parts[-1]):
                raise WorkspacePathError("拒绝修改依赖、构建、版本控制或凭据路径")
            normalized_path = "/".join(parts)
            if normalized_path in seen_paths:
                raise WorkspacePatchError("同一补丁事务不能重复修改同一个文件")
            seen_paths.add(normalized_path)
            normalized_specs.append((spec, parts, normalized_path))

        transaction_id = uuid4()
        prepared_items: list[WorkspacePatchTransactionItem] = []
        results: list[WorkspacePatchResult] = []
        total_storage_bytes = 0

        # 先完成所有文件的读取、版本检查和补丁解析；此阶段不触碰文件系统写入。
        with self._registry.access(workspace_id) as workspace:
            runtime_store = self._registry.runtime_store
            if runtime_store is None or self._registry.owner_id != owner_id:
                raise WorkspacePatchError("工作区持久化主体在补丁准备期间发生变化")

            for ordinal, (spec, parts, normalized_path) in enumerate(normalized_specs):
                original_bytes = self._reader._read_registered_file(workspace, parts)
                original_sha256 = hashlib.sha256(original_bytes).hexdigest()
                if original_sha256 != spec.expected_sha256.lower():
                    raise WorkspacePatchConflictError(
                        f"{normalized_path} 已变化；请重新读取文件并生成补丁"
                    )
                try:
                    original_text = original_bytes.decode("utf-8")
                except UnicodeDecodeError as error:
                    raise WorkspacePatchError(
                        f"{normalized_path} 不是受支持的 UTF-8 文本文件"
                    ) from error
                if "\x00" in original_text:
                    raise WorkspacePatchError(f"拒绝修改包含 NUL 的文件：{normalized_path}")

                new_text, additions, deletions, hunk_count = self._apply_patch_text(
                    original_text,
                    spec.patch,
                    normalized_path,
                )
                try:
                    new_bytes = new_text.encode("utf-8")
                except UnicodeEncodeError as error:
                    raise WorkspacePatchError(
                        f"{normalized_path} 的补丁结果不能编码为 UTF-8"
                    ) from error
                if len(new_bytes) > self._writer.max_write_bytes:
                    raise WorkspaceWriteTooLargeError(
                        f"{normalized_path} 的补丁结果超过单文件大小上限"
                    )

                new_sha256 = hashlib.sha256(new_bytes).hexdigest()
                if new_sha256 == original_sha256:
                    raise WorkspacePatchError(
                        f"{normalized_path} 的补丁没有产生文件内容变化"
                    )
                total_storage_bytes += len(original_bytes) + len(new_bytes)
                if total_storage_bytes > self._MAX_TRANSACTION_STORAGE_BYTES:
                    raise WorkspacePatchTooLargeError(
                        "事务原始内容与目标内容的总大小超过恢复日志上限"
                    )

                prepared_items.append(
                    WorkspacePatchTransactionItem(
                        transaction_id=transaction_id,
                        ordinal=ordinal,
                        path=normalized_path,
                        original_sha256=original_sha256,
                        new_sha256=new_sha256,
                        original_content=original_bytes,
                        new_content=new_bytes,
                        additions=additions,
                        deletions=deletions,
                        hunks=hunk_count,
                    )
                )
                results.append(
                    WorkspacePatchResult(
                        path=normalized_path,
                        original_sha256=original_sha256,
                        new_sha256=new_sha256,
                        bytes_written=len(new_bytes),
                        additions=additions,
                        deletions=deletions,
                        hunks=hunk_count,
                    )
                )

            items = tuple(prepared_items)
            manifest_sha256 = self._manifest_sha256(
                transaction_id,
                workspace_id,
                items,
            )
            record = WorkspacePatchTransactionRecord(
                transaction_id=transaction_id,
                owner_id=owner_id,
                workspace_id=workspace_id,
                status=WorkspacePatchTransactionStatus.PREPARED,
                item_count=len(items),
                total_bytes=total_storage_bytes,
                manifest_sha256=manifest_sha256,
                created_at=datetime.now(UTC),
            )
            runtime_store.create_workspace_patch_transaction(record, items)

            # 恢复日志已单独提交。随后持有 SQLite 写锁跨越全部文件发布和终态记录；
            # 其他 Forge 文件写入会等待，不会插入本事务的逐文件替换过程。
            try:
                with runtime_store.workspace_patch_transaction_lock(
                    transaction_id
                ) as (connection, stored):
                    if stored is None:
                        raise WorkspacePatchRecoveryError("补丁事务恢复日志意外消失")
                    stored_record, stored_items = stored
                    if stored_record.status == WorkspacePatchTransactionStatus.COMMITTED:
                        return WorkspacePatchTransactionResult(
                            transaction_id=transaction_id,
                            workspace_id=workspace_id,
                            manifest_sha256=manifest_sha256,
                            files=tuple(results),
                            total_bytes_written=sum(item.bytes_written for item in results),
                        )
                    if stored_record.status != WorkspacePatchTransactionStatus.PREPARED:
                        raise WorkspacePatchRecoveryError(
                            "补丁事务已进入恢复状态，必须先完成恢复"
                        )

                    try:
                        self._validate_transaction_file_states(
                            workspace,
                            stored_items,
                            allow_new=False,
                        )
                    except Exception:
                        runtime_store.finish_workspace_patch_transaction_in_transaction(
                            connection,
                            transaction_id,
                            status=WorkspacePatchTransactionStatus.ROLLED_BACK,
                            completed_at=datetime.now(UTC),
                        )
                        raise

                    self._publish_transaction_items(
                        workspace,
                        stored_items,
                        use_new_content=True,
                    )
                    runtime_store.finish_workspace_patch_transaction_in_transaction(
                        connection,
                        transaction_id,
                        status=WorkspacePatchTransactionStatus.COMMITTED,
                        completed_at=datetime.now(UTC),
                    )
            except Exception as apply_error:
                # 文件发布失败时优先恢复原始版本；若无法安全回滚则保留日志，
                # 并在后续工作区访问时尝试向前恢复，绝不覆盖未知的外部修改。
                rollback_status = self._rollback_transaction(
                    workspace,
                    transaction_id,
                )
                if rollback_status == WorkspacePatchTransactionStatus.COMMITTED:
                    return WorkspacePatchTransactionResult(
                        transaction_id=transaction_id,
                        workspace_id=workspace_id,
                        manifest_sha256=manifest_sha256,
                        files=tuple(results),
                        total_bytes_written=sum(item.bytes_written for item in results),
                    )
                if rollback_status != WorkspacePatchTransactionStatus.ROLLED_BACK:
                    raise WorkspacePatchRecoveryError(
                        "多文件补丁发布失败且无法安全回滚；工作区已锁定等待恢复"
                    ) from apply_error
                raise

        return WorkspacePatchTransactionResult(
            transaction_id=transaction_id,
            workspace_id=workspace_id,
            manifest_sha256=manifest_sha256,
            files=tuple(results),
            total_bytes_written=sum(item.bytes_written for item in results),
        )

    @staticmethod
    def _manifest_sha256(
        transaction_id: UUID,
        workspace_id: UUID,
        items: tuple[WorkspacePatchTransactionItem, ...],
    ) -> str:
        """与 RuntimeStore 使用相同字段顺序生成事务清单摘要。"""
        payload = {
            "transaction_id": str(transaction_id),
            "workspace_id": str(workspace_id),
            "items": [
                {
                    "ordinal": item.ordinal,
                    "path": item.path,
                    "original_sha256": item.original_sha256,
                    "new_sha256": item.new_sha256,
                    "additions": item.additions,
                    "deletions": item.deletions,
                    "hunks": item.hunks,
                }
                for item in items
            ],
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _validate_transaction_file_states(
        self,
        workspace,
        items: tuple[WorkspacePatchTransactionItem, ...],
        *,
        allow_new: bool,
    ) -> None:
        """在任何文件发布前确认每个目标仍是原版或本事务的目标版本。"""
        for item in items:
            parts = WorkspacePathResolver.relative_parts(item.path)
            if (
                not parts
                or any(
                    WorkspaceCodeSearcher._is_ignored_directory(part)
                    for part in parts[:-1]
                )
                or WorkspaceCodeSearcher._is_ignored_file(parts[-1])
            ):
                raise WorkspacePatchRecoveryError("恢复日志包含不允许修改的文件路径")
            try:
                current_bytes = self._reader._read_registered_file(workspace, parts)
            except Exception as error:
                raise WorkspacePatchConflictError(
                    f"{item.path} 在事务期间消失或无法安全读取"
                ) from error
            current_sha256 = hashlib.sha256(current_bytes).hexdigest()
            allowed = {item.original_sha256}
            if allow_new:
                allowed.add(item.new_sha256)
            if current_sha256 not in allowed:
                raise WorkspacePatchConflictError(
                    f"{item.path} 已被事务外部修改，拒绝覆盖或自动恢复"
                )

    def _publish_transaction_items(
        self,
        workspace,
        items: tuple[WorkspacePatchTransactionItem, ...],
        *,
        use_new_content: bool,
    ) -> None:
        """逐个原子发布目标内容或回滚内容；调用方必须持有事务 SQLite 写锁。"""
        ordered_items = items if use_new_content else tuple(reversed(items))
        for item in ordered_items:
            parts = WorkspacePathResolver.relative_parts(item.path)
            current_bytes = self._reader._read_registered_file(workspace, parts)
            current_sha256 = hashlib.sha256(current_bytes).hexdigest()
            expected_sha256 = item.original_sha256 if use_new_content else item.new_sha256
            target_sha256 = item.new_sha256 if use_new_content else item.original_sha256
            if current_sha256 == target_sha256:
                continue
            if current_sha256 != expected_sha256:
                raise WorkspacePatchConflictError(
                    f"{item.path} 在文件发布期间发生变化"
                )
            target_bytes = item.new_content if use_new_content else item.original_content
            self._writer._write_registered_file(
                workspace,
                parts,
                target_bytes,
                overwrite=True,
            )

    def _rollback_transaction(
        self,
        workspace,
        transaction_id: UUID,
    ) -> WorkspacePatchTransactionStatus | None:
        """在新 SQLite 写事务中回滚已发布文件，失败时保留恢复日志。"""
        runtime_store = self._registry.runtime_store
        if runtime_store is None:
            return None
        failure: Exception | None = None
        result: WorkspacePatchTransactionStatus | None = None
        with runtime_store.workspace_patch_transaction_lock(transaction_id) as (
            connection,
            stored,
        ):
            if stored is None:
                return None
            record, items = stored
            if record.status == WorkspacePatchTransactionStatus.COMMITTED:
                return record.status
            if record.status == WorkspacePatchTransactionStatus.ROLLED_BACK:
                return record.status
            try:
                self._validate_transaction_file_states(
                    workspace,
                    items,
                    allow_new=True,
                )
                self._publish_transaction_items(
                    workspace,
                    items,
                    use_new_content=False,
                )
            except Exception as error:
                failure = error
                runtime_store.mark_workspace_patch_transaction_recovery_required_in_transaction(
                    connection,
                    transaction_id,
                    error_code="rollback_failed",
                )
            else:
                runtime_store.finish_workspace_patch_transaction_in_transaction(
                    connection,
                    transaction_id,
                    status=WorkspacePatchTransactionStatus.ROLLED_BACK,
                    completed_at=datetime.now(UTC),
                )
                result = WorkspacePatchTransactionStatus.ROLLED_BACK
        if failure is not None:
            return WorkspacePatchTransactionStatus.RECOVERY_REQUIRED
        return result

    def _recover_pending_transaction(self, workspace) -> None:
        """工作区访问前恢复中断事务；只在原版/目标版之间做确定性前滚。"""
        runtime_store = self._registry.runtime_store
        owner_id = self._registry.owner_id
        if runtime_store is None or owner_id is None:
            return
        pending = runtime_store.get_pending_workspace_patch_transaction(
            owner_id,
            workspace.workspace_id,
        )
        if pending is None:
            return
        pending_record, _ = pending
        failure: Exception | None = None
        with runtime_store.workspace_patch_transaction_lock(
            pending_record.transaction_id
        ) as (connection, stored):
            if stored is None:
                raise WorkspacePatchRecoveryError("补丁事务恢复日志意外消失")
            record, items = stored
            if record.status not in {
                WorkspacePatchTransactionStatus.PREPARED,
                WorkspacePatchTransactionStatus.RECOVERY_REQUIRED,
            }:
                return
            try:
                self._validate_transaction_file_states(
                    workspace,
                    items,
                    allow_new=True,
                )
                self._publish_transaction_items(
                    workspace,
                    items,
                    use_new_content=True,
                )
            except Exception as error:
                failure = error
                runtime_store.mark_workspace_patch_transaction_recovery_required_in_transaction(
                    connection,
                    record.transaction_id,
                    error_code="recovery_failed",
                )
            else:
                runtime_store.finish_workspace_patch_transaction_in_transaction(
                    connection,
                    record.transaction_id,
                    status=WorkspacePatchTransactionStatus.COMMITTED,
                    completed_at=datetime.now(UTC),
                )
        if failure is not None:
            raise WorkspacePatchRecoveryError(
                "工作区存在未完成的多文件补丁事务，自动恢复失败；已阻止文件访问"
            ) from failure


def recover_pending_workspace_patch_transaction(
    registry: WorkspaceRegistry,
    workspace,
) -> None:
    """由 WorkspaceRegistry 在访问文件前调用的惰性恢复入口。"""
    if not isinstance(registry, WorkspaceRegistry):
        raise TypeError("registry 必须是 WorkspaceRegistry 实例")
    if registry.runtime_store is None:
        return
    WorkspacePatchApplier(registry)._recover_pending_transaction(workspace)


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
