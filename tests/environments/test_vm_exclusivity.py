import asyncio
from types import SimpleNamespace

from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.server import (
    api_models,
    backend_runtime,
    task_submission,
    vm_access,
    vm_locks,
)
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.vm.fake import FakeDisplayBackend


class WaitingLLM(MockLLMProvider):
    async def understand_instruction(self, *args, **kwargs):
        await asyncio.Event().wait()


async def test_interleaved_and_concurrent_submissions_keep_one_task_per_vm(monkeypatch):
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "vm_operations", vm_locks.AsyncKeyedLocks())
    monkeypatch.setattr(backend_runtime, "active_session", None)
    monkeypatch.setattr(vm_access, "resolve_vm", lambda vm_id: SimpleNamespace(id=vm_id))
    monkeypatch.setattr(vm_access, "connect_vm_display", lambda vm: FakeDisplayBackend())
    monkeypatch.setattr(
        backend_runtime,
        "create_session",
        lambda display: TaskSession(llm=WaitingLLM(), display=display),
    )
    try:
        for vm_id in ["A", "B", "A"]:
            await task_submission.submit_task(
                api_models.CreateTaskRequest(instruction="test", vm_id=vm_id)
            )
            await asyncio.sleep(0)
        running = [s.vm_id for s in backend_runtime.sessions.values() if s.is_running]
        assert sorted(running) == ["A", "B"]
        await asyncio.gather(
            *(
                task_submission.submit_task(
                    api_models.CreateTaskRequest(instruction="test", vm_id="A")
                )
                for _ in range(3)
            )
        )
        assert sum(s.vm_id == "A" and s.is_running for s in backend_runtime.sessions.values()) == 1
    finally:
        sessions = list(backend_runtime.sessions.values())
        for s in sessions:
            s.stop()
        await asyncio.gather(*(s._task for s in sessions), return_exceptions=True)
