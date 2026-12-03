"""Execute and record a desktop action within the current task budget."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from ai_desktop_agent.actions.primitives import (
    CLICK_ACTIONS,
    CUA_ACTIONS,
    Action,
    ActionType,
)
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    ErrorContext,
)
from ai_desktop_agent.agent.state import AgentState
from ai_desktop_agent.server.navigation_guard import is_back, swipe_direction
from ai_desktop_agent.server.persistence import StorageError
from ai_desktop_agent.server.session_phases import action_policy
from ai_desktop_agent.vm.async_io import run_display_call, run_vm_call

if TYPE_CHECKING:
    from ai_desktop_agent.server.session import TaskSession

logger = logging.getLogger(__name__)


MAX_EMPTY_COMPLETE_REFUSALS = 2  # 操作なし完了宣言の却下回数


RESTART_SETTLE_SECONDS = 60.0  # VM再起動後の起動待ち秒数


SETTLE_TIMEOUT = 5.0  # 画面安定待ちの上限秒数


VISUAL_ACTIONS: frozenset = frozenset(
    {
        ActionType.ELEMENT_CLICK,
        ActionType.FOCUS_WINDOW,
        ActionType.WRITE_CELLS,
        ActionType.TABLE_FILL,
        ActionType.TABLE_TYPE,
        ActionType.LEFT_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.MIDDLE_CLICK,
        ActionType.DOUBLE_CLICK,
        ActionType.DRAG,
        ActionType.SCROLL,
        ActionType.TYPE,
        ActionType.KEY_PRESS,
        ActionType.KEY_COMBO,
        ActionType.KEY_HOLD,
    }
)


class ActionExecution:
    def __init__(self, session: TaskSession):
        self.session = session

    async def run(self) -> None:
        """EXECUTING フェーズ: LLMに次のアクションを決定させる。

        region_select の場合、拡大表示 → 再問い合わせ → 精密クリックの
        2段階ワークフローを実行する。低確信度クリックや同一座標の連続
        クリックは自動で拡大へ回して誤クリックを防ぐ。
        """
        session = self.session
        subtask = session.loop.context.current_subtask
        if subtask is None:
            await session._fail("invalid_state", "実行対象のサブタスクがありません")
            return

        # ステップ上限（トークン燃費対策）
        if len(session.loop.context.action_history) >= action_policy.MAX_ACTIONS_PER_TASK:
            logger.warning("アクション上限に到達したため中断します")
            await session._fail("action_limit", "アクション上限に到達しました")
            return

        # 現在の画面を取得（オーバーレイ付き）
        screenshot = await session._capture_screenshot()
        frame_hash = action_policy._image_hash(screenshot.content_bytes)
        if session._evidence_scope is not subtask:
            session._evidence_scope = subtask
            session._evidence_frames.clear()
        # Keep only images already exposed to the actor, scoped to this subtask.
        session._evidence_frames.pop(frame_hash, None)
        session._evidence_frames[frame_hash] = screenshot.image_bytes
        while (
            len(session._evidence_frames) > 12
            or sum(map(len, session._evidence_frames.values())) > 12_000_000
        ):
            del session._evidence_frames[next(iter(session._evidence_frames))]
        screen_unchanged = session.selection.is_screen_unchanged(screenshot)

        # LLM に判断させる（手抜き完了は最大2回まで却下して再問い合わせ）。
        # 回復フローからのエラー情報があれば引き継ぐ。
        # 前ターンから画面が無変化なら、その旨も伝える（低速VM対策）。
        error_ctx = session._pending_error
        session._pending_error = None
        if error_ctx is None and screen_unchanged:
            error_ctx = ErrorContext(
                action=session.loop.context.action_history[-1].action,
                error_message=(
                    "前回の操作後も画面に変化がありません。"
                    "アプリの起動には時間がかかる場合があります。"
                    "同じ操作の連打は避け、wait で待機するか、別の手段を試してください。"
                ),
                retry_count=0,
            )
        visit_key = (subtask.id, frame_hash)
        last_click = session._visited_clicks.get(visit_key)
        if error_ctx is None and last_click is not None and frame_hash != session._prev_turn_hash:
            error_ctx = ErrorContext(
                action=session.loop.context.action_history[last_click].action,
                error_message=(
                    "途中で別の画面を経て、以前クリックした画面と同じ表示に戻りました。"
                    "対象の完了条件や件数を確認し、変化を確認できなければ"
                    "同じ手順を繰り返す前に別の方法を検討してください。"
                ),
                retry_count=0,
            )
        guard = session._navigation_guard
        navigation_hint = guard.observe(subtask.id, screenshot)
        if navigation_hint:
            error_ctx = ErrorContext(
                action=session.loop.context.action_history[-1].action,
                error_message=" ".join(
                    filter(
                        None,
                        [
                            error_ctx.error_message if error_ctx else "",
                            navigation_hint,
                        ],
                    )
                ),
                retry_count=len(guard.attempts),
            )
        decision = await session.selection.decide_action(subtask, screenshot, error_ctx)
        session._prev_turn_hash = frame_hash
        for _ in range(MAX_EMPTY_COMPLETE_REFUSALS):
            if not session.selection.is_empty_complete(decision):
                break
            session._empty_complete_refusals[subtask.id] = (
                session._empty_complete_refusals.get(subtask.id, 0) + 1
            )
            logger.info(
                "操作なしの完了宣言を却下（%d回目）: %s",
                session._empty_complete_refusals[subtask.id],
                decision.reasoning,
            )
            error_ctx = ErrorContext(
                action=decision.action,
                error_message=(
                    "このサブタスクではまだ何も操作していません。"
                    "完了宣言の前に、画面を見て具体的な操作"
                    "（クリック・入力・キー操作・領域拡大）を1つ以上実行してください。"
                ),
                retry_count=session._empty_complete_refusals[subtask.id],
            )
            decision = await session.selection.decide_action(subtask, screenshot, error_ctx)

        await session._wait_if_paused()
        low_confidence = (
            decision.action.action_type in CLICK_ACTIONS
            and decision.confidence < action_policy.LOW_CONFIDENCE_THRESHOLD
        )
        if (
            decision.action.action_type == ActionType.REGION_SELECT
            or low_confidence
            or guard.needs_zoom(decision.action)
            or session.selection.is_repeat_click(decision.action)
        ):
            if session.executor.cua is not None:
                session.executor.cua.invalidate()
            original = decision
            region = (
                decision
                if decision.action.action_type == ActionType.REGION_SELECT
                else session.selection.region_around(decision.action.params, screenshot)
            )
            decision = await session.selection.handle_region_zoom(subtask, region)
            await session._wait_if_paused()
            if decision is None:
                session._pending_error = ErrorContext(
                    action=original.action,
                    error_message="拡大画像から操作位置を確認できませんでした。別の方法を試してください。",
                    retry_count=0,
                )
                session.loop.action_executed()
                session.loop.wait_complete()
                session.loop.verify_failed()
                await session._emit_error(session._pending_error.error_message)
                await session._emit_state_change()
                return
        else:
            # Zoom decisions are mapped and bounded against their own, newer raw frame.
            decision = session.selection.clamp_decision(decision, screenshot)

        if session.executor.cua is not None and decision.action.action_type not in CUA_ACTIONS:
            session.executor.cua.invalidate()

        # A zoom response can choose a session-only action too. Apply the same
        # restart permission and audit path after every decision source.
        if decision.action.action_type == ActionType.VM_RESTART:
            await self.execute_vm_restart(decision)
            return

        if guard.blocks(decision.action):
            logger.info(
                "進展のない操作を送信前に却下: %s (%s)",
                decision.action.action_type.value,
                navigation_hint,
            )
            guard.rejections += 1
            if guard.rejections >= 2:
                await session._fail(
                    "navigation_stalled", navigation_hint + " 別の操作を特定できませんでした。"
                )
                return
            session._pending_error = ErrorContext(
                action=decision.action,
                error_message="進展が確認できない操作を実行前に止めました。別の経路を選んでください。",
                retry_count=guard.rejections,
            )
            return

        # 同一アクションの足踏みは待機に置換する（低速VM対策）
        if screen_unchanged and session.selection.is_stuck_repeat(decision.action):
            logger.info(
                "同一操作の連続を検出、待機に置換します: %s", decision.action.action_type.value
            )
            decision = ActionDecision(
                action=Action(
                    action_type=ActionType.WAIT,
                    params={"seconds": action_policy.STUCK_WAIT_SECONDS},
                ),
                expected_effect="画面変化の待機",
                confidence=decision.confidence,
                reasoning="同一操作の連続検出による待機: " + decision.reasoning,
            )

        # 一時停止中は再開まで待つ（遷移エラーを防ぐ）
        await session._wait_if_paused()

        # アクション実行
        action = decision.action
        logger.info(
            "アクション実行: %s (confidence=%.2f)",
            action.action_type.value,
            decision.confidence,
        )
        # 検証用に実行直前の生画像を保持（オーバーレイの影響を除外）
        session._settled_click = None
        try:
            capture_raw = getattr(session.display, "capture_raw", None)
            session._last_before_raw = (
                await run_display_call(capture_raw)
                if action.action_type in action_policy.SCREEN_CLICK_ACTIONS
                and callable(capture_raw)
                else None
            )
        except Exception:
            session._last_before_raw = None
        # Observe each navigation attempt before allowing another physical input.
        repeats = (
            1
            if is_back(action) or swipe_direction(action) or guard.anchor is not None
            else decision.repeats
        )
        for index in range(
            min(
                repeats,
                action_policy.MAX_ACTIONS_PER_TASK - len(session.loop.context.action_history),
            )
        ):
            if index:
                await session._emit_action(action, True)
            success = await self.execute_recorded_action(
                action, decision.reasoning, decision.confidence
            )
            if not success or session.loop.state == AgentState.PAUSED:
                break

        if success:
            guard.record(subtask.id, screenshot, action)
        if success and action.action_type in CLICK_ACTIONS:
            session._visited_clicks[visit_key] = len(session.loop.context.action_history) - 1

        # 画面変化を待つ。視覚系アクション後は安定するまで待機し、
        # 低速VMでの早すぎる再観測（＝同じ操作の繰返し原因）を防ぐ。
        if action.action_type in VISUAL_ACTIONS:
            settled = await session.executor.wait_for_still(SETTLE_TIMEOUT)
            if action.action_type in action_policy.SCREEN_CLICK_ACTIONS:
                session._settled_click = settled
        elif action.action_type in action_policy.NONVISUAL_ACTIONS or action.action_type in (
            ActionType.WAIT,
            ActionType.MOUSE_MOVE,
        ):
            # 待機自体が待機・移動は画面を変えないため追加待機なし
            pass
        else:
            await asyncio.sleep(0.5)

        # 一時停止中は再開まで待つ（遷移エラーを防ぐ）
        await session._wait_if_paused()

        # 状態遷移。SUBTASK_COMPLETEもVERIFYINGで止める。
        # 達成の画像検証は_verify_phase（_verify_subtask_phase）に委ねる。
        # ここでverify_subtask_done()まで進めると検証が素通りになる。
        session.loop.action_executed()
        session.loop.wait_complete()

        await session._emit_action(action, success)
        await session._emit_state_change()

    async def execute_recorded_action(
        self, action: Action, reasoning: str, confidence: float = 1.0
    ) -> bool:
        session = self.session
        await session._wait_if_paused()
        if session._storage_error:
            raise StorageError(session._storage_error)
        session._budget.check()
        started = time.monotonic()
        note_error = ""
        try:
            if action.action_type in (ActionType.NOTE_SAVE, ActionType.NOTE_READ):
                notebook = session.loop.context.goal.notebook
                try:
                    if action.action_type == ActionType.NOTE_SAVE:
                        notebook.save(**action.params)
                    else:
                        notebook.recall(action.params["title"].strip())
                    success = True
                except ValueError as exc:
                    success, note_error = False, str(exc)
            elif action.action_type == ActionType.REQUEST_USER_INPUT:
                await session._request_user_input(action)
                success = True
            else:
                success = await session.executor.execute(action)
                if (
                    action.action_type in (ActionType.WRITE_CELLS, ActionType.TABLE_FILL)
                    and session.loop.context.goal
                ):
                    session.loop.context.goal.cell_readback = session.executor.cell_readback
        except asyncio.CancelledError:
            # Cancellation drains any display worker first; preserve a possibly partial action.
            session.loop.record_action(
                action,
                False,
                error="操作中に中断しました。一部が実行されている可能性があります",
                reasoning=reasoning,
                confidence=confidence,
                duration_ms=(time.monotonic() - started) * 1000,
            )
            raise
        session.loop.record_action(
            action,
            success,
            error=(note_error or session.executor.last_error) if not success else "",
            reasoning=reasoning,
            confidence=confidence,
            duration_ms=(time.monotonic() - started) * 1000,
        )
        return success

    async def execute_vm_restart(self, decision: ActionDecision) -> None:
        """VM_RESTART を処理する：許可制で再起動、後は回復フローへ。

        許可なし → 却下して回復フロー（別手段へ）。
        実行後 → 環境初期化として回復フローへ（新画面で再判断）。
        """
        session = self.session
        from ai_desktop_agent.server.vm_pool import VmPool

        await session._wait_if_paused()
        session._budget.check()
        action = decision.action
        reason = (action.params or {}).get("reason", "")

        if not session.allow_vm_restart:
            logger.info("VM再起動は許可されていないため却下: %s", reason)
            session.loop.record_action(
                action,
                False,
                "VM再起動は許可されていません",
                reasoning=decision.reasoning,
                confidence=decision.confidence,
            )
            session._pending_error = ErrorContext(
                action=action,
                error_message=(
                    "VM再起動はこのタスクでは許可されていません。"
                    "VMを作り直さずに別の方法で進めてください。"
                ),
                retry_count=0,
            )
            session.loop.action_executed()
            session.loop.wait_complete()
            session.loop.verify_failed()
            await session._emit_action(action, False)
            await session._emit_state_change()
            return

        started = time.monotonic()
        try:

            def restart():
                with VmPool() as pool:
                    return pool.restart_vm(session.vm_id or "vm")

            info = await run_vm_call(restart)
            logger.info("VM再起動を実行: %s (%s)", info.id, reason)
            await asyncio.sleep(RESTART_SETTLE_SECONDS)
            ok, error = True, ""
        except asyncio.CancelledError:
            session.loop.record_action(
                action,
                False,
                error="再起動の処理中に中断しました。環境の状態を確認してください",
                reasoning=decision.reasoning,
                confidence=decision.confidence,
                duration_ms=(time.monotonic() - started) * 1000,
            )
            raise
        except Exception as e:
            logger.exception("VM再起動に失敗")
            ok, error = False, f"VM再起動に失敗しました: {e}"

        await session._wait_if_paused()
        session.loop.record_action(
            action,
            ok,
            error,
            reasoning=decision.reasoning,
            confidence=decision.confidence,
            duration_ms=(time.monotonic() - started) * 1000,
        )
        if ok:
            session._pending_error = ErrorContext(
                action=action,
                error_message=(
                    "VMを再起動しました。ディスクの初期化は行っていません。"
                    "画面を確認し、保存済みの作業をやり直さずに続きから計画してください。"
                ),
                retry_count=0,
            )
        else:
            session._pending_error = ErrorContext(
                action=action,
                error_message=error,
                retry_count=0,
            )
        session.loop.action_executed()
        session.loop.wait_complete()
        session.loop.verify_failed()
        await session._emit_action(action, ok)
        await session._emit_state_change()
