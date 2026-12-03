import asyncio
import hashlib

import pytest

from ai_desktop_agent.server.vm_creations import (
    CreationRecord,
    CreationStore,
    VmCreationService,
    _fingerprint,
)
from ai_desktop_agent.server.vm_pool import ID_PREFIX, VmPool
from tests.support.docker_fakes import _FakeDocker

KEY = "create-retry-0123456789abcdef"


def receipt(key=KEY, state="queued", kind="container"):
    digest = hashlib.sha256(key.encode()).hexdigest()
    return CreationRecord(
        id="creation-" + digest,
        fingerprint=_fingerprint("作業環境", kind),
        vm_id=f"{ID_PREFIX[kind]}-{digest[:24]}",
        name="作業環境",
        kind=kind,
        state=state,
        created_at=1.0,
        updated_at=1.0,
    )


@pytest.fixture
async def managed(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "ai-desktop-agent")
    monkeypatch.setenv("USE_KVM", "true")
    monkeypatch.setenv("ALLOW_TCG_VM", "false")
    monkeypatch.setenv("VM_HOST_DIR", str(tmp_path))
    monkeypatch.setenv("VM_IMAGE_REF", "test-vm-image:latest")
    pool = VmPool(
        client=_FakeDocker(),
        state_file=tmp_path / "vms.json",
        overlays_dir=str(tmp_path / "vm/overlays"),
    )
    service = VmCreationService(pool, CreationStore(tmp_path / "requests"))
    yield service, pool, pool._client
    await service.close()


async def terminal(service, key=KEY, name="作業環境", kind="container"):
    record = await service.submit(key, name, kind)
    async with asyncio.timeout(5):
        result = await service.wait(record.id)
    return result
