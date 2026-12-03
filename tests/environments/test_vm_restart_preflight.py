"""Check restart eligibility before interrupting work on the selected environment."""

import pytest
from httpx import ASGITransport

from ai_desktop_agent.server import app as server
from ai_desktop_agent.server import backend_runtime, vm_access
from ai_desktop_agent.server.vm_control import VmController
from tests.http import AuthenticatedClient
from tests.support.docker_fakes import _FakeContainer, _FakeDocker


@pytest.mark.parametrize(
    "target,kind", [("vm", "qemu"), ("desktop", "container"), ("desk-owned", "container")]
)
async def test_restart_without_kvm_stops_work_only_for_an_eligible_target(
    monkeypatch, target, kind
):
    monkeypatch.setenv("USE_KVM", "false")
    monkeypatch.delenv("ALLOW_TCG_VM", raising=False)
    labels = (
        {"com.docker.compose.service": target}
        if target in {"desktop", "vm"}
        else {"ai-desktop-agent.vm-id": target, "ai-desktop-agent.kind": kind}
    )
    container = _FakeContainer("explicit-container", labels=labels)
    client = _FakeDocker()
    client.containers.items.append(container)
    controller = VmController(container_name=container.name, client=client)
    monkeypatch.setattr(controller, "_qmp_status", lambda: None)
    monkeypatch.setattr(backend_runtime, "vm_controller", lambda: controller)
    stopped = []

    async def stop(vm_id):
        stopped.append(vm_id)

    monkeypatch.setattr(vm_access, "stop_sessions_for_vm", stop)
    async with AuthenticatedClient(
        transport=ASGITransport(app=server.app), base_url="http://test"
    ) as api:
        response = await api.post("/vm/restart")
    assert response.status_code == (409 if kind == "qemu" else 200), response.text
    assert stopped == ([] if kind == "qemu" else [target])
    assert container.restarted is (kind == "container")
