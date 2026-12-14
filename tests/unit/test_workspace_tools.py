"""工作区只读工具与 ToolDispatcher 的集成测试。"""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from forge.models import RunBudget, RunState, RunStatus, ToolCall
from forge.runtime import StopController
from forge.tools import ToolDispatcher, ToolRegistry
from forge.workspaces import (
    WORKSPACE_READ_FILE,
    WORKSPACE_READ_FILE_DEFINITION,
    WORKSPACE_SEARCH,
    WORKSPACE_SEARCH_DEFINITION,
    WORKSPACE_WRITE_FILE,
    WORKSPACE_WRITE_FILE_DEFINITION,
    WorkspaceCodeSearcher,
    WorkspaceFileReader,
    WorkspaceFileWriter,
    WorkspaceRegistry,
    create_workspace_read_handlers,
    create_workspace_search_handlers,
    create_workspace_write_handlers,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def make_running_state() -> RunState:
    """创建可调度工具的运行状态。"""
    return RunState(
        session_id=uuid4(),
        status=RunStatus.RUNNING,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=5,
            max_concurrent_tools=2,
            max_tool_output_bytes=4096,
        ),
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
    )


def make_dispatcher(reader: WorkspaceFileReader, *, allow: bool = True):
    """将工作区读取器装配进真实 ToolDispatcher。"""
    registry = ToolRegistry((WORKSPACE_READ_FILE_DEFINITION,))
    dispatcher = ToolDispatcher(
        registry,
        create_workspace_read_handlers(reader),
        authorizer=lambda state, tool, call: allow,
        stop_controller=StopController(clock=lambda: NOW),
    )
    return dispatcher


def make_search_dispatcher(searcher: WorkspaceCodeSearcher, *, allow: bool = True):
    """将工作区搜索器装配进真实 ToolDispatcher。"""
    registry = ToolRegistry((WORKSPACE_SEARCH_DEFINITION,))
    return ToolDispatcher(
        registry,
        create_workspace_search_handlers(searcher),
        authorizer=lambda state, tool, call: allow,
        stop_controller=StopController(clock=lambda: NOW),
    )


def make_write_dispatcher(writer: WorkspaceFileWriter, *, allow: bool = True):
    """将工作区写入器装配进真实 ToolDispatcher。"""
    registry = ToolRegistry((WORKSPACE_WRITE_FILE_DEFINITION,))
    return ToolDispatcher(
        registry,
        create_workspace_write_handlers(writer),
        authorizer=lambda state, tool, call: allow,
        stop_controller=StopController(clock=lambda: NOW),
    )


@pytest.mark.asyncio
async def test_workspace_search_is_exposed_through_tool_dispatcher(tmp_path) -> None:
    root = tmp_path / "project"
    src = root / "src"
    src.mkdir(parents=True)
    (src / "main.py").write_text("print('Forge')\n", encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root, name="project")
    searcher = WorkspaceCodeSearcher(workspace_registry)
    dispatcher = make_search_dispatcher(searcher)
    call = ToolCall(
        name=WORKSPACE_SEARCH,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "query": "forge",
        },
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is None
    payload = json.loads(result.content)
    assert payload["matches"][0]["path"] == "src/main.py"
    assert payload["matches"][0]["line_number"] == 1
    definition = dispatcher.registry.get(WORKSPACE_SEARCH)
    assert definition.read_only is True
    assert definition.replay_safe is True
    assert WORKSPACE_SEARCH in {
        schema["name"] for schema in dispatcher.registry.schemas()
    }


@pytest.mark.asyncio
async def test_workspace_search_obeys_dispatcher_authorization(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "source.py").write_text("needle", encoding="utf-8")
    registry = WorkspaceRegistry()
    workspace = registry.register(root)
    dispatcher = make_search_dispatcher(WorkspaceCodeSearcher(registry), allow=False)
    call = ToolCall(
        name=WORKSPACE_SEARCH,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "query": "needle",
        },
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is not None
    assert result.error.code == "permission_denied"


@pytest.mark.asyncio
async def test_workspace_search_rejects_invalid_workspace_id(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    registry = WorkspaceRegistry()
    dispatcher = make_search_dispatcher(WorkspaceCodeSearcher(registry))
    call = ToolCall(
        name=WORKSPACE_SEARCH,
        arguments={"workspace_id": "not-a-uuid", "query": "needle"},
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is not None
    assert result.error.code == "invalid_tool_arguments"


def test_workspace_search_handler_factory_requires_secure_searcher() -> None:
    with pytest.raises(TypeError):
        create_workspace_search_handlers(object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_workspace_read_file_is_exposed_and_reads_only_registered_workspace(
    tmp_path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("# Forge\\n安全读取", encoding="utf-8")
    workspace_registry = WorkspaceRegistry()
    workspace = workspace_registry.register(root, name="project")
    reader = WorkspaceFileReader(workspace_registry)

    dispatcher = make_dispatcher(reader)
    call = ToolCall(
        name=WORKSPACE_READ_FILE,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "README.md",
        },
    )
    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is None
    assert result.content == "# Forge\\n安全读取"
    definition = dispatcher.registry.get(WORKSPACE_READ_FILE)
    assert definition.read_only is True
    assert definition.replay_safe is True
    assert WORKSPACE_READ_FILE in {
        schema["name"] for schema in dispatcher.registry.schemas()
    }


@pytest.mark.asyncio
async def test_workspace_read_file_obeys_dispatcher_authorization(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "secret.txt").write_text("secret", encoding="utf-8")
    registry = WorkspaceRegistry()
    workspace = registry.register(root)
    dispatcher = make_dispatcher(WorkspaceFileReader(registry), allow=False)
    call = ToolCall(
        name=WORKSPACE_READ_FILE,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "secret.txt",
        },
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is not None
    assert result.error.code == "permission_denied"


@pytest.mark.asyncio
async def test_workspace_read_file_rejects_path_escape_and_invalid_workspace_id(
    tmp_path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    registry = WorkspaceRegistry()
    workspace = registry.register(root)
    dispatcher = make_dispatcher(WorkspaceFileReader(registry))

    escape_call = ToolCall(
        name=WORKSPACE_READ_FILE,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "../outside.txt",
        },
    )
    invalid_id_call = ToolCall(
        name=WORKSPACE_READ_FILE,
        arguments={"workspace_id": "not-a-uuid", "path": "README.md"},
    )

    escape_result, = await dispatcher.dispatch(make_running_state(), (escape_call,))
    invalid_result, = await dispatcher.dispatch(make_running_state(), (invalid_id_call,))

    assert escape_result.error is not None
    assert escape_result.error.code == "tool_execution_failed"
    assert invalid_result.error is not None
    assert invalid_result.error.code == "invalid_tool_arguments"


def test_workspace_read_handler_factory_requires_secure_reader() -> None:
    with pytest.raises(TypeError):
        create_workspace_read_handlers(object())  # type: ignore[arg-type]

@pytest.mark.asyncio
async def test_workspace_write_file_is_exposed_as_side_effecting_tool(tmp_path) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    registry = WorkspaceRegistry()
    workspace = registry.register(root, name="writer")
    writer = WorkspaceFileWriter(registry)
    dispatcher = make_write_dispatcher(writer)
    call = ToolCall(
        name=WORKSPACE_WRITE_FILE,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "src/main.py",
            "content": "print('Forge')\n",
        },
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is None
    payload = json.loads(result.content)
    assert payload["path"] == "src/main.py"
    assert payload["created"] is True
    assert (root / "src" / "main.py").read_text(encoding="utf-8") == "print('Forge')\n"
    definition = dispatcher.registry.get(WORKSPACE_WRITE_FILE)
    assert definition.read_only is False
    assert definition.replay_safe is False


@pytest.mark.asyncio
async def test_workspace_write_file_obeys_dispatcher_authorization(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    registry = WorkspaceRegistry()
    workspace = registry.register(root)
    dispatcher = make_write_dispatcher(WorkspaceFileWriter(registry), allow=False)
    call = ToolCall(
        name=WORKSPACE_WRITE_FILE,
        arguments={
            "workspace_id": str(workspace.workspace_id),
            "path": "blocked.py",
            "content": "must not write",
        },
    )

    result, = await dispatcher.dispatch(make_running_state(), (call,))

    assert result.error is not None
    assert result.error.code == "permission_denied"
    assert not (root / "blocked.py").exists()


def test_workspace_write_handler_factory_requires_secure_writer() -> None:
    with pytest.raises(TypeError):
        create_workspace_write_handlers(object())  # type: ignore[arg-type]

