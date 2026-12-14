"""已授权工作区登记与路径边界工具。"""

from forge.workspaces.file_access import (
    WorkspaceFileDecodeError,
    WorkspaceFileReader,
    WorkspaceFileTooLargeError,
    WorkspaceSpecialFileError,
)
from forge.workspaces.tools import (
    WORKSPACE_READ_FILE,
    WORKSPACE_READ_FILE_DEFINITION,
    create_workspace_read_handlers,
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
    "WORKSPACE_READ_FILE",
    "WORKSPACE_READ_FILE_DEFINITION",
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
    "create_workspace_read_handlers",
]
