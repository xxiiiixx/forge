"""已授权工作区登记与路径边界工具。"""

from forge.workspaces.file_access import (
    WorkspaceFileDecodeError,
    WorkspaceFileReader,
    WorkspaceFileTooLargeError,
    WorkspaceSpecialFileError,
)
from forge.workspaces.registry import (
    Workspace,
    WorkspaceConflictError,
    WorkspaceError,
    WorkspaceFileNotFoundError,
    WorkspaceNotFoundError,
    WorkspacePathError,
    WorkspacePathResolver,
    WorkspaceRegistrationError,
    WorkspaceRegistry,
    WorkspaceRootUnavailableError,
    WorkspaceSecureOpenUnavailableError,
)

__all__ = [
    "Workspace",
    "WorkspaceConflictError",
    "WorkspaceError",
    "WorkspaceFileDecodeError",
    "WorkspaceFileNotFoundError",
    "WorkspaceFileReader",
    "WorkspaceFileTooLargeError",
    "WorkspaceNotFoundError",
    "WorkspacePathError",
    "WorkspacePathResolver",
    "WorkspaceRegistrationError",
    "WorkspaceRegistry",
    "WorkspaceRootUnavailableError",
    "WorkspaceSecureOpenUnavailableError",
    "WorkspaceSpecialFileError",
]
