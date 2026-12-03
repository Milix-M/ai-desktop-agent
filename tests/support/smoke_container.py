"""Own a test container even when the daemon loses the creation response."""

from contextlib import contextmanager, suppress
from uuid import uuid4

import docker


@contextmanager
def smoke_container(image, *, timeout, **options):
    client = docker.from_env(timeout=timeout)
    owner = uuid4().hex
    label = "ai-desktop-agent.smoke"
    container = None
    try:
        container = client.containers.run(image, detach=True, labels={label: owner}, **options)
        yield container
    finally:
        try:
            owned = (
                [container]
                if container is not None
                else client.containers.list(all=True, filters={"label": f"{label}={owner}"})
            )
            for item in owned:
                with suppress(docker.errors.NotFound):
                    item.remove(force=True)
        finally:
            client.close()
