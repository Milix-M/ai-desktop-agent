from unittest.mock import Mock

import pytest
from docker.errors import APIError

from ai_desktop_agent.server.vm_pool import VmPool
from ai_desktop_agent.server.workspace_migration import WorkspaceUpgrade
from tests.support.docker_fakes import _FakeContainer, _FakeDocker
from tests.support.workspaces import archive_bytes


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "ai-desktop-agent")
    client = _FakeDocker()
    source = _FakeContainer(
        "ai-desktop-agent-desktop-1", labels={"com.docker.compose.service": "desktop"}
    )
    client.containers.items.append(source)

    def pause():
        source.status = "paused"

    def unpause():
        if source.status != "paused":
            raise APIError("container is not paused")
        source.status = "running"

    def capture(*_args, **_kwargs):
        assert source.status in {"paused", "exited", "created"}
        return iter([archive_bytes()]), {}

    source.pause = Mock(side_effect=pause)
    source.unpause = Mock(side_effect=unpause)
    source.get_archive = Mock(side_effect=capture)
    pool = VmPool(client=client, state_file=tmp_path / "vms.json")
    return WorkspaceUpgrade(pool, tmp_path), source, client
