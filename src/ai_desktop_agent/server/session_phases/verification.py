"""Verify subtask completion against observed results."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from ai_desktop_agent.actions.primitives import (
    CUA_ACTIONS,
    ActionType,
)
from ai_desktop_agent.agent.budget import TaskLimitError
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    ErrorContext,
    VerificationResult,
)
from ai_desktop_agent.agent.output import parse_task_output
from ai_desktop_agent.agent.state import AgentContext
from ai_desktop_agent.privacy import redact
from ai_desktop_agent.server.session_phases import action_policy
from ai_desktop_agent.vm.async_io import run_display_call

if TYPE_CHECKING:
    from ai_desktop_agent.server.session import TaskSession

logger = logging.getLogger(__name__)


def cell_readback_evidence(context: AgentContext) -> str:
    # Only credit the last batch while no intervening edit could invalidate it.
    save_sent = False
    for record in reversed(context.action_history[:-1]):
        action = record.action
        if not record.success:
            break
        if action.action_type == ActionType.KEY_COMBO and [
            k.lower() for k in action.params["keys"]
        ] == ["ctrl", "s"]:
            save_sent = True
            continue
        if action.action_type in (
            ActionType.WAIT,
            ActionType.WAIT_FOR_STILL,
            ActionType.FOCUS_WINDOW,
        ):
            continue
        if action.action_type == ActionType.TABLE_QUERY:
            continue
        if action.action_type == ActionType.TABLE_FILL and context.goal:
            return context.goal.cell_readback
        if action.action_type == ActionType.WRITE_CELLS:
            cells = {cell["address"]: cell["value"] for cell in action.params["cells"]}
            saved = " この後にCtrl+Sを送信済み。保存状態は画面で確認。" if save_sent else ""
            if action.params.get("save"):
                saved = (
                    " 同じ既存文書にCtrl+Sを送信しました。"
                    "その後も同じ文書が前面にあり、保存ダイアログへの移行は観測されませんでした。"
                )
            return (
                "セルの編集欄・表示値を確定後に照合済み。"
                + saved
                + json.dumps(cells, ensure_ascii=False, separators=(",", ":"))[:2400]
            )
        break
    return ""


class CompletionVerification:
    def __init__(self, session: TaskSession):
        self.session = session

    async def run(self) -> None:
        """VERIFYING フェーズ: アクション結果を検証する。

        - 機械的失敗 → RECOVERING
        - クリック系 → 画面変化の有無を確認
        - subtask_complete → 期待結果の達成をLLMに画像判定させる
        """
        session = self.session
        if not session.loop.context.action_history:
            session.loop.verify_success()
            await session._emit_state_change()
            return

        last = session.loop.context.action_history[-1]
        if not last.success:
            # 機械的に失敗 → 即 RECOVERING
            session._pending_error = ErrorContext(
                action=last.action,
                error_message=last.error_message or "アクションの実行に失敗",
                retry_count=0,
            )
            if last.action.action_type in CUA_ACTIONS:
                # Delivery may have succeeded. Reobserve before allowing another input.
                session.loop.verify_success()
            else:
                session.loop.verify_failed()
            await session._emit_state_change()
            return

        # 完了宣言の場合、期待結果の達成を画像で検証する
        if last.action.action_type == ActionType.SUBTASK_COMPLETE:
            await self.verify_subtask(last)
            return

        # クリック系アクションの場合、追加の画面検証を行う
        if last.action.action_type in action_policy.SCREEN_CLICK_ACTIONS:
            verified = await self.verify_click_effect(last)
            if not verified:
                session._pending_error = ErrorContext(
                    action=last.action,
                    error_message=(
                        "クリック後の画面変化を確認できませんでした。"
                        "対象の見出しと操作ボタンが別々にある場合は同じ行のボタンを確認し、"
                        "すでに実行された可能性のある操作は重ねて送らないでください。"
                    ),
                    retry_count=0,
                )
                if last.action.action_type == ActionType.ELEMENT_CLICK:
                    session.loop.verify_success()  # Reobserve before any retry.
                else:
                    session.loop.verify_failed()
                await session._emit_state_change()
                return

        session.loop.verify_success()
        await session._emit_state_change()

    async def verify_subtask(self, record) -> None:
        """subtask_complete の妥当性をLLMに画像判定させる。

        達成なら次へ、未達なら回復へ。上限超過なら FAILED で打ち切る。
        """
        session = self.session
        subtask = session.loop.context.current_subtask
        if subtask is None:
            await session._fail("invalid_state", "実行対象のサブタスクがありません")
            return

        criterion = (
            subtask.expected_outcome.strip() or subtask.description.strip() or session._instruction
        )
        record.expected_outcome = criterion
        try:
            screenshot = await session._capture_screenshot()
            evidence = cell_readback_evidence(session.loop.context)
            cua = session.executor.cua
            if cua and getattr(cua, "workspace", None):
                try:
                    evidence = "\n".join(filter(None, [evidence, await cua.workspace_evidence()]))
                except (RuntimeError, OSError, TimeoutError, ValueError):
                    logger.info("現在のファイル一覧を取得できませんでした")
            current_hash = action_policy._image_hash(screenshot.content_bytes)
            prior_frames = tuple(
                frame
                for key, frame in session._evidence_frames.items()
                if session._evidence_scope is subtask and key != current_hash
            )
            decision = ActionDecision(
                action=record.action,
                expected_effect="",
                confidence=record.confidence,
                reasoning=record.reasoning,
                original_request=session._instruction,
                prior_frames=prior_frames,
                gui_evidence=evidence,
                working_note=session.loop.context.goal.reading_notes()
                if session.loop.context.goal
                else "",
            )
            result: VerificationResult | None = None
            # 決定モデルを試す（処理順3番目の完了確認）。中間・失敗時はLLMに退避。
            if session.decision is not None:
                try:
                    session.decision_calls += 1
                    expected = criterion
                    if session._instruction:
                        expected = (
                            f"利用者の依頼: {session._instruction}\nこの段階の期待結果: {expected}"
                        )
                    judged = await session.decision.verify_completion(
                        expected_outcome=expected,
                        evidence_text="\n".join(
                            filter(
                                None,
                                (record.reasoning, decision.gui_evidence, decision.working_note),
                            )
                        ),
                        confidence_hint=record.confidence,
                        image_bytes=screenshot.image_bytes,
                    )
                    session._budget.check()
                    if judged.success is not None and (judged.success or not prior_frames):
                        logger.info(
                            "完了確認を決定モデルで判定: success=%s prob=%.2f grade=%s",
                            judged.success,
                            judged.prob,
                            judged.grade,
                        )
                        result = VerificationResult(
                            success=judged.success,
                            reasoning=judged.reasoning,
                            evidence=f"decision prob={judged.prob} grade={judged.grade}",
                        )
                    else:
                        session.decision_escalations += 1
                        logger.info(
                            "完了確認が中間帯 (prob=%.2f grade=%s) のためLLMに再確認します",
                            judged.prob,
                            judged.grade,
                        )
                except TaskLimitError:
                    raise
                except Exception:
                    session.decision_escalations += 1
                    logger.exception("決定モデル判定に失敗、LLMに退避します")
            if result is None:
                result = await session.llm.verify_result(
                    decision,
                    criterion,
                    screenshot=screenshot,
                    expected_outcome=criterion,
                    platform=session._platform(),
                )
        except TaskLimitError:
            raise
        except Exception:
            logger.exception("サブタスク検証中にエラー")
            # The provider owns transport/response retries. An exhausted or
            # permanent service error is not a negative completion verdict and
            # must not send the task back to execution without an error context.
            raise

        session._budget.check()
        record.verification_success = result.success
        if result.success:
            logger.info("サブタスク達成を確認: %s", subtask.id)
            params = record.action.params or {}
            output = parse_task_output(params.get("summary"), params.get("data_json"))
            if output is not None:
                session._outputs.append(output)
            if session.loop.context.goal:
                detail = params.get("summary") or subtask.description
                session.loop.context.goal.completed_steps.append(
                    f"確認済み [{subtask.id}] {redact(detail)[:300]}"
                )
            session._pending_error = None
            session.loop.verify_subtask_done()
            await session._emit_state_change()
            return

        if result.exhausted:
            await session._fail("outcome_unverified", f"{result.reasoning} {result.evidence}")
            return

        fails = session._verify_failures.get(subtask.id, 0) + 1
        session._verify_failures[subtask.id] = fails
        logger.warning(
            "サブタスク未達 (%d/%d): %s — %s",
            fails,
            subtask.max_retries,
            subtask.id,
            result.reasoning,
        )
        if fails > subtask.max_retries:
            await session._fail(
                "verification_failed",
                f"サブタスク未達のため中断: {subtask.description}。"
                f"検証結果: {result.reasoning} {result.evidence}",
            )
            return

        session._pending_error = ErrorContext(
            action=record.action,
            error_message=(
                f"サブタスクの期待結果を確認できません: {criterion}。"
                f"検証結果: {result.reasoning} {result.evidence}"
            ),
            retry_count=fails,
        )
        if session.executor.cua is not None and not session.executor.cua.disabled:
            # A rejected completion needs fresh GUI evidence. The recovery planner
            # receives no screen and can otherwise rewrite already verified work.
            session.loop.verify_success()  # Return to EXECUTING on the same subtask.
        else:
            session.loop.verify_failed()
        await session._emit_state_change()

    async def verify_click_effect(self, record) -> bool:
        """クリック後に画面が変化したかを検証する。

        安定待ちで得た生画像を使い、変化が分からなければ再撮影する。
        変化がなければ False を返して RECOVERING へ回す。
        """
        session = self.session
        try:
            before = session._last_before_raw
            if before is None:
                return True
            after = session._settled_click
            session._settled_click = None
            # 無変化の場合は、遅れて届くクリックの描画を従来どおり再確認する。
            if after is None or after.image_bytes == before.image_bytes:
                await asyncio.sleep(0.1)
                capture_raw = getattr(session.display, "capture_raw", None)
                after = (
                    await run_display_call(capture_raw)
                    if callable(capture_raw)
                    else await session._capture_screenshot()
                )
            if before.image_bytes == after.image_bytes:
                logger.warning("クリック後に画面変化なし: %s", record.action.params)
                return False
            return True
        except Exception:
            logger.exception("クリック検証中にエラー")
            return False
