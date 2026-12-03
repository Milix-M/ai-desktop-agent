import os
import time

import pytest

from ai_desktop_agent.vm.vnc_client import VNCClient
from tests.support.smoke_container import smoke_container


@pytest.fixture(scope="session")
def vnc_runtime():
    yield
    VNCClient.shutdown_runtime()


@pytest.fixture(scope="module")
def desktop(vnc_runtime):
    image = os.environ.get("DESKTOP_SMOKE_IMAGE", "ai-desktop-agent-desktop-smoke")
    with smoke_container(
        image, timeout=10, ports={"5900/tcp": ("127.0.0.1", None)}, shm_size="1g"
    ) as container:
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
