"""Select and refine desktop actions using the current screen and task history."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from ai_desktop_agent.actions.primitives import (
    CLICK_ACTIONS,
    Action,
    ActionType,
    WorkspaceBatchError,
)
from ai_desktop_agent.agent.budget import TaskLimitError
from ai_desktop_agent.agent.llm.base import ModelResponseError
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    ErrorContext,
)
from ai_desktop_agent.agent.state import Goal, Subtask
from ai_desktop_agent.privacy import redact
from ai_desktop_agent.server.navigation_guard import swipe_direction
from ai_desktop_agent.server.session_phases import action_policy
from ai_desktop_agent.vm.async_io import run_display_call
from ai_desktop_agent.vm.screenshot import Screenshot

if TYPE_CHECKING:
    from ai_desktop_agent.server.session import TaskSession

logger = logging.getLogger(__name__)


def _params_key(params: dict | None) -> tuple:
    """アクション比較用の正規化キー。"""
    return tuple(sorted((params or {}).items()))


MAX_REGION_ZOOM_DEPTH = 1  # region_select の入れ子上限（深追い防止）


REPEAT_RADIUS_PX = 8  # 同一座標とみなす半径（連続クリック防止用）


ZOOM_SCALE = 2.0


ZOOM_AUTO_SIZE = 240  # 低確信度時の自動拡大サイズ


ZOOM_MIN_SIZE = 50


ZOOM_MAX_SIZE = 500


MAX_EMPTY_RETRIES = 5  # 空応答の決定再試行上限（一時不調の吸収用）


EMPTY_RETRY_SHORT_ATTEMPTS = 2  # 前ターンも失敗時の試行上限（障害時の空費防止用）


STUCK_REPEAT_COUNT = 3  # 同一アクション連続とみなす回数


class ActionSelection:
    def __init__(self, session: TaskSession):
        self.session = session

    async def decide_action(
        self,
        subtask: Subtask,
        screenshot: Screenshot,
        error_context: ErrorContext | None = None,
    ) -> ActionDecision:
        """LLM に次のアクションを決定させる（画面キャプチャ付き）。

        空応答・JSON破損は通信路の一時不調として上限まで再試行する
        （履歴を汚さないよう決定取得の内側で吸収する）。
        前ターンも失敗している場合は試行を絞って早期に打ち切る
        （障害時の長時間空費を防ぐ。結論のFAILEDは変わらない）。
        アクション検証エラー（必須パラメータ不足など）は決定的なため即時送出する。
        """
        session = self.session
        max_attempts = (
            EMPTY_RETRY_SHORT_ATTEMPTS
            if session._consec_empty_decides > 0
            else MAX_EMPTY_RETRIES + 1
        )
        targets = await session.executor.cua.observe() if session.executor.cua is not None else []
        if session.loop.context.goal and session.executor.cua is not None:
            memory = getattr(session.executor.cua, "table_memory", None)
            if memory is not None:
                sources = getattr(session.executor.cua, "sources", None)
                session.loop.context.goal.table_context = "\n".join(
                    filter(
                        None,
                        [
                            memory.context(),
                            sources.context() if sources else "",
                            session.executor.cua.workspace_context()
                            if getattr(session.executor.cua, "workspace", None)
                            else "",
                        ],
                    )
                )
        decision_goal = self.decision_goal()
        references = {}
        if getattr(session.llm, "supports_reference_frames", False) is True:
            current_key = action_policy._image_hash(screenshot.content_bytes)
            origins = [
                frame
                for key, frame in session._evidence_frames.items()
                if key != current_key and (subtask.id, key) in session._visited_clicks
            ]
            history = session.loop.context.action_history
            if len(history) >= 3 and all(swipe_direction(r.action) for r in history[-3:]):
                # A list reader needs the earlier rows as well as the final viewport.
                views = [v for k, v in session._evidence_frames.items() if k != current_key]
                origins = views[:1] + views[max(1, len(views) - 2) :]
            if origins:
                references["prior_frames"] = tuple(origins[-3:])
        last_error: Exception | None = None
        for attempt in range(max_attempts):
            try:
                decision = await session.llm.decide_next_action(
                    goal=decision_goal,
                    current_subtask=subtask,
                    action_history=session.loop.context.action_history,
                    screenshot=screenshot,
                    error_context=error_context,
                    platform=session._platform(),
                    **references,
                    **({"targets": targets} if targets else {}),
                )
                session._budget.check()
                if decision.working_note and session.loop.context.goal:
                    session.loop.context.goal.working_note = decision.working_note
                if (
                    decision.action.action_type == ActionType.FOCUS_WINDOW
                    and session.loop.context.goal
                ):
                    session.loop.context.goal.note_before_switch()
                session._consec_empty_decides = 0
                return self.read_after_stalled_scroll(decision, screenshot, targets)
            except WorkspaceBatchError as error:
                if attempt >= min(2, max_attempts - 1):
                    raise
                session._budget.check()
                decision_goal = replace(
                    decision_goal,
                    constraints=[
                        *decision_goal.constraints,
                        f"直前に提案した一括操作は実行前に却下されました。{error} "
                        "一覧で移動が済んでいれば次の作業に進んでください。",
                    ],
                )
                last_error = error
            except ValueError as e:
                retryable = not isinstance(e, ModelResponseError) and (
                    isinstance(e, json.JSONDecodeError) or "応答が空" in str(e)
                )
                if not retryable or attempt >= max_attempts - 1:
                    session._consec_empty_decides += 1
                    raise
                last_error = e
                logger.warning(
                    "決定応答の不備のため再試行します (%d/%d): %s",
                    attempt + 1,
                    max_attempts,
                    redact(str(e))[:80],
                )
                await asyncio.sleep(2.0 * (attempt + 1))
        raise last_error or ValueError("応答が空です")

    def decision_goal(self) -> Goal:
        session = self.session
        goal = session.loop.context.goal or Goal(description="")
        return replace(goal, description=session._instruction) if session._instruction else goal

    def read_after_stalled_scroll(self, decision, screenshot, targets):
        """Use the loaded rows when scrolling the same table leaves its viewport unchanged."""
        session = self.session
        previous = session._previous_table_scroll
        session._previous_table_scroll = None
        if decision.action.action_type != ActionType.SCROLL:
            return decision
        ref = next((t["ref"] for t in targets if t["action"] == "table_query"), None)
        if not ref or not session.executor.cua.table_memory.foreground:
            return decision
        memory = session.executor.cua.table_memory
        if len(memory.foreground) != 1:
            return decision
        import io

        from PIL import Image

        try:
            with Image.open(io.BytesIO(screenshot.image_bytes)) as image:
                w, h = image.size
                viewport = image.crop((0, h // 5, w, 9 * h // 10)).convert("L").resize((224, 120))
                signature = viewport.tobytes()
        except (ValueError, OSError):
            return decision
        key = memory.foreground[0]
        session._previous_table_scroll = (key, decision.action.params["direction"], signature)
        if previous != session._previous_table_scroll:
            return decision
        table = list(memory.tables).index(key) + 1
        return ActionDecision(
            action=Action(
                ActionType.TABLE_QUERY,
                {"ref": ref, "sql": f"SELECT * FROM t{table} ORDER BY rowid"},
            ),
            expected_effect="表示範囲外も含めて取得済みの表を照会する",
            confidence=1.0,
            reasoning="スクロール後も同じ表示のため、取得済みの行を直接照会します。",
        )

    async def handle_region_zoom(
        self, subtask: Subtask, decision: ActionDecision, depth: int = 0
    ) -> ActionDecision | None:
        """region_select を処理: 領域拡大 → LLM再問い合わせ → 精密アクション。

        各軸の座標逆変換は ``absolute = origin + zoomed_coord / axis_scale`` で行う。
        元画像から毎回切り出すため、倍率は現在の切り出しの実倍率を使う。
        拡大画像には相対座標グリッドを重畳してLLMの読み取りを助ける。

        Args:
            subtask: 現在のサブタスク。
            decision: region_select を含むアクション決定。
            depth: 再帰の深さ（MAX_REGION_ZOOM_DEPTH で打ち切り）。

        Returns:
            精密なアクション決定、または失敗時は None。
        """
        session = self.session
        del depth  # 反復ループで深さを管理するため未使用
        await session._wait_if_paused()
        session._budget.check()
        try:
            raw = await run_display_call(session.display.capture_raw)
        except TaskLimitError:
            raise
        except Exception:
            logger.exception("拡大用の生画像取得に失敗")
            return None

        abs_origin_x, abs_origin_y = 0, 0
        scale_x = scale_y = 1.0
        pending = decision
        view = raw

        for level in range(MAX_REGION_ZOOM_DEPTH + 1):
            pending = self.clamp_decision(pending, view)
            params = pending.action.params or {}
            try:
                rx = int(params.get("x", 0))
                ry = int(params.get("y", 0))
                rw = min(int(params.get("width", ZOOM_AUTO_SIZE)), view.width)
                rh = min(int(params.get("height", ZOOM_AUTO_SIZE)), view.height)
            except (TypeError, ValueError):
                logger.warning("不正な region_select パラメータ")
                return None

            # 現在画像座標系 → 絶対座標系へ変換
            abs_x = abs_origin_x + int(rx / scale_x)
            abs_y = abs_origin_y + int(ry / scale_y)
            # 幅・高さも現在の倍率で割って絶対サイズに戻す
            abs_w = max(ZOOM_MIN_SIZE, min(int(rw / scale_x), ZOOM_MAX_SIZE))
            abs_h = max(ZOOM_MIN_SIZE, min(int(rh / scale_y), ZOOM_MAX_SIZE))
            # 画面内にクリップ
            abs_x = max(0, min(abs_x, raw.width - 1))
            abs_y = max(0, min(abs_y, raw.height - 1))
            abs_w = min(abs_w, raw.width - abs_x)
            abs_h = min(abs_h, raw.height - abs_y)

            logger.info(
                "領域拡大 Lv%d: abs=(%d, %d) %dx%d (要求: %s)",
                level,
                abs_x,
                abs_y,
                abs_w,
                abs_h,
                params,
            )

            zoomed, geometry = raw.crop_with_geometry(abs_x, abs_y, abs_w, abs_h, scale=ZOOM_SCALE)
            # 拡大画像に相対グリッドを重畳（細かめ25pxで精度向上）
            try:
                zoomed = zoomed.with_overlay(grid_spacing=25)
            except TypeError:
                zoomed = zoomed.with_overlay()

            abs_origin_x, abs_origin_y = geometry.origin_x, geometry.origin_y
            scale_x, scale_y = geometry.scale_x, geometry.scale_y
            view = zoomed

            # 拡大画像を使って LLM に再判断させる
            await session._wait_if_paused()
            session._budget.check()
            zoom_decision = await session.llm.decide_next_action(
                goal=self.decision_goal(),
                current_subtask=subtask,
                action_history=session.loop.context.action_history,
                screenshot=zoomed,
                is_zoomed=True,
                zoom_origin=(abs_origin_x, abs_origin_y),
                zoom_scale=scale_x,
                platform=session._platform(),
            )
            session._budget.check()
            if zoom_decision.working_note and session.loop.context.goal:
                session.loop.context.goal.working_note = zoom_decision.working_note
            pending = zoom_decision
            if pending.action.action_type != ActionType.REGION_SELECT:
                break
        else:
            logger.warning("region_select の最大深度に達しました。フォールバックします。")
            return None

        if (
            pending.action.action_type in CLICK_ACTIONS
            and pending.confidence < action_policy.LOW_CONFIDENCE_THRESHOLD
        ):
            logger.warning("拡大後もクリック位置の確信度が不足しています")
            return None

        # Clamp in the image the model actually saw, before converting back to
        # desktop coordinates. Otherwise a crop-relative overflow hits unseen UI.
        pending = self.clamp_decision(pending, view)
        # 相対座標を、各軸の実倍率を使って絶対座標に変換する。
        if pending.action.params:
            mapped_params = dict(pending.action.params)

            for coord_key in ("x", "start_x", "end_x"):
                if coord_key in mapped_params:
                    try:
                        rel = int(mapped_params[coord_key])
                    except (TypeError, ValueError):
                        continue
                    mapped_params[coord_key] = abs_origin_x + int(rel / scale_x)
            for coord_key in ("y", "start_y", "end_y"):
                if coord_key in mapped_params:
                    try:
                        rel = int(mapped_params[coord_key])
                    except (TypeError, ValueError):
                        continue
                    mapped_params[coord_key] = abs_origin_y + int(rel / scale_y)

            # 画面内にクランプ
            mapped_params = self.clamp_params_to_raw(mapped_params, raw)

            try:
                pending = replace(
                    pending,
                    action=Action(
                        action_type=pending.action.action_type,
                        params=mapped_params,
                    ),
                )
            except ValueError:
                logger.warning("精密アクションの構築に失敗: %s", pending.action.action_type.value)
                return None

        logger.info(
            "精密アクション: %s (confidence=%.2f, scale_x=%.2f, scale_y=%.2f)",
            pending.action.action_type.value,
            pending.confidence,
            scale_x,
            scale_y,
        )
        return pending

    @staticmethod
    def clamp_params_to_raw(params: dict, raw: Screenshot) -> dict:
        """座標パラメータを生画像サイズ内にクランプする。"""
        import contextlib

        out = dict(params)
        w, h = raw.width, raw.height
        for k in ("x", "start_x", "end_x"):
            if k in out:
                with contextlib.suppress(TypeError, ValueError):
                    out[k] = max(0, min(int(out[k]), max(0, w - 1)))
        for k in ("y", "start_y", "end_y"):
            if k in out:
                with contextlib.suppress(TypeError, ValueError):
                    out[k] = max(0, min(int(out[k]), max(0, h - 1)))
        return out

    def clamp_decision(self, decision: ActionDecision, screenshot: Screenshot) -> ActionDecision:
        """決定の座標を画面内にクランプする（範囲外撃ち防止）。"""
        if not decision.action.params:
            return decision
        clamped = self.clamp_params_to_raw(dict(decision.action.params), screenshot)
        if clamped == decision.action.params:
            return decision
        try:
            return replace(
                decision,
                action=Action(action_type=decision.action.action_type, params=clamped),
            )
        except ValueError:
            return decision

    def region_around(self, params: dict | None, screenshot: Screenshot) -> ActionDecision:
        """指定座標を中心とする region_select 決定を合成する。"""
        params = params or {}
        try:
            cx = int(params.get("x", screenshot.width // 2))
            cy = int(params.get("y", screenshot.height // 2))
        except (TypeError, ValueError):
            cx, cy = screenshot.width // 2, screenshot.height // 2
        size = ZOOM_AUTO_SIZE
        rx = max(0, min(cx - size // 2, max(0, screenshot.width - size)))
        ry = max(0, min(cy - size // 2, max(0, screenshot.height - size)))
        rw = min(size, screenshot.width - rx)
        rh = min(size, screenshot.height - ry)
        return ActionDecision(
            action=Action(
                action_type=ActionType.REGION_SELECT,
                params={"x": rx, "y": ry, "width": rw, "height": rh},
            ),
            expected_effect=f"({cx}, {cy}) 周辺を拡大して精密化",
            confidence=1.0,
            reasoning="低確信度/連続クリックのため自動拡大",
        )

    def is_empty_complete(self, decision: ActionDecision) -> bool:
        """操作なしの完了宣言かどうか。

        現在のサブタスク開始後に1つも実操作がなく subtask_complete が
        来たら手抜きとみなす（却下して再問い合わせするため）。
        """
        if decision.action.action_type != ActionType.SUBTASK_COMPLETE:
            return False
        return not any(
            r.action.action_type
            not in (ActionType.SUBTASK_COMPLETE, ActionType.NOTE_SAVE, ActionType.NOTE_READ)
            for r in self.actions_since_subtask_start()
        )

    def actions_since_subtask_start(self) -> list:
        """現在のサブタスク開始後のアクション履歴を返す。"""
        session = self.session
        ctx = session.loop.context
        return ctx.action_history[ctx.subtask_action_start :]

    def is_screen_unchanged(self, screenshot: Screenshot) -> bool:
        """前ターンの画面と同一かどうか（低速VMの無変化検出用）。"""
        session = self.session
        if session._prev_turn_hash is None or not session.loop.context.action_history:
            return False
        last = session.loop.context.action_history[-1]
        if last.success and last.action.action_type in action_policy.NONVISUAL_ACTIONS:
            return False
        return action_policy._image_hash(screenshot.content_bytes) == session._prev_turn_hash

    def is_stuck_repeat(self, action: Action) -> bool:
        """同一アクションが連続しているか（SUBTASK_COMPLETE除く）。"""
        session = self.session
        if action.action_type in (ActionType.SUBTASK_COMPLETE, ActionType.REQUEST_USER_INPUT):
            return False
        history = session.loop.context.action_history
        if len(history) < STUCK_REPEAT_COUNT - 1:
            return False
        key = (action.action_type, _params_key(action.params))
        recent = history[-(STUCK_REPEAT_COUNT - 1) :]
        return all(
            (r.action.action_type, _params_key(r.action.params or {})) == key for r in recent
        )

    def is_repeat_click(self, action: Action) -> bool:
        """直前と同じクリックの繰り返しかを判定する。"""
        session = self.session
        if action.action_type not in (
            ActionType.LEFT_CLICK,
            ActionType.RIGHT_CLICK,
            ActionType.DOUBLE_CLICK,
            ActionType.MIDDLE_CLICK,
        ):
            return False
        params = action.params or {}
        if "x" not in params or "y" not in params:
            return False
        try:
            x, y = int(params["x"]), int(params["y"])
        except (TypeError, ValueError):
            return False
        for record in reversed(session.loop.context.action_history[-3:]):
            rp = record.action.params or {}
            if not record.success or record.action.action_type in (
                ActionType.WAIT,
                ActionType.WAIT_FOR_STILL,
            ):
                continue
            if record.action.action_type != action.action_type:
                return False
            if "x" not in rp or "y" not in rp:
                continue
            try:
                px, py = int(rp["x"]), int(rp["y"])
            except (TypeError, ValueError):
                continue
            return abs(px - x) <= REPEAT_RADIUS_PX and abs(py - y) <= REPEAT_RADIUS_PX
        return False
