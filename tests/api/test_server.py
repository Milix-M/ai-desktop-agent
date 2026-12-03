"""サーバー起動テスト。"""

import asyncio

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport

from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.server import app as server_app
from ai_desktop_agent.server import backend_runtime, vm_access
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from tests.http import AUTH_HEADERS
from tests.http import AuthenticatedClient as AsyncClient


@pytest.fixture(autouse=True)
def _reset_session(tmp_path):
    """各テスト前にグローバルセッションをリセットし、モックを使うようにする。"""
    from ai_desktop_agent.server.store import TaskStore
    from ai_desktop_agent.server.vm_pool import VmInfo

    backend_runtime.active_session = None
    backend_runtime.sessions = {}
    backend_runtime.store = TaskStore(root=tmp_path / "data")

    class _FakePool:
        def prepare_vm(self, vm_id):
            pass

        def get_vm(self, vm_id):
            return (
                VmInfo(id="vm", name="vm", status="running", vnc_host="vm", managed=False)
                if vm_id == "vm"
                else None
            )

        def default_vm(self):
            return VmInfo(id="vm", name="vm", status="running", vnc_host="vm", managed=False)

    backend_runtime.pool = _FakePool()
    _orig_connect = vm_access.connect_vm_display
    vm_access.connect_vm_display = lambda vm: FakeDisplayBackend()
    # セッションファクトリをモックに差し替え（本番コードパスはそのまま）
    backend_runtime.create_session = lambda display: TaskSession(
        llm=MockLLMProvider(),
        display=FakeDisplayBackend(),
        store=backend_runtime.store,
    )
    yield
    backend_runtime.active_session = None
    backend_runtime.sessions = {}
    backend_runtime.create_session = backend_runtime.default_create_session  # デフォルトに戻す
    backend_runtime.store = None
    backend_runtime.pool = None
    vm_access.connect_vm_display = _orig_connect


@pytest.mark.asyncio
class TestHealth:
    async def test_health(self):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
class TestGetCurrentTask:
    async def test_no_session(self):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/tasks/current")
            assert resp.status_code == 200
            data = resp.json()
            assert data["state"] == "idle"
            assert data["session_id"] is None

    async def test_after_create(self, session_retry_sleep):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/tasks", json={"instruction": "test"})
            assert created.status_code == 200
            task_id = created.json()["session_id"]
            assert task_id
            assert await backend_runtime.sessions[task_id]._task
            resp = await client.get("/tasks/current")
            assert resp.status_code == 200
            data = resp.json()
            assert data["session_id"] == task_id
            assert data["state"] == "completed"
            assert data["action_count"] == data["success_count"] == 1


class TestWebSocket:
    def test_ws_connect(self):
        client = TestClient(server_app.app, headers=AUTH_HEADERS, client=("127.0.0.1", 50000))
        with client.websocket_connect("/ws") as ws:
            snapshot = ws.receive_json()
            assert snapshot["type"] == "snapshot"
            assert snapshot["tasks"] == []
            assert snapshot["through_session_order"] == 0
            ws.send_text("ping")
            assert ws.receive_json() == {"type": "pong"}

    async def test_hung_send_does_not_block(self):
        """死んだ接続への送信は打ち切られ、呼び出し側は固まらない。"""
        from ai_desktop_agent.server.task_events import send_json

        cancelled = asyncio.Event()

        class _HungWS:
            async def send_json(self, payload):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        async with asyncio.timeout(1):
            assert await send_json(_HungWS(), {"type": "ping"}, timeout=0.01) is False
        assert cancelled.is_set()

    async def test_send_records_payload(self):
        """正常接続にはペイロードが届く。"""
        from ai_desktop_agent.server.task_events import send_json

        class _OkWS:
            def __init__(self):
                self.sent = []

            async def send_json(self, payload):
                self.sent.append(payload)

        ws = _OkWS()
        assert await send_json(ws, {"type": "ping"}) is True
        assert ws.sent == [{"type": "ping"}]


@pytest.mark.asyncio
class TestPauseResumeStop:
    async def test_pause_no_session(self):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/tasks/current/pause")
            data = resp.json()
            assert data["status"] == "no_session"

    async def test_stop_no_session(self):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/tasks/current/stop")
            data = resp.json()
            assert data["status"] == "no_session"


@pytest.mark.asyncio
class TestWasteReduction:
    def _session(self, llm) -> TaskSession:
        return TaskSession(llm=llm, display=FakeDisplayBackend())

    async def test_empty_storm_short_circuits_second_turn(self, session_retry_sleep):
        from ai_desktop_agent.agent.state import Subtask

        class _Empty(MockLLMProvider):
            def __init__(self):
                super().__init__()
                self.decide_calls = 0

            async def decide_next_action(self, *a, **k):
                self.decide_calls += 1
                raise ValueError("応答が空です")

        llm = _Empty()
        s = self._session(llm)
        sub = Subtask(id="s1", description="d")
        shot = s.display.capture_screen()
        with pytest.raises(ValueError):
            await s.selection.decide_action(sub, shot)
        assert llm.decide_calls == 6  # 初回は従来通り上限まで吸収
        with pytest.raises(ValueError):
            await s.selection.decide_action(sub, shot)
        assert llm.decide_calls == 6 + 2  # 連続失敗時は早期打切り
        assert s._consec_empty_decides == 2
        assert [call.args for call in session_retry_sleep.await_args_list] == [
            (2.0,),
            (4.0,),
            (6.0,),
            (8.0,),
            (10.0,),
            (2.0,),
        ]

    async def test_success_resets_empty_counter(self, session_retry_sleep):
        from ai_desktop_agent.actions.primitives import Action, ActionType
        from ai_desktop_agent.agent.llm.types import ActionDecision
        from ai_desktop_agent.agent.state import Subtask

        class _Flaky(MockLLMProvider):
            def __init__(self):
                super().__init__()
                self.n = 0

            async def decide_next_action(self, *a, **k):
                self.n += 1
                if self.n == 1:
                    raise ValueError("応答が空です")
                return ActionDecision(
                    action=Action(action_type=ActionType.WAIT, params={"seconds": 0.1}),
                    expected_effect="e",
                    confidence=0.9,
                    reasoning="r",
                )

        llm = _Flaky()
        s = self._session(llm)
        s._consec_empty_decides = 1
        sub = Subtask(id="s1", description="d")
        # 前回失敗扱いのため最大2試行。1回失敗→2回目成功で復帰する
        out = await s.selection.decide_action(sub, s.display.capture_screen())
        assert out.action.action_type == ActionType.WAIT
        assert s._consec_empty_decides == 0
        session_retry_sleep.assert_awaited_once_with(2.0)

    async def test_wait_action_skips_post_sleep(self, executor_sleep, session_retry_sleep):
        from ai_desktop_agent.actions.primitives import Action, ActionType
        from ai_desktop_agent.agent.llm.types import ActionDecision
        from ai_desktop_agent.agent.state import Goal, Subtask

        llm = MockLLMProvider(
            decide_result=ActionDecision(
                action=Action(action_type=ActionType.WAIT, params={"seconds": 0.1}),
                expected_effect="e",
                confidence=0.9,
                reasoning="r",
            )
        )
        s = self._session(llm)
        s.loop.start(Goal(description="g"))
        s.loop.understanding_done()
        s.loop.plan_ready([Subtask(id="s1", description="d")])
        await s.execution.run()
        executor_sleep.assert_awaited_once_with(0.1)
        session_retry_sleep.assert_not_awaited()

    async def test_still_wait_quick_on_stable(self, executor_sleep):
        from ai_desktop_agent.actions.executor import ActionExecutor

        display = FakeDisplayBackend()
        frame = await ActionExecutor(display).wait_for_still(5.0)
        assert frame.frame_number == display.screenshots_taken == 3
        assert [call.args for call in executor_sleep.await_args_list] == [(0.2,), (0.2,)]
