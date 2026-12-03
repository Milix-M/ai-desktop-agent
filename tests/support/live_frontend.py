import os

import pytest

from tests.support.smoke_container import smoke_container


@pytest.fixture
def frontend():
    if url := os.environ.get("FRONTEND_SMOKE_URL"):
        yield url
        return
    image = os.environ.get("FRONTEND_SMOKE_IMAGE", "ai-desktop-agent-frontend-smoke")
    with smoke_container(image, timeout=15, ports={"3000/tcp": ("127.0.0.1", None)}) as container:
        container.reload()
        port = container.attrs["NetworkSettings"]["Ports"]["3000/tcp"][0]["HostPort"]
        yield f"http://127.0.0.1:{port}"
