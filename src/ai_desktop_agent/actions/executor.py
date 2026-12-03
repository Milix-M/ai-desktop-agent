"""アクション実行者 — ActionをDisplayBackendの操作に変換して実行する。

エージェントループから Action を受け取り、
DisplayBackend（VNCクライアント等）を通じてVM上で実行する。
"""

import asyncio
import hashlib
import logging
import time

from ai_desktop_agent.actions.primitives import CUA_ACTIONS, Action, ActionType
from ai_desktop_agent.privacy import install_log_redaction, redact
from ai_desktop_agent.vm.async_io import run_display_call
from ai_desktop_agent.vm.base import DisplayBackend
from ai_desktop_agent.vm.cua import CuaDesktop
from ai_desktop_agent.vm.screenshot import Screenshot

logger = logging.getLogger(__name__)


class ActionExecutor:
    """ActionをVM上で実行するエンジン。

    DisplayBackend に依存し、各ActionTypeを適切な操作に変換する。

    Args:
        backend: VM操作に使用する表示バックエンド。
    """

    def __init__(
        self,
        backend: DisplayBackend,
    ) -> None:
        self.cua: CuaDesktop | None = None
        self._backend = backend
        install_log_redaction()
        self.last_error = ""
        self.cell_readback = ""

    async def execute(self, action: Action) -> bool:
        """1つのアクションを実行する。

        Returns:
            実行に成功したかどうか。
        """
        start = time.monotonic()
        self.last_error = ""
        self.cell_readback = ""
        try:
            await self._dispatch(action)
            duration = (time.monotonic() - start) * 1000
            logger.info("[OK] %s (%.0fms)", action.action_type.value, duration)
            return True
        except asyncio.CancelledError:
            await self._release_held_key(action)
            raise
        except Exception as e:
            await self._release_held_key(action)
            duration = (time.monotonic() - start) * 1000
            self.last_error = redact(str(e))
            logger.error("[FAIL] %s (%.0fms)", action.action_type.value, duration)
            return False

    async def _release_held_key(self, action: Action) -> None:
        if action.action_type == ActionType.KEY_HOLD:
            try:
                await run_display_call(self._backend.key_up, action.params["key"])
            except Exception:
                logger.exception("中断した長押しキーの解放に失敗")

    async def wait_for_still(self, timeout: float = 5.0) -> Screenshot | None:
        """画面変化が収まるまで待機する（公開API）。"""
        return await self._wait_for_still(timeout)

    async def _dispatch(self, action: Action) -> None:
        """ActionTypeに応じて適切なバックエンド操作を呼び出す。"""
        p = action.params or {}
        if action.action_type in CUA_ACTIONS:
            if self.cua is None:
                raise RuntimeError("現在の環境では対象を参照できません")
            if action.action_type in (ActionType.WORKSPACE_MOVE, ActionType.WORKSPACE_READ):
                await self.cua.workspace_files(action.action_type.value, **p)
                return
            if action.action_type == ActionType.SOURCE_READ:
                self.cua.read_source(**p)
                return
            if action.action_type == ActionType.TABLE_QUERY:
                self.cua.query_table(**p)
                return
            if action.action_type == ActionType.TABLE_TYPE:
                text = await self.cua.render_table(**p)
                await run_display_call(self._backend.paste_text, text)
                return
            if action.action_type == ActionType.TABLE_FILL:
                self.cell_readback = await self.cua.fill_query(**p)
                return
            if action.action_type == ActionType.WRITE_CELLS:
                self.cell_readback = await self.cua.write_cells(
                    p["ref"], p["cells"], save=p.get("save", False)
                )
                return
            await self.cua.perform(action.action_type.value, p["ref"])
            return
        match action.action_type:
            case ActionType.REQUEST_USER_INPUT:
                raise RuntimeError("手動入力はタスクセッションで処理してください")
            # ── マウス操作 ──
            case ActionType.MOUSE_MOVE:
                await run_display_call(self._backend.mouse_move, int(p["x"]), int(p["y"]))
            case ActionType.LEFT_CLICK:
                # 座標必須（primitivesで検証済み）
                await run_display_call(
                    self._backend.mouse_click, int(p["x"]), int(p["y"]), button=1
                )
            case ActionType.RIGHT_CLICK:
                await run_display_call(
                    self._backend.mouse_click, int(p["x"]), int(p["y"]), button=3
                )
            case ActionType.DOUBLE_CLICK:
                await run_display_call(self._backend.mouse_double_click, int(p["x"]), int(p["y"]))
            case ActionType.MIDDLE_CLICK:
                await run_display_call(
                    self._backend.mouse_click, int(p["x"]), int(p["y"]), button=2
                )
            case ActionType.DRAG:
                await run_display_call(
                    self._backend.mouse_drag,
                    p["start_x"],
                    p["start_y"],
                    p["end_x"],
                    p["end_y"],
                )
            case ActionType.SCROLL:
                await run_display_call(self._backend.mouse_scroll, p["direction"], p["amount"])

            # ── キーボード操作 ──
            case ActionType.TYPE:
                await run_display_call(self._backend.type_text, p["text"])
            case ActionType.KEY_PRESS:
                await run_display_call(self._backend.key_press, p["key"])
            case ActionType.KEY_COMBO:
                await run_display_call(self._backend.key_combo, p["keys"])
            case ActionType.KEY_HOLD:
                await run_display_call(self._backend.key_down, p["key"])
                await asyncio.sleep(p["duration_ms"] / 1000.0)
                await run_display_call(self._backend.key_up, p["key"])

            # ── 待機 ──
            case ActionType.WAIT:
                await asyncio.sleep(p["seconds"])
            case ActionType.WAIT_FOR_STILL:
                await self._wait_for_still(p["timeout"])

            # ── 観測 ──
            case ActionType.SCREENSHOT:
                await run_display_call(self._backend.capture_screen)

            # ── ズーム要求 ──
            case ActionType.REGION_SELECT:
                raise RuntimeError("領域拡大はタスクセッションで処理してください")

            # ── VM操作（ユーザー許可制） ──
            case ActionType.VM_RESTART:
                raise RuntimeError("VM再起動はタスクセッションで処理してください")

            # ── メタ ──
            case ActionType.SUBTASK_COMPLETE:
                pass  # 何もしない（状態機械へのシグナル）

    # ── 待機ロジック ───────────────────────────────────

    async def _wait_for_still(self, timeout: float) -> Screenshot | None:
        """画面変化が収まるまで待機する。

        連続するスクリーンショットの画像ハッシュを比較し、
        指定回数連続で変化がなければ安定とみなす。
        オーバーレイ（グリッド/カーソル十字）の影響を避けるため
        生画像で比較する。
        """
        check_interval = 0.2
        min_stable_frames = 2
        stable_count = 0
        prev_hash = ""
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            ss, raw = await run_display_call(self._capture_stable)
            current_hash = self._image_hash(ss.image_bytes)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if prev_hash and current_hash == prev_hash:
                stable_count += 1
                if stable_count >= min_stable_frames:
                    logger.debug("画面が安定 (wait_for_still: %.1fs)", timeout - remaining)
                    return ss if raw else None
            else:
                stable_count = 0

            prev_hash = current_hash
            await asyncio.sleep(min(check_interval, remaining))

        logger.debug("wait_for_still がタイムアウト (上限 %.1fs)", timeout)

    # ── 画像ユーティリティ ─────────────────────────────

    def _capture_stable(self):
        """安定比較用の生画像を取得（オーバーレイなしを優先）。"""
        capture_raw = getattr(self._backend, "capture_raw", None)
        if callable(capture_raw):
            try:
                return capture_raw(), True
            except Exception:
                pass
        return self._backend.capture_screen(), False

    def locate(self, template_png: bytes, threshold: float = 0.9) -> tuple[int, int] | None:
        """画面上からテンプレート画像の位置を探す。

        Returns:
            (中心x, 中心y) または見つからなければ None。
        """
        from ai_desktop_agent.vm.matcher import find_template

        ss, _ = self._capture_stable()
        found = find_template(ss.image_bytes, template_png, threshold=threshold)
        if found is None:
            return None
        return (found[0], found[1])

    @staticmethod
    def _image_hash(image_bytes: bytes) -> str:
        """画像のSHA256ハッシュを返す（変化検出用）。"""
        return hashlib.sha256(image_bytes).hexdigest()
