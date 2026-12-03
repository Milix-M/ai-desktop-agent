"""Find Docker containers belonging to this Compose project."""

from __future__ import annotations

import logging
import os
import socket
from functools import wraps
from typing import Any

from ai_desktop_agent.server.docker_discovery import (
    container_labels,
    refresh_existing,
)
from ai_desktop_agent.server.networks import (
    LABEL_PROJECT,
    LABEL_VM_ID,
    EnvironmentNetworks,
)
from ai_desktop_agent.server.persistence import (
    StorageError,
)
from ai_desktop_agent.server.vm_control import DockerUnavailableError
from ai_desktop_agent.server.vm_metadata import VmMetadata

logger = logging.getLogger(__name__)
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"


def _discovery_operation(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (DockerUnavailableError, StorageError):
            raise
        except Exception as error:
            raise DockerUnavailableError(
                "作業環境を確認できません。Dockerの状態と権限を確認してください"
            ) from error

    return guarded


class VmDiscovery:
    def __init__(self, metadata: VmMetadata):
        self.metadata = metadata

    @staticmethod
    def project_name(docker: Any) -> str:
        project = os.environ.get("COMPOSE_PROJECT_NAME")
        if not project:
            try:
                backend = docker.containers.get(socket.gethostname())
                project = container_labels(backend).get("com.docker.compose.project")
            except Exception:
                pass
        return project or "ai-desktop-agent"

    @_discovery_operation
    def fixed_containers(self, docker: Any, service: str) -> list[Any]:
        """Find fixed services only in this backend's Compose project."""
        project = self.project_name(docker)
        candidates = docker.containers.list(
            all=True,
            filters={
                "label": [
                    f"{COMPOSE_SERVICE_LABEL}={service}",
                    f"com.docker.compose.project={project}",
                ]
            },
            sparse=True,
        )
        owned = (
            c
            for c in candidates
            if container_labels(c).get("com.docker.compose.project") == project
        )
        return [
            c
            for c in refresh_existing(owned)
            if container_labels(c).get("com.docker.compose.project") == project
        ]

    @_discovery_operation
    def dynamic_containers(self, docker: Any, vm_id: str | None = None) -> list[Any]:
        label = LABEL_VM_ID if vm_id is None else f"{LABEL_VM_ID}={vm_id}"
        candidates = docker.containers.list(all=True, filters={"label": label}, sparse=True)
        project = self.project_name(docker)
        states = self.metadata.load_all()
        network = self.backend_network(docker)

        def owned(container):
            labels = container_labels(container)
            owner = labels.get(LABEL_PROJECT)
            if owner is not None:
                return owner == project
            # Legacy containers have no owner label. Require this store's allocation
            # AND this backend's network; a shared Docker daemon alone proves nothing.
            nets = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
            if labels.get(LABEL_VM_ID) in states and network and network in nets:
                return True
            vm_key = labels.get(LABEL_VM_ID, "")
            isolated = (states.get(vm_key) or {}).get("isolated_network")
            manager = EnvironmentNetworks(docker, project)
            return bool(
                isolated
                and isolated in nets
                and isolated == manager.name_for(vm_key)
                and manager.owned(docker.networks.get(isolated), vm_key)
            )

        # Network membership is mutable: verify legacy ownership again after inspection.
        candidates = (container for container in candidates if owned(container))
        return [container for container in refresh_existing(candidates) if owned(container)]

    @staticmethod
    def pick_fixed(candidates: list, service: str) -> Any | None:
        """固定サービスのコンテナを1つ選ぶ。

        同一ラベルを持つ手動コンテナが混ざると影武者になる
        （例: android-nowiz が android を乗っ取り、VNC接続先が到達不能に）。
        Compose命名（<project>-<service>-Nと旧形式の区切り_）を優先し、
        なければ先頭を返す。
        """
        if not candidates:
            return None
        for c in candidates:
            project = container_labels(c).get("com.docker.compose.project", "ai-desktop-agent")
            name = getattr(c, "name", "")
            for separator in ("-", "_"):
                prefix = f"{project}{separator}{service}{separator}"
                if (
                    name.startswith(prefix)
                    and name[len(prefix) :].isascii()
                    and name[len(prefix) :].isdigit()
                ):
                    return c
        return candidates[0]

    def backend_network(self, docker: Any) -> str | None:
        """backend自身が属するネットワーク名。なければ None。"""
        try:
            hostname = socket.gethostname()
            me = docker.containers.get(hostname)
            nets = (me.attrs.get("NetworkSettings") or {}).get("Networks") or {}
            preferred = os.environ.get(
                "AGENT_MANAGEMENT_NETWORK", f"{self.project_name(docker)}_default"
            )
            if preferred in nets:
                return preferred
            if nets:
                return sorted(nets)[0]
        except Exception:
            logger.debug("所属ネットワーク検出に失敗", exc_info=True)
        return os.environ.get("BACKEND_NETWORK")
