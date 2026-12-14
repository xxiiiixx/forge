"""工作区工具审批请求、一次性决策和事务一致性测试。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from forge.events import (
    RunStartedData,
    RuntimeEventType,
    ToolApprovalOutcome,
    ToolApprovalRequiredData,
    ToolApprovalResolvedData,
    ToolCallStartedData,
)
from forge.models import (
    Message,
    MessageRole,
    PermissionRequestBinding,
    RunBudget,
    RunState,
    RunStatus,
    ToolCall,
)
from forge.persistence import (
    RuntimeEventDraft,
    SQLiteEventStore,
    SQLiteRuntimeStore,
    StoredToolApproval,
    ToolApprovalConflictError,
    ToolApprovalDraft,
    ToolApprovalResolutionDraft,
    ToolApprovalStatus,
    ToolInvocationDraft,
)

CREATED = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
SESSION_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.fixture
def stores(tmp_path):
    """创建共享文件数据库，并在测试结束时关闭连接。"""
    event_store = SQLiteEventStore(tmp_path / "tool-approvals.db")
    runtime_store = SQLiteRuntimeStore(event_store)
    yield runtime_store, event_store
    event_store.close()


def make_state() -> RunState:
    """创建具有足够工具预算的 queued 运行。"""
    return RunState(
        session_id=SESSION_ID,
        budget=RunBudget(
            max_model_steps=5,
            max_runtime_seconds=60,
            max_tool_calls=10,
            max_concurrent_tools=2,
            max_tool_output_bytes=1024,
        ),
        created_at=CREATED,
        updated_at=CREATED,
    )


def prepare_invocation(runtime_store: SQLiteRuntimeStore):
    """持久化用户消息、assistant 工具调用和 prepared 执行记录。"""
    queued = make_state()
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    user_message = Message(
        role=MessageRole.USER,
        content="执行受保护操作",
        created_at=STARTED,
    )
    started_event = RuntimeEventDraft(
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.RUN_STARTED,
        data=RunStartedData(started_at=running.started_at),
        created_at=STARTED,
        state_revision=running.revision,
    )
    running, _, _ = runtime_store.commit_run_update(
        running,
        expected_revision=0,
        messages=(user_message,),
        events=(started_event,),
        expected_session_sequence=0,
    )
    call = ToolCall(
        name="workspace.write_file",
        arguments={"workspace_id": str(uuid4()), "path": "src/main.py", "content": "safe"},
    )
    assistant_message = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=(call,),
        created_at=STARTED + timedelta(seconds=1),
    )
    response_state = running.record_model_step(
        None,
        tool_call_count=1,
        at=STARTED + timedelta(seconds=1),
    )
    invocation = ToolInvocationDraft.from_call(
        call,
        assistant_message_id=assistant_message.id,
        call_index=0,
        replay_safe=False,
        created_at=STARTED + timedelta(seconds=1),
    )
    response_state, _, _ = runtime_store.commit_run_update(
        response_state,
        expected_revision=running.revision,
        messages=(assistant_message,),
        tool_invocations=(invocation,),
        expected_session_sequence=1,
    )
    return response_state, call, assistant_message, invocation


def make_binding(state: RunState, call: ToolCall, invocation: ToolInvocationDraft):
    """构造与原始调用参数摘要完全一致的审批指纹。"""
    return PermissionRequestBinding(
        run_id=state.run_id,
        tool_call_id=call.id,
        tool_name=call.name,
        arguments_sha256=invocation.arguments_sha256,
        workspace_id=UUID(call.arguments["workspace_id"]),
        policy_id=uuid4(),
        policy_version=1,
    )


def create_pending_approval(runtime_store: SQLiteRuntimeStore):
    """将 prepared 调用与 waiting 状态、审批事件和请求记录原子提交。"""
    state, call, assistant, invocation = prepare_invocation(runtime_store)
    binding = make_binding(state, call, invocation)
    draft = ToolApprovalDraft(
        binding=binding,
        created_at=STARTED + timedelta(seconds=2),
    )
    waiting = state.transition(
        RunStatus.WAITING_FOR_APPROVAL,
        at=STARTED + timedelta(seconds=2),
        pending_approval_ids=(call.id,),
    )
    event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_APPROVAL_REQUIRED,
        data=ToolApprovalRequiredData(
            tool_call_id=call.id,
            approval_id=draft.approval_id,
            name=call.name,
        ),
        created_at=STARTED + timedelta(seconds=2),
        state_revision=waiting.revision,
    )
    committed, _, events = runtime_store.commit_run_update(
        waiting,
        expected_revision=state.revision,
        events=(event,),
        tool_approvals=(draft,),
    )
    return committed, call, assistant, draft, events


def make_resolution(
    approval: ToolApprovalDraft,
    outcome: ToolApprovalOutcome,
    *,
    reviewer_id: str = "operator-1",
) -> ToolApprovalResolutionDraft:
    """创建一次审批决策记录。"""
    return ToolApprovalResolutionDraft(
        approval_id=approval.approval_id,
        outcome=outcome,
        reviewer_id=reviewer_id,
        resolved_at=STARTED + timedelta(seconds=3),
    )


def test_pending_approval_is_persisted_with_exact_call_binding(stores) -> None:
    runtime_store, event_store = stores

    state, call, assistant, draft, events = create_pending_approval(runtime_store)

    stored = runtime_store.get_tool_approval(draft.approval_id)

    assert isinstance(stored, StoredToolApproval)
    assert stored.status == ToolApprovalStatus.PENDING
    assert stored.binding == draft.binding
    assert stored.binding.tool_call_id == call.id
    assert stored.binding.run_id == state.run_id
    assert stored.created_at == draft.created_at
    assert stored.resolved_at is None
    assert stored.reviewer_id is None
    assert state.status == RunStatus.WAITING_FOR_APPROVAL
    assert state.pending_approvals == (call.id,)
    assert runtime_store.get_tool_approval_for_call(state.run_id, call.id) == stored
    assert runtime_store.list_tool_approvals(state.run_id) == (stored,)
    assert events[0].type == RuntimeEventType.TOOL_APPROVAL_REQUIRED
    assert events[0].data.approval_id == draft.approval_id
    assert event_store.latest_sequence(state.run_id) == 2
    invocation = runtime_store.get_tool_invocation(state.run_id, call.id)
    assert invocation is not None
    assert invocation.status.value == "prepared"
    assert runtime_store.get_message(assistant.id) is not None


@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [
        (ToolApprovalOutcome.APPROVED, ToolApprovalStatus.APPROVED),
        (ToolApprovalOutcome.REJECTED, ToolApprovalStatus.REJECTED),
    ],
)
def test_approval_decision_and_run_state_commit_atomically(
    stores,
    outcome: ToolApprovalOutcome,
    expected_status: ToolApprovalStatus,
) -> None:
    runtime_store, event_store = stores
    waiting, call, _, approval, _ = create_pending_approval(runtime_store)
    next_state = waiting.resolve_approval(call.id, at=STARTED + timedelta(seconds=3))
    resolution = make_resolution(approval, outcome)
    event = RuntimeEventDraft(
        run_id=waiting.run_id,
        session_id=waiting.session_id,
        type=RuntimeEventType.TOOL_APPROVAL_RESOLVED,
        data=ToolApprovalResolvedData(
            approval_id=approval.approval_id,
            tool_call_id=call.id,
            outcome=outcome,
            reviewer_id=resolution.reviewer_id,
            policy_id=approval.binding.policy_id,
            policy_version=approval.binding.policy_version,
        ),
        created_at=resolution.resolved_at,
        state_revision=next_state.revision,
    )

    committed, _, events = runtime_store.commit_run_update(
        next_state,
        expected_revision=waiting.revision,
        events=(event,),
        tool_approval_resolutions=(resolution,),
    )

    stored = runtime_store.get_tool_approval(approval.approval_id)
    assert stored is not None
    assert stored.status == expected_status
    assert stored.reviewer_id == "operator-1"
    assert stored.resolved_at == resolution.resolved_at
    assert committed.status == RunStatus.RUNNING
    assert committed.pending_approvals == ()
    assert events[0].type == RuntimeEventType.TOOL_APPROVAL_RESOLVED
    assert event_store.latest_sequence(waiting.run_id) == 3


def test_multiple_approval_requests_are_listed_in_creation_order(stores) -> None:
    runtime_store, _ = stores
    queued = make_state()
    runtime_store.create_run(queued)
    running = queued.transition(RunStatus.RUNNING, at=STARTED)
    user_message = Message(
        role=MessageRole.USER,
        content="执行两个受保护操作",
        created_at=STARTED,
    )
    started_event = RuntimeEventDraft(
        run_id=queued.run_id,
        session_id=queued.session_id,
        type=RuntimeEventType.RUN_STARTED,
        data=RunStartedData(started_at=running.started_at),
        created_at=STARTED,
        state_revision=running.revision,
    )
    running, _, _ = runtime_store.commit_run_update(
        running,
        expected_revision=0,
        messages=(user_message,),
        events=(started_event,),
        expected_session_sequence=0,
    )
    calls = (
        ToolCall(
            name="workspace.write_file",
            arguments={"workspace_id": str(uuid4()), "path": "src/one.py", "content": "one"},
        ),
        ToolCall(
            name="workspace.write_file",
            arguments={"workspace_id": str(uuid4()), "path": "src/two.py", "content": "two"},
        ),
    )
    assistant = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=calls,
        created_at=STARTED + timedelta(seconds=1),
    )
    response = running.record_model_step(
        None,
        tool_call_count=2,
        at=STARTED + timedelta(seconds=1),
    )
    invocations = tuple(
        ToolInvocationDraft.from_call(
            call,
            assistant_message_id=assistant.id,
            call_index=index,
            replay_safe=False,
            created_at=STARTED + timedelta(seconds=1),
        )
        for index, call in enumerate(calls)
    )
    response, _, _ = runtime_store.commit_run_update(
        response,
        expected_revision=running.revision,
        messages=(assistant,),
        tool_invocations=invocations,
        expected_session_sequence=1,
    )
    approval_drafts = tuple(
        ToolApprovalDraft(
            binding=make_binding(response, call, invocation),
            created_at=STARTED + timedelta(seconds=2 + index),
        )
        for index, (call, invocation) in enumerate(zip(calls, invocations, strict=True))
    )
    waiting = response.transition(
        RunStatus.WAITING_FOR_APPROVAL,
        at=STARTED + timedelta(seconds=4),
        pending_approval_ids=tuple(call.id for call in calls),
    )
    events = tuple(
        RuntimeEventDraft(
            run_id=response.run_id,
            session_id=response.session_id,
            type=RuntimeEventType.TOOL_APPROVAL_REQUIRED,
            data=ToolApprovalRequiredData(
                tool_call_id=call.id,
                approval_id=draft.approval_id,
                name=call.name,
            ),
            created_at=draft.created_at,
            state_revision=waiting.revision,
        )
        for call, draft in zip(calls, approval_drafts, strict=True)
    )

    runtime_store.commit_run_update(
        waiting,
        expected_revision=response.revision,
        events=events,
        tool_approvals=approval_drafts,
    )

    approvals = runtime_store.list_tool_approvals(response.run_id)
    assert [item.approval_id for item in approvals] == [
        draft.approval_id for draft in approval_drafts
    ]
    assert [item.binding.tool_call_id for item in approvals] == [call.id for call in calls]

def test_approval_binding_must_match_prepared_invocation(stores) -> None:
    runtime_store, _ = stores
    state, call, _, invocation = prepare_invocation(runtime_store)
    binding = make_binding(state, call, invocation).model_copy(
        update={"arguments_sha256": "0" * 64}
    )
    draft = ToolApprovalDraft(binding=binding)
    waiting = state.transition(
        RunStatus.WAITING_FOR_APPROVAL,
        at=STARTED + timedelta(seconds=2),
        pending_approval_ids=(call.id,),
    )
    event = RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_APPROVAL_REQUIRED,
        data=ToolApprovalRequiredData(
            tool_call_id=call.id,
            approval_id=draft.approval_id,
            name=call.name,
        ),
        created_at=STARTED + timedelta(seconds=2),
        state_revision=waiting.revision,
    )

    with pytest.raises(ToolApprovalConflictError, match="参数摘要不一致"):
        runtime_store.commit_run_update(
            waiting,
            expected_revision=state.revision,
            events=(event,),
            tool_approvals=(draft,),
        )

    assert runtime_store.get_run(state.run_id) == state
    assert runtime_store.get_tool_approval(draft.approval_id) is None
    assert runtime_store.list_tool_approvals(state.run_id) == ()


def test_pending_call_cannot_be_removed_without_persisting_a_decision(stores) -> None:
    runtime_store, _ = stores
    waiting, call, _, _, _ = create_pending_approval(runtime_store)
    resumed = waiting.resolve_approval(call.id, at=STARTED + timedelta(seconds=3))

    with pytest.raises(ToolApprovalConflictError, match="一一对应"):
        runtime_store.commit_run_update(
            resumed,
            expected_revision=waiting.revision,
        )

    assert runtime_store.get_run(waiting.run_id) == waiting


def test_waiting_state_cannot_add_call_without_approval_record(stores) -> None:
    runtime_store, _ = stores
    state, call, _, _ = prepare_invocation(runtime_store)
    waiting = state.transition(
        RunStatus.WAITING_FOR_APPROVAL,
        at=STARTED + timedelta(seconds=2),
        pending_approval_ids=(call.id,),
    )

    with pytest.raises(ToolApprovalConflictError, match="一一对应"):
        runtime_store.commit_run_update(
            waiting,
            expected_revision=state.revision,
        )

    assert runtime_store.get_run(state.run_id) == state
    assert runtime_store.list_tool_approvals(state.run_id) == ()


def test_approval_requires_matching_resolution_event(stores) -> None:
    runtime_store, _ = stores
    waiting, call, _, approval, _ = create_pending_approval(runtime_store)
    resumed = waiting.resolve_approval(call.id, at=STARTED + timedelta(seconds=3))
    resolution = make_resolution(approval, ToolApprovalOutcome.APPROVED)

    with pytest.raises(ToolApprovalConflictError, match="tool.approval_resolved"):
        runtime_store.commit_run_update(
            resumed,
            expected_revision=waiting.revision,
            tool_approval_resolutions=(resolution,),
        )

    stored = runtime_store.get_tool_approval(approval.approval_id)
    assert stored is not None
    assert stored.status == ToolApprovalStatus.PENDING
    assert runtime_store.get_run(waiting.run_id) == waiting


def test_approval_cannot_be_resolved_twice(stores) -> None:
    runtime_store, _ = stores
    waiting, call, _, approval, _ = create_pending_approval(runtime_store)
    resumed = waiting.resolve_approval(call.id, at=STARTED + timedelta(seconds=3))
    resolution = make_resolution(approval, ToolApprovalOutcome.APPROVED)
    event = RuntimeEventDraft(
        run_id=waiting.run_id,
        session_id=waiting.session_id,
        type=RuntimeEventType.TOOL_APPROVAL_RESOLVED,
        data=ToolApprovalResolvedData(
            approval_id=approval.approval_id,
            tool_call_id=call.id,
            outcome=resolution.outcome,
            reviewer_id=resolution.reviewer_id,
            policy_id=approval.binding.policy_id,
            policy_version=approval.binding.policy_version,
        ),
        created_at=resolution.resolved_at,
        state_revision=resumed.revision,
    )
    runtime_store.commit_run_update(
        resumed,
        expected_revision=waiting.revision,
        events=(event,),
        tool_approval_resolutions=(resolution,),
    )
    current = runtime_store.get_run(waiting.run_id)
    assert current is not None
    next_state = current.record_model_step(None, at=STARTED + timedelta(seconds=4))
    duplicate_event = event.model_copy(
        update={
            "event_id": uuid4(),
            "created_at": STARTED + timedelta(seconds=4),
            "state_revision": next_state.revision,
        }
    )

    with pytest.raises(ToolApprovalConflictError, match="已经处理"):
        runtime_store.commit_run_update(
            next_state,
            expected_revision=current.revision,
            events=(duplicate_event,),
            tool_approval_resolutions=(resolution,),
        )

    stored = runtime_store.get_tool_approval(approval.approval_id)
    assert stored is not None
    assert stored.status == ToolApprovalStatus.APPROVED
    assert runtime_store.get_run(waiting.run_id) == current


def test_approval_requests_survive_runtime_store_reopen(stores, tmp_path) -> None:
    runtime_store, event_store = stores
    state, _, _, draft, _ = create_pending_approval(runtime_store)
    database = tmp_path / "tool-approvals.db"
    event_store.close()

    reopened_event_store = SQLiteEventStore(database)
    reopened_runtime_store = SQLiteRuntimeStore(reopened_event_store)
    stored = reopened_runtime_store.get_tool_approval(draft.approval_id)

    assert stored is not None
    assert stored.status == ToolApprovalStatus.PENDING
    assert stored.binding == draft.binding
    assert reopened_runtime_store.get_run(state.run_id).status == RunStatus.WAITING_FOR_APPROVAL
    reopened_event_store.close()

def approval_resolution_event(
    state: RunState,
    call: ToolCall,
    approval: ToolApprovalDraft,
    resolution: ToolApprovalResolutionDraft,
) -> RuntimeEventDraft:
    """构造与审批决策和状态 revision 完全匹配的审计事件。"""
    return RuntimeEventDraft(
        run_id=state.run_id,
        session_id=state.session_id,
        type=RuntimeEventType.TOOL_APPROVAL_RESOLVED,
        data=ToolApprovalResolvedData(
            approval_id=approval.approval_id,
            tool_call_id=call.id,
            outcome=resolution.outcome,
            reviewer_id=resolution.reviewer_id,
            policy_id=approval.binding.policy_id,
            policy_version=approval.binding.policy_version,
        ),
        created_at=resolution.resolved_at,
        state_revision=state.revision,
    )


def test_started_boundary_requires_and_consumes_persisted_approval(stores) -> None:
    runtime_store, _ = stores
    waiting, call, _, approval, _ = create_pending_approval(runtime_store)
    resumed = waiting.resolve_approval(call.id, at=STARTED + timedelta(seconds=3))
    resolution = make_resolution(approval, ToolApprovalOutcome.APPROVED)
    resolved_event = approval_resolution_event(resumed, call, approval, resolution)
    running, _, _ = runtime_store.commit_run_update(
        resumed,
        expected_revision=waiting.revision,
        events=(resolved_event,),
        tool_approval_resolutions=(resolution,),
    )
    started_at = STARTED + timedelta(seconds=4)
    started = RuntimeEventDraft(
        run_id=running.run_id,
        session_id=running.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
        created_at=started_at,
        state_revision=running.revision,
    )

    with pytest.raises(ToolApprovalConflictError, match="必须提供审批凭据"):
        runtime_store.mark_tool_invocation_started(
            running.run_id,
            call.id,
            event=started,
            at=started_at,
        )

    invocation = runtime_store.mark_tool_invocation_started(
        running.run_id,
        call.id,
        event=started,
        at=started_at,
        approval_id=approval.approval_id,
        approval_binding=approval.binding,
    )
    stored_approval = runtime_store.get_tool_approval(approval.approval_id)

    assert invocation.status.value == "executing"
    assert stored_approval is not None
    assert stored_approval.status == ToolApprovalStatus.APPROVED
    assert stored_approval.consumed_at == started_at


def test_rejected_approval_cannot_cross_tool_execution_boundary(stores) -> None:
    runtime_store, _ = stores
    waiting, call, _, approval, _ = create_pending_approval(runtime_store)
    resolution = make_resolution(approval, ToolApprovalOutcome.REJECTED)
    resumed = waiting.resolve_approval(call.id, at=resolution.resolved_at)
    event = approval_resolution_event(resumed, call, approval, resolution)
    running, _, _ = runtime_store.commit_run_update(
        resumed,
        expected_revision=waiting.revision,
        events=(event,),
        tool_approval_resolutions=(resolution,),
    )
    started_at = resolution.resolved_at + timedelta(seconds=1)
    started = RuntimeEventDraft(
        run_id=running.run_id,
        session_id=running.session_id,
        type=RuntimeEventType.TOOL_CALL_STARTED,
        data=ToolCallStartedData(tool_call_id=call.id, name=call.name),
        created_at=started_at,
        state_revision=running.revision,
    )

    with pytest.raises(ToolApprovalConflictError, match="只有已批准"):
        runtime_store.mark_tool_invocation_started(
            running.run_id,
            call.id,
            event=started,
            at=started_at,
            approval_id=approval.approval_id,
            approval_binding=approval.binding,
        )

    invocation = runtime_store.get_tool_invocation(running.run_id, call.id)
    stored_approval = runtime_store.get_tool_approval(approval.approval_id)
    assert invocation is not None
    assert invocation.status.value == "prepared"
    assert stored_approval is not None
    assert stored_approval.status == ToolApprovalStatus.REJECTED
    assert stored_approval.consumed_at is None

