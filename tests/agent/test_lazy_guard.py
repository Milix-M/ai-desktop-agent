"""手抜き完了ガードとステップ上限のテスト。"""

import asyncio

import pytest

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import ActionDecision
from ai_desktop_agent.agent.state import AgentState
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.session_phases.action_policy import MAX_ACTIONS_PER_TASK
from ai_desktop_agent.server.store import TaskStore
from ai_desktop_agent.vm.fake import FakeDisplayBackend


def _decision(action_type: ActionType, params: dict | None = None) -> ActionDecision:
    return ActionDecision(
        action=Action(action_type=action_type, params=params or {}),
        expected_effect="test",
        confidence=0.9,
        reasoning="test",
    )


class _SequenceLLM(MockLLMProvider):
    """decide_next_action をキュー順に返すモック。"""

    def __init__(self, decisions: list[ActionDecision]):
        super().__init__()
        self._queue = list(decisions)

    async def decide_next_action(self, *args, **kwargs):
        self._decide_calls.append(args)
        if self._queue:
            return self._queue.pop(0)
        return _decision(ActionType.SUBTASK_COMPLETE)


def _click_decision(x=100, y=200) -> ActionDecision:
    return _decision(ActionType.LEFT_CLICK, {"x": x, "y": y})


class TestEmptyCompleteGuard:
    @pytest.mark.asyncio
    async def test_empty_complete_is_refused_once(self, tmp_path):
        """操作なし完了は却下され、実操作後に受け入れられる。"""
        llm = _SequenceLLM(
            [
                _decision(ActionType.SUBTASK_COMPLETE),  # 却下される
                _decision(ActionType.MOUSE_MOVE, {"x": 100, "y": 200}),
                _decision(ActionType.SUBTASK_COMPLETE),  # 受理される
            ]
        )
        store = TaskStore(root=tmp_path / "data")
        session = TaskSession(llm=llm, display=FakeDisplayBackend(), store=store)
        assert await session.run("ガードテスト")
        rec = store.load(session.id)
        assert rec.state == "completed"
        assert [a.action_type for a in rec.actions] == ["mouse_move", "subtask_complete"]
        assert session.display.mouse_moves == [(100, 200)]
        assert llm.decide_call_count == 3

    @pytest.mark.asyncio
    async def test_stubborn_complete_eventually_accepted(self, tmp_path):
        """3回連続の完了宣言は受け入れる（デッドロック防止）。"""
        llm = _SequenceLLM([_decision(ActionType.SUBTASK_COMPLETE)] * 5)
        store = TaskStore(root=tmp_path / "data")
        session = TaskSession(llm=llm, display=FakeDisplayBackend(), store=store)
        result = await session.run("頑固テスト")
        assert result is True
        assert llm.decide_call_count == 3

    def test_is_empty_complete(self):
        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
        session.loop.start(
            __import__("ai_desktop_agent.agent.state", fromlist=["Goal"]).Goal(description="g")
        )
        assert session.selection.is_empty_complete(_decision(ActionType.SUBTASK_COMPLETE)) is True
        assert session.selection.is_empty_complete(_click_decision()) is False
        session.loop.record_action(
            Action(action_type=ActionType.LEFT_CLICK, params={"x": 1, "y": 2}), True
        )
        assert session.selection.is_empty_complete(_decision(ActionType.SUBTASK_COMPLETE)) is False


class TestMaxActionsCap:
    @pytest.mark.asyncio
    async def test_cap_triggers_recovery(self):
        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
        from ai_desktop_agent.agent.state import Goal, Subtask

        session.loop.start(Goal(description="g"))
        session.loop.understanding_done()
        session.loop.plan_ready([Subtask(id="s1", description="d")])
        for _ in range(MAX_ACTIONS_PER_TASK):
            session.loop.record_action(
                Action(action_type=ActionType.WAIT, params={"seconds": 0.01}), True
            )
        await session.execution.run()
        assert session.loop.state == AgentState.FAILED


class TestReasoningPersistence:
    def test_record_carries_metadata(self, tmp_path):
        store = TaskStore(root=tmp_path / "data")
        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend(), store=store)
        session.loop.record_action(
            Action(action_type=ActionType.LEFT_CLICK, params={"x": 1, "y": 2}),
            True,
            reasoning="ボタンを押す",
            confidence=0.8,
        )
        rec = session.snapshot()
        assert rec.actions[0].reasoning == "ボタンを押す"
        assert rec.actions[0].confidence == 0.8
        store.save(rec)
        assert store.load(rec.id).actions[0].reasoning == "ボタンを押す"


class TestZoomDepthCap:
    @pytest.mark.asyncio
    async def test_nested_region_select_gives_up(self):
        """入れ子の region_select が続いても深追いせず None を返す。"""
        from ai_desktop_agent.agent.state import Subtask

        def _region() -> ActionDecision:
            return _decision(
                ActionType.REGION_SELECT, {"x": 10, "y": 10, "width": 200, "height": 200}
            )

        llm = _SequenceLLM([_region(), _region(), _region()])
        session = TaskSession(llm=llm, display=FakeDisplayBackend())
        out = await session.selection.handle_region_zoom(
            Subtask(id="s1", description="d"), _region()
        )
        assert out is None
        # Lv0, Lv1 の2回だけ問い合わせる
        assert llm.decide_call_count == 2


class TestJpegConversion:
    def test_to_jpeg_keeps_dimensions(self):
        import io
        import random

        from PIL import Image

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )

        buf = io.BytesIO()
        # ノイズ画像で実画面に近づける（ベタ・グラデはPNGが有利すぎる）
        img = Image.frombytes("RGB", (1280, 800), random.Random(1).randbytes(1280 * 800 * 3))
        img.save(buf, format="PNG")
        jpeg = OpenAICompatProvider._to_jpeg(buf.getvalue())
        assert len(jpeg) < len(buf.getvalue())
        out = Image.open(io.BytesIO(jpeg))
        assert out.size == (1280, 800)
        assert out.format == "JPEG"

    @pytest.mark.asyncio
    async def test_call_sends_jpeg(self):
        """画像付きリクエストは data:image/jpeg で送る。"""
        from unittest.mock import AsyncMock, MagicMock, patch

        from ai_desktop_agent.agent.llm.openai_compat_provider import (
            OpenAICompatProvider,
        )

        with patch("openai.AsyncOpenAI", autospec=True):
            provider = OpenAICompatProvider(api_key="k")
        choice = MagicMock()
        choice.message.content = '{"ok": true}'
        provider._client.chat.completions.create = AsyncMock(
            return_value=MagicMock(choices=[choice])
        )
        import io

        from PIL import Image

        encoded = io.BytesIO()
        Image.new("RGB", (32, 24), "white").save(encoded, format="PNG")
        await provider._call("p", image_bytes=encoded.getvalue())
        kwargs = provider._client.chat.completions.create.call_args.kwargs
        url = kwargs["messages"][1]["content"][1]["image_url"]["url"]
        assert url.startswith("data:image/jpeg;base64,")
        import base64

        with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as actual:
            assert actual.format == "JPEG" and actual.size == (32, 24)


class _BlockingLLM(MockLLMProvider):
    """最初の decide でブロックし、外部から解放できるモック。"""

    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.released = asyncio.Event()

    async def decide_next_action(self, *args, **kwargs):
        self._decide_calls.append(args)
        self.entered.set()
        await self.released.wait()
        return _decision(ActionType.SUBTASK_COMPLETE)


class TestCancelAndPause:
    @pytest.mark.asyncio
    async def test_cancel_marks_failed_and_persists(self, tmp_path):
        """キャンセル時は FAILED に倒して保存する（沈黙終了しない）。"""
        import asyncio

        store = TaskStore(root=tmp_path / "data")
        session = TaskSession(llm=_BlockingLLM(), display=FakeDisplayBackend(), store=store)
        task = asyncio.create_task(session.run("キャンセルテスト"))
        await asyncio.wait_for(session.llm.entered.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.loop.state == AgentState.FAILED
        rec = store.load(session.id)
        assert rec is not None
        assert rec.state == "failed"

    @pytest.mark.asyncio
    async def test_pause_then_resume_completes(self, session_retry_sleep):
        """LLM待ち中の pause でも遷移エラーなく完了できる。"""
        import asyncio

        llm = _BlockingLLM()
        session = TaskSession(llm=llm, display=FakeDisplayBackend())
        waiting, resumed = asyncio.Event(), asyncio.Event()

        async def wait_for_resume(_delay):
            waiting.set()
            await resumed.wait()

        session_retry_sleep.side_effect = wait_for_resume
        task = asyncio.create_task(session.run("一時停止テスト"))
        try:
            await asyncio.wait_for(llm.entered.wait(), timeout=10)
            await session.pause()
            llm.released.set()
            await asyncio.wait_for(waiting.wait(), timeout=2)
            assert session.loop.state == AgentState.PAUSED
            assert session.loop.context.action_history == []
            await session.resume()
            resumed.set()
            assert await asyncio.wait_for(task, timeout=30)
            assert session.loop.state == AgentState.COMPLETED
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class TestExceptionMarksFailed:
    @pytest.mark.asyncio
    async def test_llm_error_leads_to_failed(self, tmp_path):
        """LLM例外時は FAILED で終わる（executing のまま残さない）。"""

        class _BoomLLM(MockLLMProvider):
            async def decide_next_action(self, *args, **kwargs):
                raise RuntimeError("API down")

        store = TaskStore(root=tmp_path / "data")
        session = TaskSession(llm=_BoomLLM(), display=FakeDisplayBackend(), store=store)
        result = await session.run("例外テスト")
        assert result is False
        assert session.loop.state == AgentState.FAILED
        assert store.load(session.id).state == "failed"


class TestTypeTextShift:
    """type_text のシフト文字テスト（TigerVNC実測ルール）。"""

    @staticmethod
    def _client_with_recorder():
        from ai_desktop_agent.vm.vnc_client import VNCClient

        c = VNCClient()
        calls: list = []

        class _FakeVNC:
            def keyPress(self, key):  # noqa: N802
                calls.append(("press", key))

            def keyDown(self, key):  # noqa: N802
                calls.append(("down", key))

            def keyUp(self, key):  # noqa: N802
                calls.append(("up", key))

        c._client = _FakeVNC()
        c._connected = True
        return c, calls

    def test_shift_punctuation_uses_direct_keysyms(self):
        from ai_desktop_agent.vm.vnc_client import _SHIFT_KEYSYMS

        assert _SHIFT_KEYSYMS[">"] == ("greater", 0x3E)
        assert _SHIFT_KEYSYMS['"'] == ("quotedbl", 0x22)
        assert _SHIFT_KEYSYMS["?"] == ("question", 0x3F)
        assert _SHIFT_KEYSYMS["~"] == ("asciitilde", 0x7E)
        # 大文字は素通し（keysym から直接復元する）
        assert "A" not in _SHIFT_KEYSYMS
        assert "Z" not in _SHIFT_KEYSYMS

    def test_type_text_sequence(self):
        c, calls = self._client_with_recorder()
        c.type_text("A>")
        # A は直接、> は修飾なしのkeysym名で1回送信し、Shiftは使わない
        assert ("press", "A") in calls
        assert ("press", "greater") in calls
        assert all(k != "shift" for _op, k in calls)

    def test_type_text_newline_and_tab(self):
        c, calls = self._client_with_recorder()
        c.type_text("a\nb\t")
        downs = [k for op, k in calls if op == "down" and k in ("enter", "tab")]
        assert downs == ["enter", "tab"]


class TestKeysymCompletion:
    """vncdotool KEYMAP の補完テスト（ord クラッシュ防止）。"""

    def test_missing_keys_completed(self):
        from vncdotool.client import KEYMAP

        import ai_desktop_agent.vm.vnc_client  # noqa: F401 (補完を実行)

        for name in ("backspace", "escape", "insert", "page_up", "page_down"):
            assert name in KEYMAP, name

    def test_map_key_resolves_all_supported_names(self):
        from vncdotool.client import KEYMAP

        from ai_desktop_agent.vm.vnc_client import _KEY_MAP, VNCClient

        for name, canonical in _KEY_MAP.items():
            assert KEYMAP[VNCClient._map_key(name.upper())] == KEYMAP[canonical]

    def test_key_press_backspace_no_crash(self):
        from ai_desktop_agent.vm.vnc_client import VNCClient

        c = VNCClient()
        calls: list = []

        class _FakeVNC:
            def keyDown(self, key):  # noqa: N802
                # 実 vncdotool と同じ解決をして未登録なら TypeError
                from vncdotool.client import KEYMAP

                calls.append(("down", key))
                if len(key) > 1 and key not in KEYMAP:
                    raise TypeError(f"ord() failed: {key}")

            def keyUp(self, key):  # noqa: N802
                calls.append(("up", key))

        c._client = _FakeVNC()
        c._connected = True
        c.key_press("backspace")
        c.key_press("escape")
        assert ("down", "backspace") in calls
        assert ("down", "escape") in calls


class TestWakeOnBlack:
    """真っ黒画面でのウェイクアップテスト。"""

    @staticmethod
    def _png(color: tuple[int, int, int], size=(16, 12)) -> bytes:
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", size, color).save(buf, format="PNG")
        return buf.getvalue()

    def test_is_black_screen(self):
        from ai_desktop_agent.server.session import _is_black_screen
        from ai_desktop_agent.vm.screenshot import Screenshot

        black = Screenshot(image_bytes=self._png((0, 0, 0)), width=16, height=12)
        white = Screenshot(image_bytes=self._png((255, 255, 255)), width=16, height=12)
        assert _is_black_screen(black) is True
        assert _is_black_screen(white) is False
        broken = Screenshot(image_bytes=b"not-an-image", width=0, height=0)
        assert _is_black_screen(broken) is False

    @pytest.mark.asyncio
    async def test_wake_sends_shift_and_retries(self, session_retry_sleep):
        from ai_desktop_agent.agent.llm.mock import MockLLMProvider
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.vm.fake import FakeDisplayBackend
        from ai_desktop_agent.vm.screenshot import Screenshot

        class _BlackThenNormal(FakeDisplayBackend):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def capture_screen(self, *, with_overlay=True):
                self.calls += 1
                color = (0, 0, 0) if self.calls == 1 else (200, 200, 200)
                buf = __import__("io").BytesIO()
                __import__("PIL.Image", fromlist=["Image"]).new("RGB", (16, 12), color).save(
                    buf, format="PNG"
                )
                return Screenshot(image_bytes=buf.getvalue(), width=16, height=12)

        disp = _BlackThenNormal()
        session = TaskSession(llm=MockLLMProvider(), display=disp)
        ss = await session._capture_screenshot()
        session_retry_sleep.assert_awaited_once_with(1.0)
        assert disp.calls == 2  # 黒→ウェイク→再取得
        assert "shift" in disp.key_presses
        # 返るのは2枚目（明るい方）
        import io

        from PIL import Image

        mean = sum(Image.open(io.BytesIO(ss.image_bytes)).convert("L").tobytes()) / (16 * 12)
        assert mean > 100


class _CaptureLLM(MockLLMProvider):
    """error_context を記録するモック。"""

    def __init__(self, decision):
        super().__init__(decide_result=decision)
        self.seen_errors = []

    async def decide_next_action(self, *args, **kwargs):
        self._decide_calls.append(args)
        self.seen_errors.append(kwargs.get("error_context"))
        return self._decide_result


def _executing_session(llm, store=None):
    from ai_desktop_agent.agent.state import Goal, Subtask
    from ai_desktop_agent.server.session import TaskSession
    from ai_desktop_agent.vm.fake import FakeDisplayBackend

    s = TaskSession(llm=llm, display=FakeDisplayBackend(), store=store)
    s.loop.start(Goal(description="g"))
    s.loop.understanding_done()
    s.loop.plan_ready([Subtask(id="s1", description="d")])
    return s


def _type_decision(text="hello"):
    from ai_desktop_agent.actions.primitives import Action, ActionType
    from ai_desktop_agent.agent.llm.types import ActionDecision

    return ActionDecision(
        action=Action(action_type=ActionType.TYPE, params={"text": text}),
        expected_effect="input",
        confidence=0.9,
        reasoning="type",
    )


class TestSlowVmGuards:
    def test_is_stuck_repeat(self):
        from ai_desktop_agent.actions.primitives import Action, ActionType

        s = _executing_session(MockLLMProvider())
        assert s.selection.is_stuck_repeat(_type_decision().action) is False
        for _ in range(2):
            s.loop.record_action(
                Action(action_type=ActionType.TYPE, params={"text": "hello"}), True
            )
        assert s.selection.is_stuck_repeat(_type_decision().action) is True
        assert s.selection.is_stuck_repeat(_type_decision("other").action) is False

    @pytest.mark.asyncio
    async def test_stuck_repeat_becomes_wait(self, executor_sleep):
        from ai_desktop_agent.actions.primitives import ActionType

        llm = _CaptureLLM(_type_decision())
        s = _executing_session(llm)
        # 履歴に同一TYPEを2件入れてから実行
        from ai_desktop_agent.actions.primitives import Action

        s.loop.record_action(Action(action_type=ActionType.TYPE, params={"text": "hello"}), True)
        s.loop.record_action(Action(action_type=ActionType.TYPE, params={"text": "hello"}), True)
        from ai_desktop_agent.server.session_phases.action_policy import _image_hash

        s._prev_turn_hash = _image_hash((await s._capture_screenshot()).image_bytes)
        await s.execution.run()
        last = s.loop.context.action_history[-1]
        assert last.action.action_type == ActionType.WAIT
        assert last.success and s.display.text_inputs == []
        assert last.action.params["seconds"] > 0
        executor_sleep.assert_awaited_once_with(last.action.params["seconds"])

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("executor_sleep")
    async def test_repeated_navigation_still_runs_when_the_screen_changed(self):
        from ai_desktop_agent.server.session_phases.action_policy import _image_hash

        action = Action(ActionType.KEY_PRESS, {"key": "down"})
        s = _executing_session(_CaptureLLM(_decision(ActionType.KEY_PRESS, {"key": "down"})))
        for _ in range(2):
            s.loop.record_action(action, True)
        s._prev_turn_hash = _image_hash(b"previous cell selection")
        await s.execution.run()
        assert s.loop.context.action_history[-1].action == action
        assert s.display.key_presses.count("down") == 1

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("executor_sleep")
    async def test_unchanged_screen_hints_next_decide(self):

        llm = _CaptureLLM(_type_decision())
        s = _executing_session(llm)
        await s.execution.run()  # 1ターン目（ヒントなし）
        s.loop.verify_success()  # VERIFYING → EXECUTING
        await s.execution.run()  # 2ターン目（同一画像→ヒント付き）
        hints = [e for e in llm.seen_errors if e is not None]
        assert hints, "無変化ヒントが渡されること"
        assert "変化がありません" in hints[-1].error_message

    @pytest.mark.asyncio
    async def test_wait_for_still_returns_the_last_stable_raw_frame(self, executor_sleep):
        from ai_desktop_agent.actions.executor import ActionExecutor
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        display = FakeDisplayBackend()
        frame = await ActionExecutor(display).wait_for_still(timeout=5.0)
        assert frame is not None
        assert frame.frame_number == display.screenshots_taken == 3
        assert executor_sleep.await_count == 2


class TestSessionIdWiring:
    """TaskSession.id がLLMの会話単位IDになること。"""

    def test_provider_receives_session_id(self):
        from unittest.mock import patch

        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        with patch(
            "ai_desktop_agent.agent.llm.chat_transport.AsyncOpenAI",
            autospec=True,
        ):
            from ai_desktop_agent.agent.llm.openai_compat_provider import (
                OpenAICompatProvider,
            )

            provider = OpenAICompatProvider(api_key="k")
        session = TaskSession(llm=provider, display=FakeDisplayBackend())
        assert provider.session_id == session.id

    def test_mock_llm_without_session_id_ok(self):
        from ai_desktop_agent.agent.llm.mock import MockLLMProvider
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
        assert session.id  # 属性がなくても生成できること


class TestVmRestartAction:
    """エージェント判断のVM作り直しテスト（許可制）。"""

    @pytest.mark.asyncio
    async def test_denied_without_permission(self):
        from ai_desktop_agent.actions.primitives import Action, ActionType
        from ai_desktop_agent.agent.llm.mock import MockLLMProvider
        from ai_desktop_agent.agent.llm.types import ActionDecision
        from ai_desktop_agent.agent.state import Goal, Subtask
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
        session.loop.start(Goal(description="g"))
        session.loop.understanding_done()
        session.loop.plan_ready([Subtask(id="s1", description="d")])
        assert session.allow_vm_restart is False
        decision = ActionDecision(
            action=Action(action_type=ActionType.VM_RESTART, params={"reason": "test"}),
            expected_effect="reboot",
            confidence=0.9,
            reasoning="test",
        )
        await session.execution.execute_vm_restart(decision)
        last = session.loop.context.action_history[-1]
        assert last.action.action_type == ActionType.VM_RESTART
        assert last.success is False
        assert session._pending_error is not None
        assert "許可" in session._pending_error.error_message

    @pytest.mark.asyncio
    async def test_allowed_restarts_and_replans(self, monkeypatch):
        from ai_desktop_agent.actions.primitives import Action, ActionType
        from ai_desktop_agent.agent.llm.mock import MockLLMProvider
        from ai_desktop_agent.agent.llm.types import ActionDecision
        from ai_desktop_agent.agent.state import AgentState, Goal, Subtask
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        restarted = []

        def restart_vm(self, vm_id, timeout=30):
            restarted.append(vm_id)
            from ai_desktop_agent.server.vm_pool import VmInfo

            return VmInfo(id=vm_id, name=vm_id, status="running")

        monkeypatch.setattr("ai_desktop_agent.server.vm_pool.VmPool.restart_vm", restart_vm)
        monkeypatch.setattr(
            "ai_desktop_agent.server.session_phases.execution.RESTART_SETTLE_SECONDS", 0.0
        )

        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
        session.allow_vm_restart = True
        session.vm_id = "vm-test"
        session.loop.start(Goal(description="g"))
        session.loop.understanding_done()
        session.loop.plan_ready([Subtask(id="s1", description="d")])
        decision = ActionDecision(
            action=Action(action_type=ActionType.VM_RESTART, params={"reason": "test"}),
            expected_effect="reboot",
            confidence=0.9,
            reasoning="test",
        )
        await session.execution.execute_vm_restart(decision)
        assert restarted == ["vm-test"]
        assert session.loop.state == AgentState.RECOVERING
        assert session._pending_error is not None
        assert "ディスクの初期化は行っていません" in session._pending_error.error_message


class TestCursorInfo:
    """VNCプロトコル層のカーソル情報テスト。"""

    @staticmethod
    def _client_with_protocol(x=None, y=None, cursor=None):
        from ai_desktop_agent.vm.vnc_client import VNCClient

        c = VNCClient()

        class _Proto:
            pass

        proto = _Proto()
        proto.x = x
        proto.y = y
        proto.cursor = cursor

        class _FakeVNC:
            protocol = proto

            def keyPress(self, key):  # noqa: N802
                pass

        c._client = _FakeVNC()
        c._connected = True
        return c

    def test_protocol_position_preferred(self):
        c = self._client_with_protocol(111, 222)
        assert c.cursor_position == (111, 222)
        assert c.cursor_x == 111
        assert c.cursor_y == 222

    def test_fallback_to_tracked(self):
        c = self._client_with_protocol(None, None)
        c._cursor_x, c._cursor_y = 5, 6
        assert c.cursor_position == (5, 6)

    def test_custom_cursor_flag(self):
        assert self._client_with_protocol(cursor=object()).has_custom_cursor is True
        assert self._client_with_protocol(cursor=None).has_custom_cursor is False
