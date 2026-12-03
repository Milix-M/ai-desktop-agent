from unittest.mock import AsyncMock

from httpx import ASGITransport

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.decision.eval import build_verify_cases, load_task_records
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    RecoveryPlan,
    RecoveryStrategy,
    VerificationResult,
)
from ai_desktop_agent.agent.state import AgentState
from ai_desktop_agent.server import app as server
from ai_desktop_agent.server import backend_runtime
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskStore
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from tests.http import AuthenticatedClient
from tests.support.recovery_execution import recovering


def decision(kind, params=None):
    return ActionDecision(Action(kind, params), "observe report", 1, "visible report")


async def test_rejected_then_accepted_completion_preserves_attempts_and_model_context(
    tmp_path, monkeypatch
):
    criterion = "保存先にレポートがある"
    llm = MockLLMProvider(
        recover_result=RecoveryPlan(RecoveryStrategy.ALTERNATIVE_APPROACH, [], "画面を再確認", True)
    )
    complete = decision(ActionType.SUBTASK_COMPLETE)
    llm.decide_next_action = AsyncMock(
        side_effect=[decision(ActionType.MOUSE_MOVE, {"x": 20, "y": 30}), complete, complete]
    )
    llm.verify_result = AsyncMock(
        side_effect=[
            VerificationResult(False, "未確認", "一覧を更新中"),
            VerificationResult(True, "確認した", "一覧に表示"),
        ]
    )
    store = TaskStore(tmp_path)
    session = TaskSession(llm=llm, display=FakeDisplayBackend(), store=store, decision=None)
    assert await session.run(criterion)
    assert llm.decide_next_action.await_count == 3
    for call in llm.verify_result.await_args_list:
        assert call.kwargs["expected_outcome"] == criterion
        assert call.kwargs["screenshot"].image_bytes
    rows = load_task_records(tmp_path / "tasks")
    cases = build_verify_cases(rows)
    assert [(c.expected_outcome, c.label, c.weak) for c in cases] == [
        (criterion, False, True),
        (criterion, True, True),
    ]
    reviewed = build_verify_cases(rows, {cases[0].id: {"label": True}})
    assert reviewed[0].label and not reviewed[0].weak
    monkeypatch.setattr(backend_runtime, "store", TaskStore(tmp_path))
    async with AuthenticatedClient(
        transport=ASGITransport(app=server.app), base_url="http://test"
    ) as client:
        response = await client.get(f"/tasks/{session.id}")
    assert response.status_code == 200
    declarations = [a for a in response.json()["actions"] if a["action_type"] == "subtask_complete"]
    assert [(a["expected_outcome"], a["verification_success"]) for a in declarations] == [
        (criterion, False),
        (criterion, True),
    ]


async def test_replan_starts_new_step_without_crediting_actions_from_the_replaced_plan():
    plan = RecoveryPlan(RecoveryStrategy.REPLAN_SUBTASK, [], "choose a new target", True)
    session = recovering(plan)
    try:
        await session._recover_phase()
        session.llm.decide_next_action = AsyncMock(
            side_effect=[
                decision(ActionType.SUBTASK_COMPLETE),
                decision(ActionType.MOUSE_MOVE, {"x": 20, "y": 30}),
            ]
        )
        await session._execute_phase()
        assert session.display.mouse_moves == [(20, 30)]
        assert session.loop.state == AgentState.VERIFYING
    finally:
        await session.aclose()


async def test_failed_recovery_note_reports_its_own_error_to_the_next_planner():
    session = recovering(
        RecoveryPlan(
            RecoveryStrategy.ALTERNATIVE_APPROACH,
            [Action(ActionType.NOTE_READ, {"title": "missing"})],
            "review notes",
            True,
        )
    )
    try:
        await session._recover_phase()
        failed = session.loop.context.action_history[-1]
        assert not failed.success and failed.error_message
        session.llm.recover_from_error = AsyncMock(
            return_value=RecoveryPlan(RecoveryStrategy.GIVE_UP, [], "cannot find note", False)
        )
        await session._recover_phase()
        observed = session.llm.recover_from_error.await_args.args[0]
        assert observed.error_message == failed.error_message
        assert failed.error_message in session.snapshot().error_message
    finally:
        await session.aclose()
