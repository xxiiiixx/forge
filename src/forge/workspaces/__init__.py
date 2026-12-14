"""已授权工作区登记与路径边界工具。"""

from forge.workspaces.file_access import (
    WorkspaceCodeSearcher,
    WorkspaceFileDecodeError,
    WorkspaceFileReader,
    WorkspaceFileTooLargeError,
    WorkspaceSearchMatch,
    WorkspaceSearchResult,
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
from forge.workspaces.tools import (
    WORKSPACE_READ_FILE,
    WORKSPACE_READ_FILE_DEFINITION,
    WORKSPACE_SEARCH,
    WORKSPACE_SEARCH_DEFINITION,
    create_workspace_read_handlers,
    create_workspace_search_handlers,
)

__all__ = [
    "WORKSPACE_READ_FILE",
    "WORKSPACE_READ_FILE_DEFINITION",
    "WORKSPACE_SEARCH",
    "WORKSPACE_SEARCH_DEFINITION",
    "WorkspaceCodeSearcher",
    "WorkspaceSearchMatch",
    "WorkspaceSearchResult",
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
    "create_workspace_search_handlers",
]
