"""已授权工作区登记与路径边界工具。"""

from forge.workspaces.registry import (
    Workspace,
    WorkspaceConflictError,
    WorkspaceError,
    WorkspaceNotFoundError,
    WorkspacePathError,
    WorkspacePathResolver,
    WorkspaceRegistrationError,
    WorkspaceRegistry,
    WorkspaceRootUnavailableError,
)

__all__ = [
    "Workspace",
    "WorkspaceConflictError",
    "WorkspaceError",
    "WorkspaceNotFoundError",
    "WorkspacePathError",
    "WorkspacePathResolver",
    "WorkspaceRegistrationError",
    "WorkspaceRegistry",
    "WorkspaceRootUnavailableError",
]
