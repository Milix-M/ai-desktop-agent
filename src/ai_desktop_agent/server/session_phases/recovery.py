"""Recover or replan after an unsuccessful action."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from ai_desktop_agent.actions.primitives import (
    CUA_ACTIONS,
    Action,
    ActionType,
)
from ai_desktop_agent.agent.budget import TaskLimitError
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    ErrorContext,
    RecoveryPlan,
    RecoveryStrategy,
)
from ai_desktop_agent.agent.state import Goal
from ai_desktop_agent.server.navigation_guard import is_back, swipe_direction
from ai_desktop_agent.server.session_phases import action_policy

if TYPE_CHECKING:
    from ai_desktop_agent.server.session import TaskSession

logger = logging.getLogger(__name__)


class TaskRecovery:
    def __init__(self, session: TaskSession):
        self.session = session

    async def run(self) -> None:
        """RECOVERING フェーズ: エラーからの回復。"""
        session = self.session
        subtask = session.loop.context.current_subtask
        if subtask is None:
            await session._fail("invalid_state", "実行対象のサブタスクがありません")
            return

        # 最後の失敗アクションを取得
        last_error = session._pending_error
        if last_error is None and session.loop.context.action_history:
            record = session.loop.context.action_history[-1]
            if not record.success:
                last_error = ErrorContext(record.action, record.error_message, 0)
        if last_error is None:
            session.loop.recover_retry()
            return
        retry_key = f"{subtask.id}:{last_error.action.action_type.value}"
        retries = session.loop.context.retry_counts.get(retry_key, 0)
        if retries >= subtask.max_retries:
            await session._fail(
                "retry_limit",
                f"再試行の上限に到達しました: {subtask.description}。{last_error.error_message}",
            )
            return
        session.loop.context.retry_counts[retry_key] = retries + 1
        last_error.retry_count = retries

        # 決定モデルを試す（処理順4番目の回復方針決定）。確信度不足・失敗時はLLMに退避。
        plan: RecoveryPlan | None = None
        if session.decision is not None:
            try:
                history_text = "\n".join(
                    f"{r.action.action_type.value} {r.action.params} "
                    f"{'OK' if r.success else 'NG:' + (r.error_message or '')}"
                    for r in session.loop.context.action_history[-10:]
                )
                session.decision_calls += 1
                judged = await session.decision.choose_recovery(
                    error_message=last_error.error_message,
                    subtask_description=subtask.description,
                    history_text=history_text,
                    retry_count=last_error.retry_count,
                )
                session._budget.check()
                if not judged.escalate:
                    logger.info(
                        "回復方針を決定モデルで選択: %s prob=%.2f",
                        judged.strategy,
                        judged.prob,
                    )
                    plan = RecoveryPlan(
                        strategy=RecoveryStrategy(judged.strategy),
                        actions=[],
                        reasoning=judged.reasoning,
                        recoverable=judged.recoverable,
                    )
                else:
                    session.decision_escalations += 1
                    logger.info(
                        "回復方針の確信度が不足 (prob=%.2f) のためLLMに退避します",
                        judged.prob,
                    )
            except TaskLimitError:
                raise
            except Exception:
                session.decision_escalations += 1
                logger.exception("回復方針の決定モデル判定に失敗、LLMに退避します")
        if plan is None:
            plan = await session.llm.recover_from_error(
                last_error,
                session.loop.context.action_history,
                subtask,
                platform=session._platform(),
            )

        session._budget.check()
        if not plan.recoverable or plan.strategy == RecoveryStrategy.GIVE_UP:
            await session._fail(
                "recovery_failed",
                f"回復を断念しました: {last_error.error_message}\n回復方針: {plan.reasoning}",
            )
            return

        if plan.strategy == RecoveryStrategy.REPLAN_SUBTASK and session._replan_count >= 3:
            await session._fail("replan_limit", "再計画の上限に到達しました")
            return

        # Preserve the chosen strategy for the next screenshot-based decision.
        session._pending_error = ErrorContext(
            action=last_error.action,
            error_message=f"{last_error.error_message}\n回復方針: {plan.reasoning}",
            retry_count=retries + 1,
        )
        if not await self.execute_recovery_actions(plan, retries):
            return
        if plan.strategy == RecoveryStrategy.REPLAN_SUBTASK:
            session._replan_count += 1
            session.loop.recover_replan()
            await session._emit_state_change()
            ctx = session.loop.context
            completed = ctx.subtasks[: ctx.current_subtask_index]
            remaining = ctx.subtasks[ctx.current_subtask_index :]
            goal = replace(
                ctx.goal or Goal(description=session._instruction),
                constraints=[
                    *(ctx.goal.constraints if ctx.goal else []),
                    "完了済み（やり直し不要）: " + "; ".join(s.description for s in completed),
                    "残りの作業を再計画する: " + "; ".join(s.description for s in remaining),
                    f"回復方針: {plan.reasoning}",
                ],
            )
            decomposition = await session.llm.decompose_task(
                goal, len(completed), platform=session._platform()
            )
            session._budget.check()
            if not decomposition.subtasks:
                await session._fail(
                    "replanning_failed", f"再計画に失敗しました: {decomposition.reasoning}"
                )
                return
            subtasks = []
            used_ids = {subtask.id for subtask in completed}
            for i, subtask in enumerate(decomposition.subtasks):
                identifier = f"replan_{session._replan_count}_{i}"
                while identifier in used_ids:
                    identifier += "_"
                used_ids.add(identifier)
                subtasks.append(replace(subtask, id=identifier))
            session.loop.plan_ready([*completed, *subtasks], completed_count=len(completed))
            await session._emit_state_change()
            return

        session.loop.recover_retry()
        await session._emit_state_change()

    async def execute_recovery_actions(self, plan: RecoveryPlan, retries: int) -> bool:
        session = self.session
        actions = plan.actions
        if not actions and plan.strategy == RecoveryStrategy.WAIT_AND_RETRY:
            actions = [Action(ActionType.WAIT, {"seconds": action_policy.STUCK_WAIT_SECONDS})]
        for action in actions:
            if len(session.loop.context.action_history) >= action_policy.MAX_ACTIONS_PER_TASK:
                await session._fail("action_limit", "アクション上限に到達しました")
                return False
            # Restart permission and completion verification also apply to recovery actions.
            if action.action_type == ActionType.VM_RESTART:
                session.loop.recover_retry()
                await session.execution.execute_vm_restart(
                    ActionDecision(action, "", 1.0, plan.reasoning)
                )
                return False
            if action.action_type in (
                ActionType.REGION_SELECT,
                ActionType.SUBTASK_COMPLETE,
                *CUA_ACTIONS,
            ):
                break
            guard = session._navigation_guard
            subtask = session.loop.context.current_subtask
            screen = None
            if subtask and (
                guard.anchor is not None
                or guard.swipes
                or is_back(action)
                or swipe_direction(action)
            ):
                screen = await session._capture_screenshot()
                hint = guard.observe(subtask.id, screen)
                if guard.blocks(action):
                    session._pending_error = ErrorContext(action, hint, retries + 1)
                    break
            success = await session.execution.execute_recorded_action(action, plan.reasoning)
            if success and screen is not None:
                guard.record(subtask.id, screen, action)
            await session._emit_action(action, success)
            if not success:
                failed = session.loop.context.action_history[-1]
                session._pending_error = ErrorContext(
                    failed.action, failed.error_message, retries + 1
                )
                await session._emit_state_change()
                return False
        return True
