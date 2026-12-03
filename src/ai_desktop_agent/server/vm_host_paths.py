"""Resolve backend-visible VM resources to Docker host paths."""

from __future__ import annotations

import os
import socket
from pathlib import Path

from ai_desktop_agent.server.vm_control import DockerUnavailableError

OVERLAYS_DIR = "/vm/overlays"


class _MissingResourceMountError(DockerUnavailableError):
    """No bind was configured; optional Android media can be genuinely absent."""


class VmHostPaths:
    def __init__(self, docker_client, overlays_dir: str):
        self._docker = docker_client
        self.overlays_dir = overlays_dir

    def backend_mounts(self) -> list[dict] | None:
        """None means a host process; inspection failures must not become guessed paths."""
        from docker.errors import NotFound

        try:
            backend = self._docker().containers.get(socket.gethostname())
        except NotFound:
            return None
        except Exception as error:
            raise DockerUnavailableError(
                "保存先を確認できません。Dockerの状態を確認してください"
            ) from error
        return backend.attrs.get("Mounts") or []

    def overlay_directory(self) -> Path:
        if self.overlays_dir == OVERLAYS_DIR and self.backend_mounts() is None:
            return Path(self.host_repo_dir()) / "vm/overlays"
        return Path(self.overlays_dir)

    def host_path(self, relative: str, destination: str, *, shared: bool = False) -> str:
        """Translate a backend-visible resource into the daemon's absolute bind source."""
        if os.environ.get("VM_HOST_DIR"):
            return str(Path(self.host_repo_dir()) / relative)
        mounts = self.backend_mounts()
        if mounts is None:
            if relative == "vm/overlays" and self.overlays_dir != OVERLAYS_DIR:
                return str(Path(self.overlays_dir).resolve())
            return str(Path.cwd() / relative)
        target = Path(destination)
        candidates = [m for m in mounts if target.is_relative_to(m.get("Destination", "\0"))]
        if candidates:
            selected = max(candidates, key=lambda m: len(Path(m["Destination"]).parts))
            source = Path(selected.get("Source", ""))
            if selected.get("Type") != "bind" or not source.is_absolute():
                raise DockerUnavailableError(
                    "VM・Androidの保存先には絶対パスのbindマウントを指定してください"
                )
            return str(source / target.relative_to(selected["Destination"]))
        if shared:
            raise _MissingResourceMountError("VM・Androidの保存先マウントを確認できません")
        return str(Path(self.host_repo_dir()) / relative)

    def host_repo_dir(self) -> str:
        """ホスト側のリポジトリパスを特定する。

        明示指定を優先し、標準配置のbindマウントからのみ逆算する。
        個別のリソースでは _host_path を使い、実際のマウント元を優先する。
        """
        explicit = os.environ.get("VM_HOST_DIR")
        if explicit:
            if not Path(explicit).is_absolute():
                raise DockerUnavailableError("VM_HOST_DIRにはホスト側の絶対パスを指定してください")
            return str(Path(explicit))
        mounts = self.backend_mounts()
        if mounts is None:
            return str(Path.cwd())
        for destination, suffix in (
            ("/vm", "vm"),
            ("/vm/overlays", "vm/overlays"),
            ("/vm/sockets", "vm/sockets"),
            ("/app/android-host", "android"),
            ("/app/data", "data"),
            ("/app", ""),
        ):
            for mount in mounts:
                source = Path(mount.get("Source", ""))
                if (
                    mount.get("Destination") == destination
                    and mount.get("Type") == "bind"
                    and source.is_absolute()
                    and (
                        not suffix or source.parts[-len(Path(suffix).parts) :] == Path(suffix).parts
                    )
                ):
                    return str(source.parents[len(Path(suffix).parts) - 1] if suffix else source)
        raise DockerUnavailableError(
            "ホスト側のVM保存先を確認できません。マウント設定を確認してください"
        )
