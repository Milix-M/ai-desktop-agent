import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import ActionDecision
from ai_desktop_agent.server import android_provision, backend_runtime, vm_access, vm_locks
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskRecord, TaskStore
from ai_desktop_agent.server.vm_pool import VmInfo, VmInstance
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from ai_desktop_agent.vm.vnc_client import VNCClient


class HeldModel(MockLLMProvider):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def decide_next_action(self, *args, **kwargs):
        history = kwargs["action_history"]
        if not history:
            self.entered.set()
            await self.release.wait()
            return ActionDecision(
                Action(ActionType.MOUSE_MOVE, {"x": 8, "y": 9}),
                "inspect the application",
                1.0,
                "move to the visible target",
            )
        return await super().decide_next_action(*args, **kwargs)


@pytest.fixture
def backend(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    store.save(TaskRecord("old-running", "unfinished report", "executing"))
    infos = {
        vm_id: VmInfo(vm_id, vm_id, "running", health="healthy", kind="android", vnc_host=vm_id)
        for vm_id in ["and-first", "and-other"]
    }
    pool = Mock()
    pool.list_vms.side_effect = lambda: list(infos.values())
    pool.get_vm.side_effect = infos.get
    pool.get_instance.side_effect = lambda vm_id: VmInstance(
        info=infos[vm_id], container_id="container-" + vm_id
    )
    pool.instance_id.side_effect = lambda vm_id: "container-" + vm_id
    services, sessions, attempts = [], [], []

    class ObservedSetup(android_provision.AndroidProvisioner):
        complete = False

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            services.append(self)

        def provision_vm(self, host, *, before_execute, cancelled):
            assert before_execute() and not cancelled()
            attempts.append(host)
            return self.complete

    def create(display):
        session = TaskSession(llm=HeldModel(), display=display, store=store, decision=None)
        sessions.append(session)
        return session

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANDROID_PROVISION", "0")  # Run each actual ensure cycle explicitly.
    monkeypatch.setattr(backend_runtime, "pool", pool)
    monkeypatch.setattr(backend_runtime, "store", store)
    monkeypatch.setattr(backend_runtime, "vm_creations", None)
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    monkeypatch.setattr(backend_runtime, "android_provisioner", None)
    monkeypatch.setattr(backend_runtime, "snapshot_readers", {})
    monkeypatch.setattr(backend_runtime, "vm_operations", vm_locks.AsyncKeyedLocks())
    for name in ["state", "action", "error", "complete"]:
        monkeypatch.setattr(backend_runtime, "ws_" + name + "_cbs", [])
    monkeypatch.setattr(backend_runtime, "create_session", create)
    monkeypatch.setattr(vm_access, "connect_vm_display", lambda vm: FakeDisplayBackend())
    monkeypatch.setattr(android_provision, "AndroidProvisioner", ObservedSetup)
    monkeypatch.setattr(VNCClient, "shutdown_runtime", Mock())
    return SimpleNamespace(
        store=store,
        pool=pool,
        services=services,
        sessions=sessions,
        attempts=attempts,
        setup_file=tmp_path / "android-provision.json",
    )
