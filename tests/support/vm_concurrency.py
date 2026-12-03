import threading

import pytest

from ai_desktop_agent.server import backend_runtime, vm_locks
from ai_desktop_agent.server.vm_control import VmController
from ai_desktop_agent.server.vm_pool import VmPool
from tests.support.docker_fakes import _FakeContainer, _FakeDocker


@pytest.fixture
def slow_creation(tmp_path, monkeypatch):
    monkeypatch.setenv("USE_KVM", "true")
    monkeypatch.setenv("ALLOW_TCG_VM", "false")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "ai-desktop-agent")
    monkeypatch.setenv("VM_HOST_DIR", str(tmp_path))
    monkeypatch.delenv("VM_CONTAINER_NAME", raising=False)
    client = _FakeDocker()
    for service in ("vm", "desktop"):
        container = _FakeContainer(
            "ai-desktop-agent-" + service + "-1",
            labels={"com.docker.compose.service": service},
        )
        container.attrs["State"]["Running"] = True
        client.containers.items.append(container)
    pool = VmPool(client=client, state_file=tmp_path / "vms.json", overlays_dir=str(tmp_path))
    controller = VmController(client=client)
    monkeypatch.setattr(controller, "_qmp_status", lambda: None)
    entered, release = threading.Event(), threading.Event()
    identifiers = []

    def copy(vm_id, *, image=None):
        assert image is not None
        identifiers.append(vm_id)
        entered.set()
        assert release.wait(10), "test did not release the controlled disk copy"
        return str(tmp_path / vm_id / "disk.qcow2")

    monkeypatch.setattr(pool, "_create_overlay", copy)
    monkeypatch.setattr(backend_runtime, "get_pool", lambda: pool)
    monkeypatch.setattr(backend_runtime, "vm_controller", lambda: controller)
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    monkeypatch.setattr(backend_runtime, "vm_operations", vm_locks.AsyncKeyedLocks())
    yield pool, client, entered, release, identifiers
    release.set()
