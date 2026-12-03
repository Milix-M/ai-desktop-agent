import contextlib
import os
import time
import uuid

import docker
import pytest

from ai_desktop_agent.vm.vnc_client import VNCClient


@pytest.fixture(scope="session")
def vnc_runtime():
    yield
    VNCClient.shutdown_runtime()


@pytest.fixture(scope="module")
def desktop(vnc_runtime):
    client = docker.from_env(timeout=10)
    image = os.environ.get("DESKTOP_SMOKE_IMAGE", "ai-desktop-agent-desktop-smoke")
    owner = uuid.uuid4().hex
    container = None
    try:
        container = client.containers.run(
            image,
            detach=True,
            ports={"5900/tcp": ("127.0.0.1", None)},
            shm_size="1g",
            labels={"ai-desktop-agent.smoke": owner},
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            container.reload()
            health = container.attrs.get("State", {}).get("Health", {}).get("Status")
            if health == "healthy":
                yield container
                return
            if container.status == "exited":
                pytest.fail(container.logs().decode())
            time.sleep(0.5)
        pytest.fail("VNC did not become healthy: " + container.logs().decode())
    finally:
        try:
            # Docker may accept creation before its HTTP response is lost.
            owned = (
                [container]
                if container is not None
                else client.containers.list(
                    all=True, filters={"label": "ai-desktop-agent.smoke=" + owner}
                )
            )
            for item in owned:
                with contextlib.suppress(docker.errors.NotFound):
                    item.remove(force=True)
        finally:
            client.close()
