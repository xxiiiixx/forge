"""不可变的工作区变更审查快照与有效性验证。"""

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, field_validator, model_validator

from forge.base import ImmutableModel
from forge.validation import normalize_utc_timestamp
from forge.workspaces.file_access import WorkspaceFileReader, WorkspaceFileTooLargeError
from forge.workspaces.git_access import (
    WorkspaceGitChange,
    WorkspaceGitFileStat,
    WorkspaceGitInspector,
)
from forge.workspaces.registry import (
    WorkspaceError,
    WorkspaceRegistry,
)


class WorkspaceChangeReviewError(WorkspaceError):
    """工作区变更审查无法安全完成。"""


class WorkspaceChangeReviewLimitError(WorkspaceChangeReviewError, ValueError):
    """工作区变更数量超过单次审查的配置上限。"""


WorkspaceChangeKind = Literal[
    "added",
    "modified",
    "deleted",
    "untracked",
    "replaced",
    "conflicted",
    "type_changed",
]
WorkspaceChangeHashState = Literal[
    "hashed",
    "deleted",
    "skipped_sensitive",
    "too_large",
    "unreadable",
]
WorkspaceChangeRisk = Literal[
    "sensitive_path",
    "merge_conflict",
    "deleted_file",
    "untracked_file",
    "file_mode_change",
    "symlink",
    "executable_file",
    "automation_config",
    "dependency_manifest",
    "build_or_deploy_config",
    "large_change",
    "file_too_large_to_hash",
    "unreadable_worktree_file",
]


class WorkspaceChangeFile(ImmutableModel):
    """一个发生变化的文件及其 Git 状态、摘要和风险标记。"""

    path: str = Field(min_length=1, description="工作区内相对文件路径")
    change_type: WorkspaceChangeKind = Field(description="基于 Git 状态推导的变更类型")
    staged: bool = Field(description="是否包含已暂存区变更")
    unstaged: bool = Field(description="是否包含未暂存或未跟踪变更")
    sensitive: bool = Field(description="是否命中默认敏感文件/生成目录排除规则")
    conflicted: bool = Field(description="是否存在未合并冲突")
    head_blob_oid: str | None = Field(
        default=None,
        pattern="^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
        description="HEAD 版本的 Git blob object ID",
    )
    index_blob_oid: str | None = Field(
        default=None,
        pattern="^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
        description="暂存区版本的 Git blob object ID",
    )
    worktree_sha256: str | None = Field(
        default=None,
        pattern="^[0-9a-f]{64}$",
        description="当前工作区文件内容 SHA-256；敏感或不可安全读取时为空",
    )
    hash_state: WorkspaceChangeHashState = Field(description="工作区内容摘要的采集状态")
    staged_additions: int | None = Field(
        default=None, ge=0, strict=True, description="暂存区新增行数；未知或二进制时为空"
    )
    staged_deletions: int | None = Field(
        default=None, ge=0, strict=True, description="暂存区删除行数；未知或二进制时为空"
    )
    unstaged_additions: int | None = Field(
        default=None, ge=0, strict=True, description="未暂存新增行数；未知或二进制时为空"
    )
    unstaged_deletions: int | None = Field(
        default=None, ge=0, strict=True, description="未暂存删除行数；未知或二进制时为空"
    )
    binary: bool = Field(description="Git 是否将暂存或未暂存差异识别为二进制")
    risk_flags: tuple[WorkspaceChangeRisk, ...] = Field(description="确定性路径/状态风险标记")

    @model_validator(mode="after")
    def validate_hash_state(self) -> "WorkspaceChangeFile":
        """确保哈希值只在读取成功时出现。"""
        if (self.hash_state == "hashed") != (self.worktree_sha256 is not None):
            raise ValueError("worktree_sha256 必须与 hash_state=hashed 同时出现")
        if self.hash_state == "deleted" and self.change_type != "deleted":
            raise ValueError("只有已删除文件才能使用 hash_state=deleted")
        return self


class WorkspaceChangeReview(ImmutableModel):
    """一次不可变的工作区变更审查快照。

    snapshot_sha256 对审查字段进行规范化 JSON 哈希，不包含 review_id 和 reviewed_at；
    因此相同证据会得到相同摘要，且可在后续重新计算以检查证据是否变化。
    review_id 用于引用账本记录；它不参与快照摘要，因此同一证据在不同运行中
    仍会得到相同的 snapshot_sha256。
    """

    review_id: UUID = Field(default_factory=uuid4, description="审查记录唯一标识")
    workspace_id: UUID = Field(description="被审查的已登记工作区")
    branch: str | None = Field(default=None, description="当前分支；分离 HEAD 时为空")
    head_sha: str | None = Field(default=None, description="审查时的 HEAD 提交")
    upstream: str | None = Field(default=None, description="配置的上游分支")
    ahead: int = Field(ge=0, strict=True, description="领先上游的提交数")
    behind: int = Field(ge=0, strict=True, description="落后上游的提交数")
    files: tuple[WorkspaceChangeFile, ...] = Field(description="按路径排序的变更文件")
    files_changed: int = Field(ge=0, strict=True, description="变更文件总数")
    staged_files: int = Field(ge=0, strict=True, description="包含暂存区变更的文件数")
    unstaged_files: int = Field(ge=0, strict=True, description="包含未暂存/未跟踪变更的文件数")
    untracked_files: int = Field(ge=0, strict=True, description="未跟踪文件数")
    conflicted_files: int = Field(ge=0, strict=True, description="冲突文件数")
    sensitive_files: int = Field(ge=0, strict=True, description="命中敏感路径规则的文件数")
    high_risk_files: int = Field(ge=0, strict=True, description="至少命中一个高风险标记的文件数")
    sensitive_changes_omitted: int = Field(
        ge=0,
        strict=True,
        description="Git 状态层面仍未能纳入的敏感路径数量",
    )
    verification_ready: bool = Field(
        description="所有变更文件都具备可验证的工作区证据；否则验证必须 fail closed"
    )
    warnings: tuple[str, ...] = Field(description="审查不完整或需要注意的原因代码")
    reviewed_at: datetime = Field(description="审查生成时间")
    snapshot_sha256: str = Field(
        pattern="^[0-9a-f]{64}$",
        description="不包含时间戳的规范化审查快照 SHA-256",
    )

    @field_validator("reviewed_at")
    @classmethod
    def normalize_reviewed_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "reviewed_at")

    @model_validator(mode="after")
    def validate_review_snapshot(self) -> "WorkspaceChangeReview":
        """验证摘要、计数和完整性标志与不可变文件记录一致。"""
        expected_counts = {
            "files_changed": len(self.files),
            "staged_files": sum(item.staged for item in self.files),
            "unstaged_files": sum(item.unstaged for item in self.files),
            "untracked_files": sum(
                item.change_type in {"untracked", "replaced"} for item in self.files
            ),
            "conflicted_files": sum(item.conflicted for item in self.files),
            "sensitive_files": sum(item.sensitive for item in self.files),
            "high_risk_files": sum(_is_high_risk(item.risk_flags) for item in self.files),
        }
        for field_name, expected in expected_counts.items():
            if getattr(self, field_name) != expected:
                raise ValueError(f"{field_name} 与文件记录不一致")

        ready = (
            self.sensitive_changes_omitted == 0
            and "submodules_not_reviewed" not in self.warnings
            and all(
                item.hash_state in {"hashed", "deleted"} and not item.conflicted
                for item in self.files
            )
        )
        if self.verification_ready != ready:
            raise ValueError("verification_ready 与文件证据完整性不一致")

        payload = self.model_dump(
            mode="json",
            exclude={"review_id", "reviewed_at", "snapshot_sha256"},
        )
        expected_digest = _snapshot_digest(payload)
        if not hmac.compare_digest(expected_digest, self.snapshot_sha256):
            raise ValueError("snapshot_sha256 与审查内容不匹配")
        return self


class WorkspaceChangeReviewVerification(ImmutableModel):
    """一次审查快照与当前工作区证据的比较结果。"""

    verification_id: UUID = Field(
        default_factory=uuid4,
        description="验证记录唯一标识",
    )
    review_id: UUID | None = Field(default=None, description="被验证的原始审查记录")
    workspace_id: UUID = Field(description="被验证的已登记工作区")
    expected_snapshot_sha256: str = Field(
        pattern="^[0-9a-f]{64}$",
        description="调用方持有的原始审查快照摘要",
    )
    actual_snapshot_sha256: str | None = Field(
        default=None,
        pattern="^[0-9a-f]{64}$",
        description="重新审查得到的当前快照摘要",
    )
    verifiable: bool = Field(description="原始和当前快照是否都具备完整验证证据")
    matches: bool | None = Field(description="快照是否一致；证据不完整时为空")
    reason: Literal[
        "original_review_not_verifiable",
        "current_review_not_verifiable",
        "workspace_changed",
    ] | None = Field(default=None, description="无法验证或摘要不一致时的原因")
    checked_at: datetime = Field(description="验证时间")

    @field_validator("checked_at")
    @classmethod
    def normalize_checked_at(cls, value: datetime) -> datetime:
        return normalize_utc_timestamp(value, "checked_at")

    @model_validator(mode="after")
    def validate_verification_result(self) -> "WorkspaceChangeReviewVerification":
        """禁止把不完整证据表示成成功或失败的确定性比较。"""
        if self.verifiable != (self.matches is not None):
            raise ValueError("matches 必须且只能在 verifiable=true 时提供")
        if self.matches is True and self.reason is not None:
            raise ValueError("匹配成功时不能提供失败原因")
        if self.matches is False and self.reason != "workspace_changed":
            raise ValueError("快照不匹配时必须标记 workspace_changed")
        if not self.verifiable and self.reason not in {
            "original_review_not_verifiable",
            "current_review_not_verifiable",
        }:
            raise ValueError("证据不完整时必须说明原因")
        return self


def _snapshot_digest(payload: Mapping[str, object]) -> str:
    """计算键顺序稳定、无空白差异的 UTF-8 JSON 摘要。"""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_high_risk(flags: tuple[WorkspaceChangeRisk, ...]) -> bool:
    """判断是否命中需要优先人工检查的状态或路径标记。"""
    high_risk = {
        "sensitive_path",
        "merge_conflict",
        "deleted_file",
        "file_mode_change",
        "symlink",
        "executable_file",
        "automation_config",
        "dependency_manifest",
        "build_or_deploy_config",
        "large_change",
        "file_too_large_to_hash",
        "unreadable_worktree_file",
    }
    return any(flag in high_risk for flag in flags)


class WorkspaceChangeReviewer:
    """汇总 Git 状态、暂存/未暂存行数和安全文件摘要。

    审查只读取 Git 元数据与普通文件摘要，不返回敏感文件内容或完整 diff。
    对无法安全读取的文件明确标记不完整，后续验证不会将其当作有效证据。
    Registry 锁覆盖整个审查过程，串行化 Forge 内部的工作区读写；它不能阻止
    不可信外部进程并发修改工作区，因此调用方仍需维护既有工作区安全前提。
    """

    _DEFAULT_MAX_REVIEW_FILES = 10
    _MAX_REVIEW_FILES = 100
    _DEFAULT_MAX_FILE_HASH_BYTES = WorkspaceFileReader._DEFAULT_MAX_READ_BYTES
    _HIGH_RISK_LINE_COUNT = 500
    _AUTOMATION_DIRECTORIES = (
        ".github/workflows/",
        ".gitlab-ci/",
        ".circleci/",
        ".buildkite/",
        ".husky/",
    )
    _AUTOMATION_FILENAMES = {
        ".pre-commit-config.yaml",
        ".gitlab-ci.yml",
        "makefile",
        "dockerfile",
        "docker-compose.yml",
        "compose.yaml",
        "tox.ini",
        "noxfile.py",
    }
    _DEPENDENCY_FILENAMES = {
        "pyproject.toml",
        "uv.lock",
        "poetry.lock",
        "requirements.txt",
        "pipfile",
        "pipfile.lock",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "cargo.toml",
        "cargo.lock",
        "go.mod",
        "go.sum",
        "composer.json",
        "composer.lock",
    }

    def __init__(
        self,
        registry: WorkspaceRegistry,
        git_inspector: WorkspaceGitInspector,
        *,
        max_review_files: int = _DEFAULT_MAX_REVIEW_FILES,
        max_file_hash_bytes: int = _DEFAULT_MAX_FILE_HASH_BYTES,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(registry, WorkspaceRegistry):
            raise TypeError("registry 必须是 WorkspaceRegistry 实例")
        if not isinstance(git_inspector, WorkspaceGitInspector):
            raise TypeError("git_inspector 必须是 WorkspaceGitInspector 实例")
        if git_inspector.registry is not registry:
            raise ValueError("git_inspector 必须使用同一个 WorkspaceRegistry")
        self._validate_limit(
            "max_review_files",
            max_review_files,
            1,
            self._MAX_REVIEW_FILES,
        )
        self._validate_limit(
            "max_file_hash_bytes",
            max_file_hash_bytes,
            1,
            WorkspaceFileReader._MAX_CONFIGURED_READ_BYTES,
        )
        if clock is not None and not callable(clock):
            raise TypeError("clock 必须可调用")

        self._registry = registry
        self._git = git_inspector
        self._reader = WorkspaceFileReader(registry, max_read_bytes=max_file_hash_bytes)
        self._max_review_files = max_review_files
        self._clock = clock or (lambda: datetime.now(UTC))

    @staticmethod
    def _validate_limit(name: str, value: int, minimum: int, maximum: int) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"{name} 必须是 {minimum} 到 {maximum} 之间的整数")

    def review(
        self,
        workspace_id: UUID,
        *,
        review_id: UUID | None = None,
    ) -> WorkspaceChangeReview:
        """创建不可变快照；文件数量或 Git 输出超限时拒绝生成部分审查。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")

        # RLock 可重入；覆盖状态读取和逐文件哈希，避免 Forge 内部写入插入审查过程。
        with self._registry.access(workspace_id):
            status = self._git.status(
                workspace_id,
                include_sensitive_metadata=True,
                include_untracked_files=True,
            )
            changes = self._coalesce_changes(status.changes)
            if len(changes) > self._max_review_files:
                raise WorkspaceChangeReviewLimitError(
                    "变更文件数量超过单次审查上限；请拆分变更后再审查"
                )

            staged_stats = {
                item.path: item
                for item in self._git.diff_stats(workspace_id, staged=True)
            }
            unstaged_stats = {
                item.path: item
                for item in self._git.diff_stats(workspace_id, staged=False)
            }
            files = tuple(
                self._review_file(
                    workspace_id,
                    change,
                    staged_stats.get(change.path),
                    unstaged_stats.get(change.path),
                )
                for change in sorted(changes, key=lambda item: item.path)
            )
            warnings = set()
            if any(item.hash_state == "skipped_sensitive" for item in files):
                warnings.add("sensitive_file_contents_not_read")
            if any(item.hash_state == "too_large" for item in files):
                warnings.add("some_files_exceed_hash_limit")
            if any(item.hash_state == "unreadable" for item in files):
                warnings.add("some_changed_files_could_not_be_safely_read")
            if status.sensitive_changes_omitted:
                warnings.add("some_sensitive_paths_were_omitted")

            if any(item.conflicted for item in files):
                warnings.add("merge_conflicts_require_manual_review")
            if self._has_gitmodules(workspace_id, status.changes):
                warnings.add("submodules_not_reviewed")

            verification_ready = (
                status.sensitive_changes_omitted == 0
                and "submodules_not_reviewed" not in warnings
                and all(
                    item.hash_state in {"hashed", "deleted"} and not item.conflicted
                    for item in files
                )
            )
            reviewed_at = normalize_utc_timestamp(self._clock(), "reviewed_at")
            payload: dict[str, object] = {
                "workspace_id": str(workspace_id),
                "branch": status.branch,
                "head_sha": status.head_sha,
                "upstream": status.upstream,
                "ahead": status.ahead,
                "behind": status.behind,
                "files": [item.model_dump(mode="json") for item in files],
                "files_changed": len(files),
                "staged_files": sum(item.staged for item in files),
                "unstaged_files": sum(item.unstaged for item in files),
                "untracked_files": sum(
                    item.change_type in {"untracked", "replaced"} for item in files
                ),
                "conflicted_files": sum(item.conflicted for item in files),
                "sensitive_files": sum(item.sensitive for item in files),
                "high_risk_files": sum(_is_high_risk(item.risk_flags) for item in files),
                "sensitive_changes_omitted": status.sensitive_changes_omitted,
                "verification_ready": verification_ready,
                "warnings": sorted(warnings),
            }
            return WorkspaceChangeReview(
                **payload,
                review_id=review_id or uuid4(),
                reviewed_at=reviewed_at,
                snapshot_sha256=_snapshot_digest(payload),
            )

    def verify(
        self,
        workspace_id: UUID,
        expected_snapshot_sha256: str,
        *,
        original_verification_ready: bool,
        review_id: UUID | None = None,
        verification_id: UUID | None = None,
    ) -> WorkspaceChangeReviewVerification:
        """重新生成快照并比较摘要；任一侧证据不完整时 fail closed。"""
        if not isinstance(workspace_id, UUID):
            raise TypeError("workspace_id 必须是 UUID")
        if not isinstance(expected_snapshot_sha256, str) or re.fullmatch(
            r"[0-9a-fA-F]{64}",
            expected_snapshot_sha256,
        ) is None:
            raise ValueError("expected_snapshot_sha256 必须是 64 位十六进制 SHA-256")
        if not isinstance(original_verification_ready, bool):
            raise TypeError("original_verification_ready 必须是布尔值")
        if review_id is not None and not isinstance(review_id, UUID):
            raise TypeError("review_id 必须是 UUID")
        if verification_id is not None and not isinstance(verification_id, UUID):
            raise TypeError("verification_id 必须是 UUID")

        actual_verification_id = verification_id or uuid4()
        expected = expected_snapshot_sha256.lower()
        checked_at = normalize_utc_timestamp(self._clock(), "checked_at")
        if not original_verification_ready:
            return WorkspaceChangeReviewVerification(
                verification_id=actual_verification_id,
                review_id=review_id,
                workspace_id=workspace_id,
                expected_snapshot_sha256=expected,
                actual_snapshot_sha256=None,
                verifiable=False,
                matches=None,
                reason="original_review_not_verifiable",
                checked_at=checked_at,
            )

        current = self.review(workspace_id)
        if not current.verification_ready:
            return WorkspaceChangeReviewVerification(
                verification_id=actual_verification_id,
                review_id=review_id,
                workspace_id=workspace_id,
                expected_snapshot_sha256=expected,
                actual_snapshot_sha256=current.snapshot_sha256,
                verifiable=False,
                matches=None,
                reason="current_review_not_verifiable",
                checked_at=checked_at,
            )

        matches = hmac.compare_digest(expected, current.snapshot_sha256)
        return WorkspaceChangeReviewVerification(
            verification_id=actual_verification_id,
            review_id=review_id,
            workspace_id=workspace_id,
            expected_snapshot_sha256=expected,
            actual_snapshot_sha256=current.snapshot_sha256,
            verifiable=True,
            matches=matches,
            reason=None if matches else "workspace_changed",
            checked_at=checked_at,
        )

    @staticmethod
    def _coalesce_changes(
        changes: tuple[WorkspaceGitChange, ...],
    ) -> tuple[WorkspaceGitChange, ...]:
        """合并 Git 对已暂存删除后重新创建的同名路径产生的双状态记录。"""
        grouped: dict[str, list[WorkspaceGitChange]] = {}
        for change in changes:
            grouped.setdefault(change.path, []).append(change)

        combined: list[WorkspaceGitChange] = []
        for path, records in grouped.items():
            if len(records) == 1:
                combined.append(records[0])
                continue
            tracked = [item for item in records if not item.untracked]
            untracked = [item for item in records if item.untracked]
            if (
                len(records) != 2
                or len(tracked) != 1
                or len(untracked) != 1
                or tracked[0].index_status != "D"
            ):
                raise WorkspaceChangeReviewError(
                    "Git status 为同一路径返回无法安全合并的多条记录"
                )
            original = tracked[0]
            combined.append(
                WorkspaceGitChange(
                    path=path,
                    index_status=original.index_status,
                    worktree_status=original.worktree_status,
                    untracked=True,
                    conflicted=original.conflicted or untracked[0].conflicted,
                    head_mode=original.head_mode,
                    index_mode=original.index_mode,
                    worktree_mode=original.worktree_mode,
                    head_blob_oid=original.head_blob_oid,
                    index_blob_oid=original.index_blob_oid,
                )
            )
        return tuple(combined)

    def _has_gitmodules(
        self,
        workspace_id: UUID,
        changes: tuple[WorkspaceGitChange, ...],
    ) -> bool:
        """检测仓库是否声明 Git submodule；其内容不在本审查器的授权范围内。"""
        if any(change.path == ".gitmodules" for change in changes):
            return True
        try:
            self._reader.read_bytes(workspace_id, ".gitmodules")
        except WorkspaceFileTooLargeError:
            return True
        except WorkspaceError:
            return False
        return True

    def _review_file(
        self,
        workspace_id: UUID,
        change: WorkspaceGitChange,
        staged_stat: WorkspaceGitFileStat | None,
        unstaged_stat: WorkspaceGitFileStat | None,
    ) -> WorkspaceChangeFile:
        """为一个 Git 状态生成摘要和确定性风险标记。"""
        change_type = self._change_type(change)
        sensitive = self._git._is_sensitive_path(change.path)
        if sensitive:
            hash_state: WorkspaceChangeHashState = "skipped_sensitive"
            worktree_sha256 = None
        elif change_type == "deleted":
            hash_state = "deleted"
            worktree_sha256 = None
        else:
            try:
                content = self._reader.read_bytes(workspace_id, change.path)
            except WorkspaceFileTooLargeError:
                hash_state = "too_large"
                worktree_sha256 = None
            except WorkspaceError:
                hash_state = "unreadable"
                worktree_sha256 = None
            else:
                hash_state = "hashed"
                worktree_sha256 = hashlib.sha256(content).hexdigest()

        binary = bool(
            (staged_stat is not None and staged_stat.binary)
            or (unstaged_stat is not None and unstaged_stat.binary)
        )
        staged_additions = staged_stat.additions if staged_stat is not None else None
        staged_deletions = staged_stat.deletions if staged_stat is not None else None
        unstaged_additions = unstaged_stat.additions if unstaged_stat is not None else None
        unstaged_deletions = unstaged_stat.deletions if unstaged_stat is not None else None
        risk_flags = self._risk_flags(
            change,
            change_type,
            sensitive=sensitive,
            binary=binary,
            staged_additions=staged_additions,
            staged_deletions=staged_deletions,
            unstaged_additions=unstaged_additions,
            unstaged_deletions=unstaged_deletions,
            hash_state=hash_state,
        )
        return WorkspaceChangeFile(
            path=change.path,
            change_type=change_type,
            staged=change.index_status not in {".", "?"},
            unstaged=change.untracked or change.worktree_status not in {".", "?"},
            sensitive=sensitive,
            conflicted=change.conflicted,
            head_blob_oid=None if sensitive else change.head_blob_oid,
            index_blob_oid=None if sensitive else change.index_blob_oid,
            worktree_sha256=worktree_sha256,
            hash_state=hash_state,
            staged_additions=staged_additions,
            staged_deletions=staged_deletions,
            unstaged_additions=unstaged_additions,
            unstaged_deletions=unstaged_deletions,
            binary=binary,
            risk_flags=risk_flags,
        )

    @staticmethod
    def _change_type(change: WorkspaceGitChange) -> WorkspaceChangeKind:
        """把 porcelain v2 状态转换成稳定的审查类别。"""
        statuses = change.index_status + change.worktree_status
        if change.conflicted:
            return "conflicted"
        if change.untracked and change.index_status == "D":
            return "replaced"
        if change.untracked:
            return "untracked"
        if "D" in statuses:
            return "deleted"
        if "A" in statuses:
            return "added"
        if "T" in statuses:
            return "type_changed"
        return "modified"

    @classmethod
    def _risk_flags(
        cls,
        change: WorkspaceGitChange,
        change_type: WorkspaceChangeKind,
        *,
        sensitive: bool,
        binary: bool,
        staged_additions: int | None,
        staged_deletions: int | None,
        unstaged_additions: int | None,
        unstaged_deletions: int | None,
        hash_state: WorkspaceChangeHashState,
    ) -> tuple[WorkspaceChangeRisk, ...]:
        """只根据文件路径、Git 状态、模式和统计信息标记风险，不推断代码意图。"""
        flags: set[WorkspaceChangeRisk] = set()
        if sensitive:
            flags.add("sensitive_path")
        if change.conflicted:
            flags.add("merge_conflict")
        if change_type in {"deleted", "replaced"}:
            flags.add("deleted_file")
        if change.untracked:
            flags.add("untracked_file")

        modes = {
            mode
            for mode in (
                change.head_mode,
                change.index_mode,
                change.worktree_mode,
            )
            if mode is not None
        }
        if len(modes) > 1:
            flags.add("file_mode_change")
        if "120000" in modes:
            flags.add("symlink")
        if "100755" in modes:
            flags.add("executable_file")

        normalized = change.path.replace("\\", "/").casefold()
        filename = normalized.rsplit("/", 1)[-1]
        if any(normalized.startswith(directory) for directory in cls._AUTOMATION_DIRECTORIES):
            flags.add("automation_config")
        if filename in cls._AUTOMATION_FILENAMES:
            flags.add("automation_config")
        if filename in cls._DEPENDENCY_FILENAMES:
            flags.add("dependency_manifest")
        if (
            filename.startswith("dockerfile")
            or normalized.startswith(("deploy/", "deployment/", "k8s/", "helm/"))
            or filename.endswith((".tf", ".tfvars"))
        ):
            flags.add("build_or_deploy_config")

        line_count = sum(
            value or 0
            for value in (
                staged_additions,
                staged_deletions,
                unstaged_additions,
                unstaged_deletions,
            )
        )
        if not binary and line_count >= cls._HIGH_RISK_LINE_COUNT:
            flags.add("large_change")
        if hash_state == "too_large":
            flags.add("file_too_large_to_hash")
        elif hash_state == "unreadable":
            flags.add("unreadable_worktree_file")
        return tuple(sorted(flags))

