import os
import uuid

import docker
import pytest


@pytest.fixture
def frontend():
    if url := os.environ.get("FRONTEND_SMOKE_URL"):
        yield url
        return
    client = docker.from_env(timeout=15)
    container = client.containers.run(
        os.environ.get("FRONTEND_SMOKE_IMAGE", "ai-desktop-agent-frontend-smoke"),
        detach=True,
        ports={"3000/tcp": ("127.0.0.1", None)},
        labels={"ai-desktop-agent.test": "browser-handoff-" + uuid.uuid4().hex},
    )
    try:
        container.reload()
        port = container.attrs["NetworkSettings"]["Ports"]["3000/tcp"][0]["HostPort"]
        yield f"http://127.0.0.1:{port}"
    finally:
        container.remove(force=True)
        client.close()
