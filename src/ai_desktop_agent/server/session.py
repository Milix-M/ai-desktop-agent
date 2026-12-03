"""タスクセッション — エージェントループの実行を管理する。

AgentLoop + ActionExecutor + LLMProvider を束ね、
1つのタスクを最初から最後まで実行する。

画面には常に座標グリッド＋カーソル位置が重畳される（VNCClientが自動付与）。
region_select による2段階精密クリックをサポートする。
"""

import asyncio
import contextlib
import inspect
import itertools
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable

from ai_desktop_agent.actions.executor import ActionExecutor
from ai_desktop_agent.actions.primitives import Action
from ai_desktop_agent.agent.budget import ExecutionLimits, TaskBudget, TaskLimitError
from ai_desktop_agent.agent.decision.provider import (
    DecisionProvider,
    create_decision_provider_from_env,
)
from ai_desktop_agent.agent.llm.base import LLMProvider
from ai_desktop_agent.agent.llm.factory import create_llm_provider
from ai_desktop_agent.agent.llm.types import ErrorContext
from ai_desktop_agent.agent.loop import AgentLoop
from ai_desktop_agent.agent.output import TaskOutput
from ai_desktop_agent.agent.state import AgentState, Goal, Subtask
from ai_desktop_agent.privacy import redact, redact_data
from ai_desktop_agent.server.navigation_guard import NavigationGuard
from ai_desktop_agent.server.persistence import StorageError
from ai_desktop_agent.server.session_phases.execution import ActionExecution
from ai_desktop_agent.server.session_phases.recovery import TaskRecovery
from ai_desktop_agent.server.session_phases.selection import ActionSelection
from ai_desktop_agent.server.session_phases.verification import CompletionVerification
from ai_desktop_agent.server.session_record import make_task_record
from ai_desktop_agent.server.store import TaskRecord, TaskStore
from ai_desktop_agent.server.submissions import SubmissionClaim
from ai_desktop_agent.server.vnc_input import InputAuthority
from ai_desktop_agent.validation import validate_text
from ai_desktop_agent.vm.async_io import drain_after_cancel, run_display_call
from ai_desktop_agent.vm.base import DisplayBackend, held_input
from ai_desktop_agent.vm.screenshot import Screenshot
from ai_desktop_agent.vm.vnc_client import VNCClient

logger = logging.getLogger(__name__)
_VOLATILE_SESSION_ORDERS = itertools.count(1)

#: 真っ黒判定の輝度しきい値（DPMS 消灯時は全画素 0）
BLACK_SCREEN_THRESHOLD = 2.0


async def _drain_task(task: asyncio.Future, *, ignore_cancellation: bool = False):
    """Finish cleanup before propagating cancellation, including repeated stop requests."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await drain_after_cancel(task)
        result = task.result()
        if not ignore_cancellation:
            raise
        return result


def _is_black_screen(screenshot: Screenshot, threshold: float = BLACK_SCREEN_THRESHOLD) -> bool:
    """スクリーンショットがほぼ真っ黒かどうかを返す。"""
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(screenshot.image_bytes)) as img:
            raw = img.convert("L").tobytes()
        if not raw:
            return False
        return sum(raw) / len(raw) < threshold
    except Exception:
        logger.debug("黒画面判定に失敗", exc_info=True)
        return False


#: Android-x86 スリープ復帰の長押し秒数（公式docは1秒以上を要求）
ANDROID_WAKE_HOLD_SECONDS = 1.1


class TaskSession:
    """1つのユーザータスクを管理するセッション。

    AgentLoop の状態遷移を駆動し、各フェーズで LLM を呼び出し、
    アクションを ActionExecutor で実行する。
    """

    def __init__(
        self,
        llm: LLMProvider | None = None,
        display: DisplayBackend | None = None,
        store: TaskStore | None = None,
        vm_id: str | None = None,
        decision: DecisionProvider | None | str = "auto",
        limits: ExecutionLimits | None = None,
    ) -> None:
        self.execution = ActionExecution(self)
        self.selection = ActionSelection(self)
        self.verification = CompletionVerification(self)
        self.recovery = TaskRecovery(self)
        self._budget = TaskBudget(limits or ExecutionLimits.from_env())
        self.id = uuid.uuid4().hex[:12]
        self.loop = AgentLoop()
        self.llm = llm or create_llm_provider()
        # 決定モデル（完了確認・回復方針のみ。次操作決めは対象外）。
        # "auto"は環境変数DECISION_PROVIDERに従い、未設定ならNone（従来動作）。
        if decision == "auto":
            try:
                decision = create_decision_provider_from_env()
            except ValueError:
                logger.exception("決定モデルの初期化に失敗したため無効化します")
                decision = None
        self.decision = decision
        # 決定モデルの利用実績（コスト試算用）
        self.decision_calls = 0
        self.decision_escalations = 0
        if hasattr(self.llm, "session_id"):
            # 会話単位IDをLLMに引き渡す（OpenCode Go の x-opencode-session 用）。
            # タスク内では不変のため、生成直後の1回だけ設定する。
            self.llm.session_id = self.id
        self._store = store
        self.session_order = 0 if store is not None else next(_VOLATILE_SESSION_ORDERS)
        self.request_digest: str | None = None
        self.request_fingerprint: str | None = None
        self._instruction = ""
        self._outputs: list[TaskOutput] = []
        self._created_at = time.time()
        # 実行対象VMのID（複数VMの並列実行用）
        self.vm_id = vm_id
        # ユーザー許可制：エージェント判断でのVM再起動を許可するか
        self.allow_vm_restart = False

        if display is not None:
            self.display = display
        elif os.environ.get("VNC_HOST"):
            vnc_host = os.environ["VNC_HOST"]
            vnc_port = int(os.environ.get("VNC_PORT", "5900"))
            vnc_password = os.environ.get("VNC_PASSWORD")
            logger.info("VNC 接続: %s:%d", vnc_host, vnc_port)
            self.display = VNCClient()
            self.display.connect(vnc_host, vnc_port, vnc_password)
        else:
            raise ValueError(
                "VNC_HOST が設定されていません。"
                "環境変数 VNC_HOST を設定するか、display オブジェクトを明示的に渡してください。"
            )

        self.executor = ActionExecutor(self.display)
        self._task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._closing_task: asyncio.Task | None = None
        self._resources_closed = False
        # 検証用：実行直前の生画像（オーバーレイなし）
        self._settled_click: Screenshot | None = None
        self._last_before_raw: Screenshot | None = None
        # サブタスクごとの空完了却下回数
        self._empty_complete_refusals: dict[str, int] = {}
        # サブタスクごとの検証失敗回数
        self._evidence_scope: Subtask | None = None
        self._evidence_frames: dict[str, bytes] = {}
        self._verify_failures: dict[str, int] = {}
        # 回復・再決定に引き継ぐエラー情報
        self._previous_table_scroll = None
        self._pending_error: ErrorContext | None = None
        # 前ターンの画面ハッシュ（無変化検出用）
        self._prev_turn_hash: str | None = None
        # Only hashes and indices into the existing history are retained.
        self._navigation_guard = NavigationGuard()
        self._visited_clicks: dict[tuple[str, str], int] = {}
        # 連続する決定取得の失敗回数（空応答ストーム時の早期打切り用）
        self._consec_empty_decides: int = 0
        self._replan_count = 0
        self.manual_input: dict | None = None
        self._manual_resume: asyncio.Event | None = None
        self._input_authority: InputAuthority | None = None

        # イベントコールバック
        self._on_state_change: list[Callable] = []
        self._on_action: list[Callable] = []
        self._on_error: list[Callable] = []
        self._on_complete: list[Callable] = []
        self._control_notifications: set[asyncio.Task] = set()
        self._persist_lock = asyncio.Lock()
        self._storage_error: str | None = None
        self._failure: tuple[str, str] | None = None
        self._run_owner: asyncio.Task | None = None
        self._run_finished = asyncio.Event()
        self._started = asyncio.Event()
        self._startup_error: StorageError | None = None
        self._lifecycle_lock = threading.RLock()
        self._display_change: threading.Event | None = None
        self._closing_requested = False

    def set_display(self, display: DisplayBackend) -> None:
        """開始前の表示接続を差し替え、切断に成功してから管理先を移す。"""
        if display is None:
            raise ValueError("表示接続を指定してください")
        with self._lifecycle_lock:
            if display is self.display:
                return
            if (
                self.loop.state != AgentState.IDLE
                or self.is_running
                or self._closing_requested
                or self.request_digest is not None
            ):
                raise RuntimeError("開始済み・終了処理中のセッションの表示接続は変更できません")
            if self._display_change is not None:
                raise RuntimeError("表示接続の切替が進行中です")
            changed = threading.Event()
            self._display_change = changed
            old = self.display
        try:
            executor = ActionExecutor(display)
            old.disconnect()
            with self._lifecycle_lock:
                if self._closing_requested:
                    raise RuntimeError("セッションの終了処理が始まったため表示接続を変更できません")
                self.display = display
                self.executor = executor
        finally:
            with self._lifecycle_lock:
                self._display_change = None
                changed.set()

    # ── イベント ──────────────────────────────

    def on_state_change(self, cb: Callable) -> None:
        self._on_state_change.append(cb)

    def on_action(self, cb: Callable) -> None:
        self._on_action.append(cb)

    def on_error(self, cb: Callable) -> None:
        self._on_error.append(cb)

    def on_complete(self, cb: Callable) -> None:
        self._on_complete.append(cb)

    async def _notify(self, callbacks: list[Callable], *args) -> None:
        for callback in tuple(callbacks):
            try:
                result = callback(*args)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("イベント通知に失敗")

    async def _emit_state_change(self) -> None:
        subtask = self.loop.context.current_subtask if not self.loop.is_done else None
        if subtask is None:
            self._budget.set_subtask(None)
        else:
            self._budget.set_subtask(subtask.id, subtask.timeout_seconds, subtask.description)
        await self._persist()
        if self.loop.state == AgentState.UNDERSTANDING:
            self._started.set()
        if not self.loop.is_done:
            await self._notify(self._on_state_change, self.loop.state, self.loop.context)

    async def _emit_action(self, action: Action, success: bool) -> None:
        await self._persist()
        await self._notify(self._on_action, action, success)

    async def _emit_error(self, error: str) -> None:
        await self._notify(self._on_error, redact(error))

    async def _emit_complete(self, success: bool) -> None:
        await self._notify(self._on_complete, success)

    async def _notify_terminal(self, success: bool, error_message: str | None = None) -> None:
        # Delivery is outside execution and cannot trigger another outcome or completion.
        try:
            await self._notify(self._on_state_change, self.loop.state, self.loop.context)
            if error_message is not None:
                await self._emit_error(error_message)
        finally:
            await self._emit_complete(success)

    def _remember_failure(self, code: str, message: str) -> None:
        # A late cancellation must not replace the failure that already ended the task.
        if self._failure is None:
            self._failure = (code, redact(message))

    async def _fail(self, code: str, message: str) -> None:
        self._budget.check()
        self._remember_failure(code, message)
        self.loop.fail_now()
        # Terminal notifications must observe the saved cause, even after a reload.
        await self._emit_state_change()

    # ── メインループ ───────────────────────────

    async def run(self, instruction: str) -> bool:
        """タスクを最初から最後まで実行する。

        Returns:
            タスクが正常に完了したかどうか。
        """
        owner = asyncio.current_task()
        with self._lifecycle_lock:
            if self._display_change is not None:
                raise RuntimeError("表示接続の切替中はタスクを開始できません")
            if self._run_owner is not None or (
                self._task is not None and self._task is not owner and not self._task.done()
            ):
                raise RuntimeError("タスクは既に実行中です")
            if self.loop.state != AgentState.IDLE or self._closing_requested:
                raise RuntimeError("完了したセッションは再利用できません")
            validate_text(instruction, "指示")
            instruction = redact(instruction)
            goal = Goal(description=instruction)
            self._run_owner = owner
            self._instruction = instruction
        try:
            self.loop.start(goal)
            async with self._budget.activate(self._request_display_stop):
                success = await self._run_task(goal)
        except TaskLimitError as error:
            logger.warning("タスクの実行制限: %s", error)
            await self._finalize_failure(error_message=str(error))
            return False
        except asyncio.CancelledError:
            # stop() による中断：状態を FAILED に倒して保存（沈黙終了を防ぐ）
            logger.warning("タスクがキャンセルされました")
            self._remember_failure("cancelled", "タスクを停止しました")
            await self._finalize_failure()
            raise
        except Exception as e:
            logger.exception("タスク実行中にエラー: %s", e)
            message = redact(str(e)) or "タスクの実行中にエラーが発生しました"
            self._remember_failure("execution_error", message)
            # 実行中状態のまま残さないよう FAILED に倒す
            await self._finalize_failure(error_message=message)
            return False
        else:
            await self._notify_terminal(
                success, self._failure[1] if self._failure is not None else None
            )
            return success
        finally:
            try:
                await self.aclose()
            finally:
                self._run_owner = None
                self._run_finished.set()
                self._started.set()

    async def _run_task(self, goal: Goal) -> bool:
        try:
            await self._emit_state_change()
        except StorageError as error:
            self._startup_error = error
            raise
        understanding, decomposition = await self.llm.initial_plan(goal, platform=self._platform())
        self._budget.check()
        goal.intent = understanding.intent
        goal.target_application = understanding.target_application
        goal.constraints = understanding.constraints
        self.loop.understanding_done()
        await self._emit_state_change()

        if decomposition is None:
            decomposition = await self.llm.decompose_task(goal, 0, platform=self._platform())
        self._budget.check()
        if not decomposition.subtasks:
            await self._fail(
                "planning_failed", f"タスクの分解に失敗しました: {decomposition.reasoning}"
            )
            return False

        self.loop.plan_ready(decomposition.subtasks)
        await self._emit_state_change()
        while self.loop.is_running or self.loop.state == AgentState.PAUSED:
            if self.loop.state == AgentState.EXECUTING:
                await self.execution.run()
            elif self.loop.state == AgentState.VERIFYING:
                await self.verification.run()
            elif self.loop.state == AgentState.RECOVERING:
                await self.recovery.run()
            elif self.loop.state == AgentState.PAUSED:
                await asyncio.sleep(0.5)
            else:
                await self._fail("invalid_state", "タスクの状態を確認できないため停止しました")

        success = self.loop.state == AgentState.COMPLETED
        await self._drain_control_notifications()
        await self._persist(success=success)
        return success

    async def _finalize_failure(self, *, error_message: str | None = None) -> None:
        with contextlib.suppress(ValueError):
            self.loop.fail_now()
        await self._drain_control_notifications(ignore_cancellation=True)
        try:
            await _drain_task(
                asyncio.create_task(self._persist(success=False, final_failure=True)),
                ignore_cancellation=True,
            )
        except StorageError as error:
            if not self._started.is_set() and self._startup_error is None:
                self._startup_error = error
            logger.exception("失敗状態の保存もできませんでした")
        else:
            # A deadline can interrupt the initial save. Once the failure is durable,
            # its observers may wait for the admission response without a deadlock.
            if self._startup_error is None:
                self._started.set()
        # A failed disk must not prevent the UI from receiving the terminal state.
        await self._notify_terminal(False, error_message)

    async def aclose(self) -> None:
        """Release the display and provider connections on every exit path."""
        with self._lifecycle_lock:
            self._closing_requested = True
        current = asyncio.current_task()
        owner = self._task or self._run_owner
        if owner is not None and owner is not current and not owner.done():
            if not self.loop.is_done:
                self.stop()
            if self._task is None:
                # An inline run borrows its caller's task, which may outlive this session.
                await _drain_task(asyncio.create_task(self._run_finished.wait()))
            else:
                await _drain_task(asyncio.gather(owner, return_exceptions=True))
        # A run cancelled before its first turn publishes its failure in the
        # completion callback. Retain ownership through that publication too.
        if self._cleanup_task is not None and self._cleanup_task is not current:
            await _drain_task(self._cleanup_task)
        if self._closing_task is None:
            self._closing_task = asyncio.create_task(self._close_resources())
        await _drain_task(self._closing_task)

    async def _close_resources(self) -> None:
        self._resources_closed = True
        self._evidence_frames.clear()
        with self._lifecycle_lock:
            changed = self._display_change
        if changed is not None:
            await run_display_call(changed.wait)
        await self._drain_control_notifications(ignore_cancellation=True)
        try:
            await asyncio.to_thread(self.display.disconnect)
        except Exception:
            logger.exception("VNC接続の解放に失敗")
        for provider in (self.executor.cua, self.llm, self.decision):
            close = getattr(provider, "aclose", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    logger.exception("プロバイダ接続の解放に失敗")

    def _ensure_closed(self, task: asyncio.Task) -> None:
        # Cancellation before run() starts never enters its finally block.
        if task.cancelled() and self.loop.state == AgentState.IDLE:
            self._cleanup_task = asyncio.create_task(self._cancel_before_start())
        elif not self._resources_closed:
            self._cleanup_task = asyncio.create_task(self.aclose())

    async def _cancel_before_start(self) -> None:
        try:
            self._remember_failure("cancelled", "タスクを停止しました")
            self.loop.start(Goal(description=self._instruction))
            await self._finalize_failure()
        finally:
            await self.aclose()
            self._started.set()

    async def _drain_control_notifications(self, *, ignore_cancellation=False) -> None:
        pending = tuple(t for t in self._control_notifications if t is not asyncio.current_task())
        if not pending:
            return
        group = asyncio.gather(*pending, return_exceptions=True)
        await _drain_task(group, ignore_cancellation=ignore_cancellation)

    # ── 永続化 ────────────────────────────────────

    def snapshot(self, success: bool | None = None) -> TaskRecord:
        record = make_task_record(self, success)
        return TaskRecord.from_dict(redact_data(record.to_dict()))

    async def reserve_start_order(self) -> None:
        if self._store is not None and not self.session_order:
            self.session_order = await run_display_call(self._store.reserve_session_order)

    async def _persist(self, success: bool | None = None, *, final_failure=False) -> None:
        """Persist before proceeding to another operation; a failed audit write stops the task."""
        if self._store is None:
            return
        record = make_task_record(self, success)
        async with self._persist_lock:
            if self._storage_error and not final_failure:
                raise StorageError(self._storage_error)
            try:
                await self.reserve_start_order()
                record.session_order = self.session_order
                await run_display_call(self._store.save, record)
            except Exception as error:
                self._storage_error = (
                    "タスク履歴を保存できません。保存先の空き容量とアクセス権を確認してください"
                )
                owner = self._task or self._run_owner
                if (
                    not final_failure
                    and owner
                    and owner is not asyncio.current_task()
                    and not owner.done()
                ):
                    self._request_display_stop()
                    owner.cancel()
                raise StorageError(self._storage_error) from error

    async def _wait_if_paused(self) -> None:
        """PAUSED の間は再開まで待機する。"""
        while self.loop.state == AgentState.PAUSED:
            await asyncio.sleep(0.5)

    async def _request_user_input(self, action: Action) -> None:
        previous = self.loop.wait_for_user()
        self._manual_resume = asyncio.Event()
        self.manual_input = {"id": uuid.uuid4().hex, "reason": redact(action.params["reason"])}
        authority = self._input_authority = InputAuthority()
        try:
            await self._emit_state_change()
            await self._manual_resume.wait()
        finally:
            self.manual_input = None
            self._manual_resume = None
            self._input_authority = None
            # Finish all browser key/button releases before the agent can use
            # the desktop again, including timeout and repeated cancellation.
            await _drain_task(asyncio.create_task(authority.revoke()))
        self.loop.user_input_done(previous)

    # ── 精度ガード ──────────────────────────────────

    # ── アクション決定 ─────────────────────────

    async def _capture_screenshot(self) -> Screenshot:
        """現在のVM画面をキャプチャする（オーバーレイ付き）。

        DPMS 等で画面が真っ黒の場合は起こしてから取り直す（最大1回）。
        Linux系は Shift で復帰するが、Android-x86 は Shift では復帰せず
        ESC / Menu の1秒超ホールドが必要（公式doc準拠）のため、
        Android端末（vm_id が ``android`` / ``and-*``）では専用シーケンスを使う。
        """
        if self.manual_input is not None:
            raise RuntimeError("手動入力中はAI向けの画面を取得しません")
        self._budget.check()
        if not self.display.is_connected:
            raise RuntimeError("ディスプレイが接続されていません")
        screenshot = await run_display_call(self.display.capture_screen)
        if _is_black_screen(screenshot):
            logger.info("画面が真っ黒のためウェイクアップして再取得します")
            try:
                if self._is_android_vm():
                    await self._wake_android_display()
                else:
                    await run_display_call(self.display.key_press, "shift")
            except Exception:
                logger.debug("ウェイクアップキー送信に失敗", exc_info=True)
            await asyncio.sleep(1.0)
            screenshot = await run_display_call(self.display.capture_screen)
        return screenshot

    def _is_android_vm(self) -> bool:
        """操作対象がAndroid端末かどうか（ウェイク方式の切替用）。"""
        vm_id = self.vm_id or ""
        return vm_id == "android" or vm_id.startswith("and-")

    def _platform(self) -> str:
        """LLMプロンプト切替用のプラットフォーム名（android/linux）。"""
        from ai_desktop_agent.agent.llm.prompts import PLATFORM_ANDROID, PLATFORM_LINUX

        return PLATFORM_ANDROID if self._is_android_vm() else PLATFORM_LINUX

    async def _wake_android_display(self) -> None:
        """Android-x86用スリープ復帰シーケンスを送る。

        DisplayBackend が ``wake_android()`` を持てばそれを使い、
        なければ ESC / Menu の長押し＋中央タップで代用する。
        """
        wake = getattr(self.display, "wake_android", None)
        if callable(wake):
            try:
                await run_display_call(wake)
                return
            except Exception:
                logger.debug("wake_android() に失敗、フォールバックする", exc_info=True)

        # フォールバック（wake_android 未実装バックエンド用）
        def hold(key: str) -> None:
            # The worker owns the full press/release pair, including cancellation
            # and an uncertain key-down acknowledgement.
            with held_input(self.display.key_down, self.display.key_up, key):
                time.sleep(ANDROID_WAKE_HOLD_SECONDS)

        try:
            for key in ("escape", "menu"):
                await run_display_call(hold, key)
                await asyncio.sleep(0.3)
        except Exception:
            logger.debug("Androidウェイクキー送信に失敗", exc_info=True)
            return
        try:
            width = (
                getattr(self.display, "_screen_width", None)
                or getattr(self.display, "_width", None)
                or 1024
            )
            height = (
                getattr(self.display, "_screen_height", None)
                or getattr(self.display, "_height", None)
                or 768
            )
            await run_display_call(self.display.mouse_click, int(width // 2), int(height // 2))
        except Exception:
            logger.debug("Androidウェイクタップに失敗", exc_info=True)

    # ── 制御 ────────────────────────────────────

    def bind_submission(self, claim: SubmissionClaim, store: TaskStore) -> None:
        with self._lifecycle_lock:
            if self._display_change is not None:
                raise RuntimeError("表示接続の切替中は投入キーを割り当てられません")
            if (
                self.loop.state != AgentState.IDLE
                or self._task is not None
                or self._run_owner is not None
                or self._closing_requested
                or self.request_digest is not None
                or claim.record is not None
            ):
                raise RuntimeError("投入キーは未開始のセッションに1回だけ割り当てられます")
            self.id = claim.task_id
            self._store = store
            self.session_order = 0
            self.request_digest = claim.digest
            self.request_fingerprint = claim.fingerprint
            if hasattr(self.llm, "session_id"):
                self.llm.session_id = self.id
            claim.session = self

    async def start_async(self, instruction: str) -> None:
        """バックグラウンドでタスクを開始する。"""
        with self._lifecycle_lock:
            if self._display_change is not None:
                raise RuntimeError("表示接続の切替中はタスクを開始できません")
            if self.is_running:
                raise RuntimeError("タスクは既に実行中です")
            if self.loop.state != AgentState.IDLE or self._closing_requested:
                raise RuntimeError("完了したセッションは再利用できません")
            validate_text(instruction, "指示")
            self._instruction = redact(instruction)
            self._task = asyncio.create_task(self.run(instruction))
            self._task.add_done_callback(self._ensure_closed)
        await self._started.wait()
        if self._startup_error is not None:
            raise self._startup_error

    def pause(self) -> asyncio.Task | None:
        if self.loop.state == AgentState.EXECUTING:
            if self.executor.cua is not None:
                self.executor.cua.invalidate()
            self.loop.pause()
            return self._notify_control_change()

    def resume(
        self, *, manual_input_id: str | None = None, allow_screen_share: bool = False
    ) -> asyncio.Task | None:
        if self.manual_input is not None:
            if not allow_screen_share or manual_input_id != self.manual_input["id"]:
                raise ValueError("手動入力を終え、画面を送信してよいことを確認してください")
            self._manual_resume.set()
            return
        if self.loop.state == AgentState.PAUSED:
            self.loop.resume()
            return self._notify_control_change()

    def _notify_control_change(self) -> asyncio.Task:
        # 制御は同期APIを保ち、待機中の実行ループに依存せず通知する。
        task = asyncio.create_task(self._emit_state_change())
        self._control_notifications.add(task)
        task.add_done_callback(self._control_notification_done)
        return task

    def _control_notification_done(self, task: asyncio.Task) -> None:
        self._control_notifications.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("タスク制御の状態通知に失敗", exc_info=task.exception())

    def stop(self) -> None:
        owner = self._task or self._run_owner
        if owner is not None and not owner.done():
            self._budget.request_cancel()
            self._request_display_stop()
            owner.cancel()

    def _request_display_stop(self) -> None:
        try:
            request_stop = getattr(self.display, "request_stop", None)
            if callable(request_stop):
                request_stop()
        except Exception:
            logger.exception("画面操作の停止要求に失敗")

    @property
    def is_running(self) -> bool:
        owner = self._task or self._run_owner
        return owner is not None and not owner.done()
