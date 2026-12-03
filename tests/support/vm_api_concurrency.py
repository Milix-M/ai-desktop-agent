import asyncio

import pytest

from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.server import app as server
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskStore
from ai_desktop_agent.server.vm_pool import VmPool
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from tests.support.docker_fakes import _FakeContainer, _FakeDocker


@pytest.fixture
def environments(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "ai-desktop-agent")
    monkeypatch.setenv("ALLOW_TCG_VM", "true")
    monkeypatch.delenv("VM_CONTAINER_NAME", raising=False)
    client = _FakeDocker()
    for service in ("vm", "desktop"):
        container = _FakeContainer(
            f"ai-desktop-agent-{service}-1",
            labels={"com.docker.compose.service": service},
            health="healthy",
        )
        client.containers.items.append(container)
    pool = VmPool(client=client, state_file=tmp_path / "vms.json")
    monkeypatch.setattr(server, "get_pool", lambda: pool)
    monkeypatch.setattr(server, "_store", TaskStore(tmp_path / "tasks"))
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_active_session", None)
    monkeypatch.setattr(server, "_android_provisioner", None)
    monkeypatch.setattr(server, "_vm_operations", server.AsyncKeyedLocks())
    monkeypatch.setattr(server, "_task_submissions", server.AsyncKeyedLocks())
    monkeypatch.setattr(server, "_connect_vm_display", lambda _: FakeDisplayBackend())
    made = []

    class WaitingLLM(MockLLMProvider):
        async def understand_instruction(self, *args, **kwargs):
            await asyncio.Event().wait()

    def create(display):
        session = TaskSession(llm=WaitingLLM(), display=display, store=server.get_store())
        made.append(session)
        return session

    monkeypatch.setattr(server, "_create_session", create)
    return pool, client, made


async def stop_sessions(made):
    for session in made:
        session.stop()
    await asyncio.gather(*(s._task for s in made if s._task), return_exceptions=True)
