"""Build the persisted task record from a session snapshot."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from ai_desktop_agent.agent.state import AgentState
from ai_desktop_agent.server.store import StoredAction, TaskRecord

if TYPE_CHECKING:
    from ai_desktop_agent.server.session import TaskSession


def make_task_record(session: TaskSession, success: bool | None = None) -> TaskRecord:
    """現在のコンテキストを永続化用レコードに変換する。"""
    ctx = session.loop.context
    goal = ctx.goal
    if success is None and session.loop.is_done:
        success = session.loop.state == AgentState.COMPLETED
    record = TaskRecord(
        id=session.id,
        instruction=session._instruction,
        state=session.loop.state.value,
        success=success,
        result=list(session._outputs) if success else [],
        prompt_tokens=int(getattr(session.llm, "total_prompt_tokens", 0) or 0),
        completion_tokens=int(getattr(session.llm, "total_completion_tokens", 0) or 0),
        llm_calls=int(getattr(session.llm, "call_count", 0) or 0),
        decision_calls=int(getattr(session, "decision_calls", 0) or 0),
        decision_escalations=int(getattr(session, "decision_escalations", 0) or 0),
        execution_limits=session._budget.limits.to_dict(),
        execution_usage=session._budget.snapshot(),
        stop_reason=session._budget.stop_reason
        or ("storage_error" if session._storage_error else None)
        or (session._failure[0] if session._failure else None),
        error_message=session._budget.error_message
        or session._storage_error
        or (session._failure[1] if session._failure else ""),
        actions=[
            StoredAction(
                action_type=r.action.action_type.value,
                params=copy.deepcopy(r.action.params or {}),
                description=r.action.description,
                success=r.success,
                error_message=r.error_message,
                duration_ms=r.duration_ms,
                at=r.at,
                reasoning=r.reasoning,
                confidence=r.confidence,
                subtask_description=r.subtask_description,
                expected_outcome=r.expected_outcome,
                verification_success=r.verification_success,
            )
            for r in ctx.action_history
        ],
        subtasks=[
            {
                "id": s.id,
                "description": s.description,
                "expected_outcome": s.expected_outcome,
            }
            for s in ctx.subtasks
        ],
        current_subtask_index=ctx.current_subtask_index,
        vm_id=session.vm_id,
        goal=(
            {
                "description": goal.description,
                "intent": goal.intent,
                "target_application": goal.target_application,
                "constraints": list(goal.constraints),
                "notes": dict(goal.notebook.entries),
                "completed_steps": list(goal.completed_steps),
            }
            if goal
            else {}
        ),
        created_at=session._created_at,
        revision=session.loop.transition_count,
        session_order=session.session_order,
        request_digest=session.request_digest,
        request_fingerprint=session.request_fingerprint,
    )
    return record
