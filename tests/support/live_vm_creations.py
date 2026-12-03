import asyncio
import errno
import os
import uuid

import docker
import httpx
import pytest

from ai_desktop_agent.server.networks import LABEL_PROJECT, LABEL_VM_ID


class CreationProject:
    def __init__(self, root):
        self.root = root
        self.client = docker.from_env(timeout=15)
        self.project = "creation-jobs-smoke-" + uuid.uuid4().hex[:10]
        self.labels = {LABEL_PROJECT: self.project, "com.docker.compose.project": self.project}
        self.image = os.environ.get("BACKEND_SMOKE_IMAGE", "ai-desktop-agent-backend-smoke")
        self.desktop = os.environ.get("DESKTOP_SMOKE_IMAGE", "ai-desktop-agent-desktop-smoke")
        self.runtime = os.environ.get("QMP_SMOKE_IMAGE", "ai-desktop-agent-qmp-smoke")
        self.control = self.client.networks.create(
            self.project + "_default", driver="bridge", labels=self.labels
        )
        (root / "data").mkdir(mode=0o700)
        (root / "vm").mkdir()
        self.key = "creation-smoke-key-" + uuid.uuid4().hex
        self.backend = None
        self.url = ""

    def spawn_backend(self):
        return self.client.containers.run(
            self.image,
            detach=True,
            network=self.control.name,
            networking_config={self.control.name: {"GwPriority": 1}},
            cap_drop=["NET_RAW"],
            labels={**self.labels, "com.docker.compose.service": "backend"},
            ports={"8081/tcp": ("127.0.0.1", None)},
            environment={
                "COMPOSE_PROJECT_NAME": self.project,
                "AGENT_ACCESS_TOKEN": self.key,
                "LLM_PROVIDER": "mock",
                "ANDROID_PROVISION": "0",
                "USE_KVM": "false",
                "ALLOW_TCG_VM": "true",
                "VM_IMAGE_REF": self.runtime,
                "DESKTOP_IMAGE_REF": self.desktop,
            },
            volumes={
                "/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
                str(self.root / "data"): {"bind": "/app/data", "mode": "rw"},
                str(self.root / "vm"): {"bind": "/vm", "mode": "rw"},
            },
        )

    async def boot(self):
        self.backend = self.spawn_backend()
        self.backend.reload()
        port = self.backend.attrs["NetworkSettings"]["Ports"]["8081/tcp"][0]["HostPort"]
        self.url = f"http://127.0.0.1:{port}"
        async with self.api() as api:
            for _ in range(150):
                try:
                    if (await api.get("/health")).status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                self.backend.reload()
                if self.backend.status == "exited":
                    break
                await asyncio.sleep(0.1)
        pytest.fail(self.backend.logs().decode(errors="replace"))

    def api(self):
        return httpx.AsyncClient(
            base_url=self.url, headers={"Authorization": "Bearer " + self.key}, timeout=15
        )

    async def replace_backend(self):
        self.backend.remove(force=True)
        await self.boot()

    def targets(self, vm_id):
        return self.client.containers.list(
            all=True,
            sparse=True,
            filters={"label": [f"{LABEL_PROJECT}={self.project}", f"{LABEL_VM_ID}={vm_id}"]},
        )

    async def writer_for_copy(self):
        path = self.root / "vm/desktop.qcow2"
        for _ in range(150):
            try:
                return os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as error:
                if error.errno != errno.ENXIO:
                    raise
            await asyncio.sleep(0.05)
        pytest.fail("the controlled copy never opened the FIFO")

    def close(self):
        try:
            for container in self.client.containers.list(
                all=True, filters={"label": f"{LABEL_PROJECT}={self.project}"}
            ):
                container.remove(force=True)
            for network in self.client.networks.list(
                filters={"label": f"{LABEL_PROJECT}={self.project}"}
            ):
                network.remove()
            for volume in self.client.volumes.list(
                filters={"label": f"{LABEL_PROJECT}={self.project}"}
            ):
                volume.remove()
            self.client.containers.run(
                self.image,
                entrypoint=["python3", "-c"],
                command=[
                    "from pathlib import Path; import shutil; "
                    "[(shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()) "
                    "for p in Path('/cleanup').iterdir()]"
                ],
                network_mode="none",
                cap_drop=["NET_RAW"],
                volumes={str(self.root): {"bind": "/cleanup", "mode": "rw"}},
                labels=self.labels,
                remove=True,
            )
        finally:
            self.client.close()
