"""タスク永続化（store + 履歴API）のテスト。"""

import json

import pytest
from httpx import ASGITransport

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.state import Goal, Subtask
from ai_desktop_agent.server import app as server_app
from ai_desktop_agent.server import backend_runtime, vm_access
from ai_desktop_agent.server.persistence import StorageError
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import ACTIVE_STATES, TaskRecord, TaskStore
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from tests.http import AuthenticatedClient as AsyncClient


@pytest.fixture
def store(tmp_path):
    return TaskStore(root=tmp_path / "data")


def _record(task_id="abc123") -> TaskRecord:
    from ai_desktop_agent.server.store import StoredAction

    return TaskRecord(
        id=task_id,
        instruction="テスト指示",
        state="completed",
        success=True,
        actions=[
            StoredAction(
                action_type="left_click",
                params={"x": 1, "y": 2},
                description="左クリック",
                success=True,
            )
        ],
    )


class TestTaskStore:
    def test_save_and_load(self, store):
        store.save(_record())
        rec = store.load("abc123")
        assert rec is not None
        assert rec.instruction == "テスト指示"
        assert rec.actions[0].params == {"x": 1, "y": 2}

    def test_load_missing_returns_none(self, store):
        assert store.load("nope") is None

    def test_list_newest_first(self, store):
        store.save(_record("old"))
        store.save(_record("new"))
        ids = [r.id for r in store.list()]
        assert ids == ["new", "old"]

    def test_unbound_history_remains_browsable_without_becoming_current_vm_state(self, tmp_path):
        store = TaskStore(tmp_path)
        for task_id, vm_id, order in [
            ("older", "desktop", 1),
            ("another-vm", "vm", 2),
            ("current", "desktop", 3),
            ("legacy-unbound", None, 4),
        ]:
            record = _record(task_id)
            record.vm_id = vm_id
            record.session_order = order
            store.save(record)
        reopened = TaskStore(tmp_path)
        expected = ["legacy-unbound", "current", "another-vm", "older"]
        assert [record.id for record in reopened.list(limit=None)] == expected
        assert [record.id for record in reopened.list(limit=2)] == expected[:2]
        assert [item["id"] for item in reopened.summaries()] == expected
        assert [(item["vm_id"], item["id"]) for item in reopened.latest_per_vm()] == [
            ("desktop", "current"),
            ("vm", "another-vm"),
        ]
        assert reopened.load("legacy-unbound").actions[0].params == {"x": 1, "y": 2}

    def test_mark_interrupted(self, store):
        rec = _record("run1")
        rec.state = "executing"
        store.save(rec)
        store.save(_record("done1"))
        assert store.mark_interrupted() == 1
        assert store.load("run1").state == "interrupted"
        assert store.load("run1").success is False
        assert store.load("done1").state == "completed"

    def test_interrupt_preserves_extensions_and_repairs_partial_admission(self, store):
        from ai_desktop_agent.server.submissions import key_digest, task_id_for

        digest = key_digest("interrupted-receipt")
        task_id = task_id_for(digest)
        original = {
            "id": task_id,
            "instruction": "旧版の履歴",
            "state": "executing",
            "revision": 3,
            "created_at": 123,
            "updated_at": 124,
            "request_digest": digest,
            "request_fingerprint": "b" * 64,
            "state_history": [{"state": "executing", "vendor_extra": ["version", 2]}],
            "subtasks": [{"id": "old", "description": "保存"}],
        }
        path = store._dir / f"{task_id}.json"
        path.write_text(json.dumps(original), encoding="utf-8")
        assert store.mark_interrupted() == 1
        restored = json.loads(path.read_text())
        assert restored == {
            **original,
            "state": "interrupted",
            "success": False,
            "updated_at": restored["updated_at"],
            "revision": 4,
        }
        assert restored["updated_at"] > original["updated_at"]
        assert store._read_receipt(digest)["task_id"] == task_id
        assert store.load(task_id).state == "interrupted"

    @pytest.mark.parametrize("invalid", ["action", "depth", "state", "duplicate-json-key"])
    def test_invalid_update_cannot_replace_a_readable_record(self, store, invalid):
        original = _record()
        store.save(original)
        path = store._dir / f"{original.id}.json"
        saved = path.read_bytes()
        replacement = _record()
        if invalid == "action":
            replacement.actions[0].success = "false"
        elif invalid == "state":
            replacement.state = "unsupported"
        elif invalid == "duplicate-json-key":
            replacement.goal = {1: "first", "1": "second"}
        else:
            for _ in range(70):
                replacement.goal = {"nested": replacement.goal}
        with pytest.raises(StorageError):
            store.save(replacement)
        assert path.read_bytes() == saved
        assert store.load(original.id).actions[0].success is True

    def test_active_states_covered(self):
        assert {"executing", "verifying", "recovering", "paused"} <= ACTIVE_STATES


class TestSessionPersistence:
    @pytest.mark.asyncio
    async def test_run_persists_record(self, tmp_path):
        store = TaskStore(root=tmp_path / "data")
        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend(), store=store)
        await session.run("永続化テスト")
        rec = store.load(session.id)
        assert rec is not None
        assert rec.instruction == "永続化テスト"
        assert rec.state == "completed"

    def test_snapshot_without_store(self):
        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
        session.loop.start(Goal(description="x"))
        rec = session.snapshot()
        assert rec.instruction == ""
        assert rec.state == "understanding"


@pytest.fixture
def _hist_app(tmp_path):
    from ai_desktop_agent.server.vm_pool import VmInfo

    backend_runtime.active_session = None
    backend_runtime.sessions = {}
    backend_runtime.store = TaskStore(root=tmp_path / "data")
    orig = backend_runtime.create_session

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
    orig_connect = vm_access.connect_vm_display
    vm_access.connect_vm_display = lambda vm: FakeDisplayBackend()
    backend_runtime.create_session = lambda display: TaskSession(
        llm=MockLLMProvider(), display=FakeDisplayBackend(), store=backend_runtime.store
    )
    yield
    backend_runtime.active_session = None
    backend_runtime.sessions = {}
    backend_runtime.create_session = orig
    backend_runtime.store = None
    backend_runtime.pool = None
    vm_access.connect_vm_display = orig_connect


@pytest.mark.asyncio
class TestHistoryEndpoints:
    async def test_empty_history(self, _hist_app):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/tasks")
            assert resp.status_code == 200
            assert resp.json() == []

    async def test_history_after_task(self, _hist_app):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await client.post("/tasks", json={"instruction": "履歴テスト"})
            # バックグラウンドタスクの完了を待ってから履歴を確認
            session = backend_runtime.active_session
            assert session is not None
            await session._task
            resp = await client.get("/tasks")
            assert resp.status_code == 200
            items = resp.json()
            assert len(items) == 1
            assert items[0]["instruction"] == "履歴テスト"

            detail = await client.get(f"/tasks/{items[0]['id']}")
            assert detail.status_code == 200
            assert detail.json()["instruction"] == "履歴テスト"

    async def test_current_falls_back_to_latest(self, _hist_app):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await client.post("/tasks", json={"instruction": "フォールバック"})
            session = backend_runtime.active_session
            assert session is not None
            await session._task
            backend_runtime.active_session = None  # 再起動を模擬
            resp = await client.get("/tasks/current")
            assert resp.status_code == 200
            data = resp.json()
            assert data["is_running"] is False
            assert data["state"] == "completed"

    async def test_detail_404(self, _hist_app):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/tasks/does-not-exist")
            assert resp.status_code == 404

    async def test_snapshot_action_serialization(self):
        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
        session.loop.start(Goal(description="g"))
        session.loop.understanding_done()
        session.loop.plan_ready([Subtask(id="s1", description="d")])
        session.loop.record_action(
            Action(action_type=ActionType.LEFT_CLICK, params={"x": 1, "y": 2}), True
        )
        rec = session.snapshot()
        assert rec.actions[0].action_type == "left_click"
        assert rec.subtasks[0]["id"] == "s1"


class TestDeleteTask:
    def test_delete_removes_file(self, tmp_path):
        from ai_desktop_agent.server.store import TaskStore

        store = TaskStore(root=tmp_path / "data")
        store.save(_record("del1"))
        assert store.delete("del1") is True
        assert store.load("del1") is None
        assert store.delete("del1") is False

    @pytest.mark.asyncio
    async def test_delete_endpoint(self, _hist_app):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await client.post("/tasks", json={"instruction": "消す"})
            session = backend_runtime.active_session
            assert session is not None
            await session._task
            task_id = session.id
            backend_runtime.active_session = None
            resp = await client.delete(f"/tasks/{task_id}")
            assert resp.status_code == 200
            assert (await client.get("/tasks")).json() == []
            resp2 = await client.delete(f"/tasks/{task_id}")
            assert resp2.status_code == 404


class TestSubtaskProgress:
    def test_snapshot_carries_index(self, tmp_path):
        from ai_desktop_agent.agent.llm.mock import MockLLMProvider
        from ai_desktop_agent.agent.state import Goal, Subtask
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.server.store import TaskStore
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        store = TaskStore(root=tmp_path / "data")
        session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend(), store=store)
        session.loop.start(Goal(description="g"))
        session.loop.understanding_done()
        session.loop.plan_ready(
            [Subtask(id="s1", description="a"), Subtask(id="s2", description="b")]
        )
        rec = session.snapshot()
        assert rec.current_subtask_index == 0
        assert [s["id"] for s in rec.subtasks] == ["s1", "s2"]
        store.save(rec)
        d = store.load(rec.id).to_dict()
        assert d["current_subtask_index"] == 0
        assert len(d["subtasks"]) == 2

    @pytest.mark.asyncio
    async def test_current_includes_subtasks(self, _hist_app):
        transport = ASGITransport(app=server_app.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await client.post("/tasks", json={"instruction": "進捗テスト"})
            session = backend_runtime.active_session
            assert session is not None
            await session._task
            resp = await client.get("/tasks/current")
            data = resp.json()
            assert data["subtasks"][0]["description"] == "進捗テスト"
            assert data["state"] == "completed"
            assert data["current_subtask_index"] == len(data["subtasks"]) == 1


class TestTokenPersistence:
    def test_snapshot_carries_tokens(self, tmp_path):
        from unittest.mock import patch

        from ai_desktop_agent.agent.state import Goal
        from ai_desktop_agent.server.session import TaskSession
        from ai_desktop_agent.server.store import TaskStore
        from ai_desktop_agent.vm.fake import FakeDisplayBackend

        with patch(
            "ai_desktop_agent.agent.llm.openai_compat_provider.AsyncOpenAI",
            autospec=True,
        ):
            from ai_desktop_agent.agent.llm.openai_compat_provider import (
                OpenAICompatProvider,
            )

            llm = OpenAICompatProvider(api_key="k")
        llm.total_prompt_tokens = 1000
        llm.total_completion_tokens = 200
        llm.call_count = 5
        session = TaskSession(llm=llm, display=FakeDisplayBackend())
        session.loop.start(Goal(description="g"))
        rec = session.snapshot()
        assert (rec.prompt_tokens, rec.completion_tokens, rec.llm_calls) == (1000, 200, 5)
        store = TaskStore(root=tmp_path / "data")
        store.save(rec)
        d = store.load(rec.id).to_dict()
        assert d["prompt_tokens"] == 1000


@pytest.mark.parametrize(
    "contents", ["[]", '{"prompt_tokens":"invalid"}', "null", '{"actions":false}']
)
def test_invalid_record_does_not_break_history_listing(tmp_path, contents):
    store = TaskStore(tmp_path)
    (store._dir / "invalid.json").write_text(contents)
    store.save(TaskRecord("valid", "文書を保存する", "completed", success=True))
    assert [record.id for record in store.list()] == ["valid"]


def test_task_ids_cannot_escape_the_history_directory(tmp_path):
    store = TaskStore(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text('{"id":"outside"}')
    assert store.load("../outside") is None
    assert store.delete("../outside") is False
    assert outside.exists()
    with pytest.raises(ValueError):
        store.save(TaskRecord("../outside", "文書を保存する", "completed"))
