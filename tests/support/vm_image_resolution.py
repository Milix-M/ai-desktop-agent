from types import SimpleNamespace

import pytest

from ai_desktop_agent.server.vm_pool import COMPOSE_SERVICE_LABEL, VmPool
from tests.support.docker_fakes import _FakeContainer, _FakeDocker

SOURCE = "sha256:" + "a" * 64


PROFILES = {
    "container": ("desktop", "DESKTOP_IMAGE_REF", "ai-desktop-agent-desktop:latest"),
    "qemu": ("vm", "VM_IMAGE_REF", "ai-desktop-agent-vm:latest"),
    "android": ("android", "ANDROID_IMAGE_REF", "ai-desktop-agent-android:latest"),
}


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "ai-desktop-agent")
    monkeypatch.setenv("VM_HOST_DIR", str(tmp_path))
    monkeypatch.setenv("ALLOW_TCG_VM", "true")
    monkeypatch.setenv("USE_KVM", "false")
    for _, variable, _ in PROFILES.values():
        monkeypatch.delenv(variable, raising=False)
    directory = tmp_path / "android"
    directory.mkdir()
    (directory / "android-x86_64.iso").write_bytes(b"fixture ISO")
    client = _FakeDocker()
    pool = VmPool(
        client=client,
        state_file=tmp_path / "vms.json",
        overlays_dir=str(tmp_path / "overlays"),
    )

    def prepare(kind, *, with_source=True):
        service, _, _ = PROFILES[kind]
        primary = _FakeContainer(
            f"ai-desktop-agent-{service}-1", labels={COMPOSE_SERVICE_LABEL: service}
        )
        primary.attrs["Image"] = SOURCE
        primary.image = SimpleNamespace(attrs={"RepoTags": ["shared-source:latest"]})
        if with_source:
            client.containers.items.append(primary)
        return pool, client, primary

    return prepare
