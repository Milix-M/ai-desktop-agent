import asyncio
from types import SimpleNamespace

import pytest
from httpx import ASGITransport

from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.server import app as server
from ai_desktop_agent.server import backend_runtime, vm_access, vm_locks
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskStore
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from tests.http import AuthenticatedClient


@pytest.fixture
async def snapshot_server(tmp_path, monkeypatch, session_retry_sleep):
    store = TaskStore(tmp_path)
    made = []
    monkeypatch.setattr(backend_runtime, "store", store)
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    monkeypatch.setattr(backend_runtime, "vm_operations", vm_locks.AsyncKeyedLocks())
    monkeypatch.setattr(backend_runtime, "android_provisioner", None)
    monkeypatch.setattr(vm_access, "resolve_vm", lambda vm: SimpleNamespace(id=vm))
    monkeypatch.setattr(vm_access, "connect_vm_display", lambda _: FakeDisplayBackend())

    def create(display):
        ready, finish = asyncio.Event(), asyncio.Event()

        class WaitingModel(MockLLMProvider):
            async def decide_next_action(self, *args, **kwargs):
                ready.set()
                await finish.wait()
                return await super().decide_next_action(*args, **kwargs)

        session = TaskSession(llm=WaitingModel(), display=display, store=store, decision=None)
        session.ready, session.finish = ready, finish
        made.append(session)
        return session

    monkeypatch.setattr(backend_runtime, "create_session", create)
    async with AuthenticatedClient(
        transport=ASGITransport(app=server.app), base_url="http://test"
    ) as api:

        async def start(vm):
            response = await api.post("/tasks", json={"instruction": "保存する", "vm_id": vm})
            assert response.status_code == 200
            session = made[-1]
            await asyncio.wait_for(session.ready.wait(), 2)
            return session

        try:
            yield store, api, start
        finally:
            for session in made:
                session.stop()
            await asyncio.gather(*(s._task for s in made if s._task), return_exceptions=True)
