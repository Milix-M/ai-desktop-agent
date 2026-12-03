"""動的VMプール — 複数VMの作成・削除・発見。

各環境は専用コンテナで動く。QEMUはbaseの独立したコピーを使う。
ブラウザの画面配信はバックエンドの認証付きVNCプロキシを通す。

compose の `vm` サービスは id `vm` として自動検出する。
Docker が使えない環境では DockerUnavailableError を送出する。
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ai_desktop_agent.server.desktop_resources import (
    DesktopResources,
    desktop_runtime_from_env,
)
from ai_desktop_agent.server.docker_client import DockerClientOwner, docker_operation
from ai_desktop_agent.server.docker_discovery import (
    container_labels,
    refresh_existing,
)
from ai_desktop_agent.server.networks import (
    LABEL_PROJECT,
    LABEL_VM_ID,
    EnvironmentNetworks,
)
from ai_desktop_agent.server.readiness import is_ready
from ai_desktop_agent.server.vm_control import DockerUnavailableError
from ai_desktop_agent.server.vm_discovery import (
    COMPOSE_SERVICE_LABEL,
    VmDiscovery,
    _discovery_operation,
)
from ai_desktop_agent.server.vm_host_paths import (
    OVERLAYS_DIR,
    VmHostPaths,
    _MissingResourceMountError,
)
from ai_desktop_agent.server.vm_locks import (
    environment_lock,
    serialize_creation,
    serialize_environment,
)
from ai_desktop_agent.server.vm_metadata import VmMetadata
from ai_desktop_agent.server.workspaces import HOME, WorkspaceVolumes, identifier
from ai_desktop_agent.validation import validate_text

logger = logging.getLogger(__name__)

LABEL_SCHEDULE_RECEIPT = "ai-desktop-agent.schedule-creation"
LABEL_WS_FOR = "ai-desktop-agent.ws-for"
LABEL_DISK_COPY = "ai-desktop-agent.disk-copy-for"
LABEL_KIND = "ai-desktop-agent.kind"


KIND_QEMU = "qemu"
KIND_CONTAINER = "container"
KIND_ANDROID = "android"
#: 動的環境IDの接頭辞
ID_PREFIX = {KIND_QEMU: "vm", KIND_CONTAINER: "desk", KIND_ANDROID: "and"}

BASE_VM_SERVICE = "vm"
#: 軽量コンテナ実行環境（QEMU不要のVNCデスクトップ）。既定の作業環境。
DESKTOP_SERVICE = "desktop"
#: 固定Android端末（Android-x86 on QEMU。kvmプロファイル時のみ存在）
ANDROID_SERVICE = "android"
#: 固定サービスに対応する中継（websockify）サービス名。停止/起動は中継も連動する。
FIXED_RELAY_SERVICE = {
    BASE_VM_SERVICE: "websockify",
    DESKTOP_SERVICE: "websockify-desktop",
    ANDROID_SERVICE: "websockify-android",
}

BASE_IMAGE_IN_VM = "/vm/desktop.qcow2"  # vmコンテナ内から見たbase
MAX_VMS = 8


@dataclasses.dataclass
class VmInfo:
    """1台のVMの情報。"""

    id: str
    name: str
    status: str  # running / exited / creating / not_found
    health: str | None = None
    vnc_port: int = 0  # 旧API互換。接続は /vnc/{id} を使う
    ws_port: int = 0  # 旧API互換。外部ポートを払い出さない
    vnc_host: str = ""  # backend からの接続先ホスト名
    managed: bool = True  # False: compose管理の既定VM・desktop
    kind: str = KIND_QEMU  # KIND_QEMU / KIND_CONTAINER / KIND_ANDROID
    adb_port: int = 0  # 旧API互換。ADBはDocker内部の5555を使う

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class VmInstance:
    info: VmInfo
    container_id: str


class VmPool(DockerClientOwner):
    """VMコンテナ群のライフサイクル管理。

    Args:
        client: テスト用の差し替え可能な Docker クライアント。
        state_file: 環境情報の永続化先。省略時は `$DATA_DIR/vms.json`。
        overlays_dir: overlay qcow2 の保存先（backendコンテナ内パス）。
    """

    def __init__(
        self,
        client: Any | None = None,
        state_file: str | Path | None = None,
        overlays_dir: str = OVERLAYS_DIR,
    ) -> None:
        super().__init__(client)
        base = os.environ.get("DATA_DIR", "./data")
        self.metadata = VmMetadata(Path(state_file or Path(base) / "vms.json"))
        self.paths = VmHostPaths(self._docker, overlays_dir)
        self.discovery = VmDiscovery(self.metadata)

    # ── 一覧・取得 ──────────────────────────────────

    @docker_operation
    def instance_id(self, vm_id: str) -> str | None:
        """Identify the current primary container, including replacement under the same VM ID."""
        target = self._primary_container(vm_id, self._docker())
        return target.id if target is not None else None

    @docker_operation
    @serialize_environment
    def get_instance(self, vm_id: str) -> VmInstance | None:
        """Bind the connection information and physical ID to one inspected container."""
        target = self._primary_container(vm_id, self._docker())
        if target is None:
            return None
        kind = {
            BASE_VM_SERVICE: KIND_QEMU,
            DESKTOP_SERVICE: KIND_CONTAINER,
            ANDROID_SERVICE: KIND_ANDROID,
        }.get(vm_id)
        info = self._from_container(target, vm_id, managed=kind is None, kind=kind)
        if info is None:
            return None
        if not isinstance(target.id, str) or not target.id:
            raise DockerUnavailableError("環境の識別子を確認できません")
        return VmInstance(info=info, container_id=target.id)

    @docker_operation
    def isolate_environments(self) -> None:
        # Snapshot discovery before detaching old shared networks used for legacy adoption.
        environments = self.list_vms()
        for vm in environments:
            self.prepare_vm(vm.id)

    @docker_operation
    @serialize_environment
    def prepare_vm(self, vm_id: str) -> None:
        identifier(vm_id)
        state = self.metadata.get(vm_id) or {}
        docker = self._docker()
        networks = EnvironmentNetworks(docker, self.discovery.project_name(docker))
        target = self._primary_container(vm_id, docker)
        if target is None:
            return
        network = networks.ensure(vm_id, target)
        if state.get("isolated_network") != network.name:
            # Keep legacy environments discoverable even if a later migration step fails.
            self.metadata.save(vm_id, {**state, "isolated_network": network.name})
        networks.isolate(vm_id, target)

    def _primary_container(self, vm_id: str, docker: Any):
        targets = self._lifecycle_targets(vm_id, docker, include_relay=False)
        if vm_id in (BASE_VM_SERVICE, DESKTOP_SERVICE, ANDROID_SERVICE):
            return self.discovery.pick_fixed(targets, vm_id)
        if len(targets) > 1:
            raise DockerUnavailableError(f"同じ環境IDの本体が複数あります: {vm_id}")
        return targets[0] if targets else None

    @docker_operation
    def retire_legacy_relays(self) -> None:
        """Remove this project's unauthenticated relays before exposing the authenticated API."""
        docker = self._docker()
        targets = []
        for service in FIXED_RELAY_SERVICE.values():
            targets.extend(self.discovery.fixed_containers(docker, service))
        targets.extend(
            c for c in self.discovery.dynamic_containers(docker) if LABEL_WS_FOR in self._labels(c)
        )
        for container in targets:
            container.remove(force=True)
            logger.info("旧画面配信の中継を削除: %s", container.name)

    @docker_operation
    def list_vms(self) -> list[VmInfo]:
        """実行中・停止中の全VMを返す（compose既定VM・desktopを含む）。"""
        docker = self._docker()
        found: dict[str, VmInfo] = {}

        for service, kind in (
            (BASE_VM_SERVICE, KIND_QEMU),
            (DESKTOP_SERVICE, KIND_CONTAINER),
            (ANDROID_SERVICE, KIND_ANDROID),
        ):
            picked = self._primary_container(service, docker)
            if picked is not None:
                info = self._from_container(picked, service, managed=False, kind=kind)
                if info is not None:
                    found[service] = info

        # 動的VM
        dynamic = self.discovery.dynamic_containers(docker)
        for c in dynamic:
            if LABEL_WS_FOR in self._labels(c) or LABEL_DISK_COPY in self._labels(c):
                continue
            vm_id = self._labels(c).get(LABEL_VM_ID, "")
            if vm_id and vm_id != BASE_VM_SERVICE:
                info = self._from_container(c, vm_id, managed=True)
                if info is not None:
                    if vm_id in found:
                        raise DockerUnavailableError(f"同じ環境IDの本体が複数あります: {vm_id}")
                    found[vm_id] = info

        return [found[k] for k in sorted(found)]

    @docker_operation
    def get_vm(self, vm_id: str) -> VmInfo | None:
        """1台取得。なければ None。"""
        for vm in self.list_vms():
            if vm.id == vm_id:
                return vm
        return None

    @docker_operation
    def default_vm(self) -> VmInfo | None:
        """タスク投入先の既定VM（稼働中の最初の1台）。なければ None。

        compose管理の `desktop` が稼働していれば優先する。
        """
        running = [vm for vm in self.list_vms() if is_ready(vm.status, vm.health)]
        for vm in running:
            if vm.id == DESKTOP_SERVICE:
                return vm
        return running[0] if running else None

    # ── 作成・削除 ──────────────────────────────────

    @docker_operation
    @serialize_creation
    def create_vm(
        self,
        name: str | None = None,
        kind: str = KIND_QEMU,
        *,
        vm_id: str | None = None,
        schedule_receipt: str | None = None,
    ) -> VmInfo:
        """新しい専用環境を作成する。公開ポートと中継は作らない。

        kind=qemu: QEMU VM（専用ディスクとコンテナ）。KVM必須のため、KVMが
        利用できない環境では作成を制限する（`KvmUnavailableError`）。
        kind=container: 軽量デスクトップコンテナ。KVM不要でどこでも作れる。
        kind=android: Android-x86のQEMU起動。KVM必須。
        """
        from ai_desktop_agent.server.kvm import (
            KvmUnavailableError,
            is_kvm_available,
            is_tcg_allowed,
            resolve_use_kvm,
        )

        if name is not None:
            validate_text(name, "環境名")
            if len(name) > 128:
                raise ValueError("環境名は128文字以内で指定してください")
        if kind not in (KIND_QEMU, KIND_CONTAINER, KIND_ANDROID):
            raise ValueError(f"kind は qemu/container/android のいずれか: {kind}")

        resources = DesktopResources.from_env() if kind == KIND_CONTAINER else None
        runtime = desktop_runtime_from_env() if kind == KIND_CONTAINER else None
        docker = self._docker()
        if runtime == "runsc":
            self._require_runsc(docker)
        if (
            kind in (KIND_QEMU, KIND_ANDROID)
            and not is_tcg_allowed()
            and not is_kvm_available(docker)
        ):
            raise KvmUnavailableError()
        listed = self.list_vms()
        if len([v for v in listed if v.managed]) >= MAX_VMS:
            raise ValueError(f"VM数の上限に達しています（{MAX_VMS}）")

        prefix = ID_PREFIX[kind]
        if vm_id is None:
            vm_id = f"{prefix}-{uuid.uuid4().hex[:8]}"
        elif not re.fullmatch(rf"{prefix}-[0-9a-f]{{24}}", vm_id):
            raise ValueError("作成する環境のIDが不正です")
        if any(vm.id == vm_id for vm in listed):
            raise ValueError("同じIDの環境が既に存在します")
        common_labels = {
            LABEL_VM_ID: vm_id,
            LABEL_KIND: kind,
            LABEL_PROJECT: self.discovery.project_name(docker),
        }
        vm_name = f"ai-desktop-agent-{vm_id}"
        logger.info("VM作成: %s kind=%s", vm_id, kind)

        allocation = {
            "vnc_port": 0,
            "ws_port": 0,
            "name": name or vm_id,
            "isolated_network": EnvironmentNetworks(
                docker, self.discovery.project_name(docker)
            ).name_for(vm_id),
        }
        if schedule_receipt is not None:
            common_labels[LABEL_SCHEDULE_RECEIPT] = schedule_receipt
            allocation["schedule_receipt"] = schedule_receipt
        if kind == KIND_ANDROID:
            allocation["adb_port"] = 0
        if kind == KIND_CONTAINER:
            allocation["home_volume"] = WorkspaceVolumes(
                docker, self.discovery.project_name(docker)
            ).name_for(vm_id)
        with environment_lock(vm_id), self._creation(docker, vm_id, allocation):
            network = (
                EnvironmentNetworks(docker, self.discovery.project_name(docker)).ensure(vm_id).name
            )
            if kind == KIND_ANDROID:
                iso_host = self._android_iso_host()
                if iso_host is None:
                    raise ValueError(
                        "Android ISO がありません。android/README.md の手順で取得してください"
                    )
                image = self._android_image_ref(docker)
                # 未設定時は entrypoint 側で /dev/kvm の有無から自動切替する
                use_kvm = resolve_use_kvm()
                memory = os.environ.get("ANDROID_MEMORY", "2048")
                cpus = os.environ.get("ANDROID_CPUS", "4")
                # ADBはDocker内部の5555に接続する。ホストには公開しない。
                docker.containers.run(
                    image,
                    name=vm_name,
                    detach=True,
                    cap_drop=["NET_RAW"],
                    # TCGの明示許可時はKVMデバイスを要求しない。
                    devices=["/dev/kvm:/dev/kvm"] if is_kvm_available(docker) else [],
                    environment={
                        "ANDROID_ISO": "/android/boot.iso",
                        "ANDROID_MEMORY": memory,
                        "ANDROID_CPUS": cpus,
                        "ANDROID_VNC_PORT": "5900",
                        "ANDROID_ADB_FORWARD": "1",
                        "ANDROID_ADB_PORT": "5555",
                        "USE_KVM": use_kvm,
                        "ALLOW_TCG_VM": os.environ.get("ALLOW_TCG_VM", "false"),
                    },
                    volumes={
                        iso_host: {"bind": "/android/boot.iso", "mode": "ro"},
                        **self._android_ro_files(),
                    },
                    labels=common_labels,
                    network=network,
                    restart_policy={"Name": "unless-stopped"},
                )
            elif kind == KIND_QEMU:
                image = self._vm_image_ref(docker)
                options = {"schedule_receipt": schedule_receipt} if schedule_receipt else {}
                overlay_host = self._create_overlay(vm_id, image=image, **options)
                # 未設定時は entrypoint 側で /dev/kvm の有無から自動切替する
                use_kvm = resolve_use_kvm()
                memory = os.environ.get("VM_MEMORY", "4096")
                cpus = os.environ.get("VM_CPUS", "4")

                volumes = {
                    str(Path(overlay_host).parent): {"bind": "/vm/instance", "mode": "rw"},
                    self.paths.host_path("vm/sockets", "/vm/sockets", shared=True): {
                        "bind": "/vm/sockets",
                        "mode": "rw",
                    },
                }
                docker.containers.run(
                    image,
                    name=vm_name,
                    detach=True,
                    cap_drop=["NET_RAW"],
                    # TCGの明示許可時はKVMデバイスを要求しない。
                    devices=["/dev/kvm:/dev/kvm"] if is_kvm_available(docker) else [],
                    environment={
                        "VM_MEMORY": memory,
                        "VM_CPUS": cpus,
                        "VM_VNC_PORT": "5900",
                        "VM_IMAGE": "/vm/instance/disk.qcow2",
                        "USE_KVM": use_kvm,
                        "ALLOW_TCG_VM": os.environ.get("ALLOW_TCG_VM", "false"),
                        "QMP_SOCK": f"/vm/sockets/{vm_id}-qmp.sock",
                        "QGA_SOCK": f"/vm/sockets/{vm_id}-qga.sock",
                    },
                    volumes=volumes,
                    labels=common_labels,
                    network=network,
                    restart_policy={"Name": "unless-stopped"},
                )
            else:
                image = self._desktop_image_ref(docker)
                home = WorkspaceVolumes(docker, self.discovery.project_name(docker)).ensure(vm_id)
                docker.containers.run(
                    image,
                    name=vm_name,
                    detach=True,
                    runtime=runtime,
                    cap_drop=["NET_RAW"],
                    shm_size="1g",
                    **resources.docker_options(),
                    volumes={home.name: {"bind": HOME, "mode": "rw"}},
                    environment={
                        "LANG": "C.UTF-8",
                        "VNC_GEOMETRY": os.environ.get("VNC_GEOMETRY", "1280x800"),
                        "VNC_DEPTH": os.environ.get("VNC_DEPTH", "24"),
                    },
                    labels=common_labels,
                    network=network,
                    restart_policy={"Name": "unless-stopped"},
                )

            return VmInfo(
                id=vm_id,
                name=name or vm_id,
                status="creating",
                vnc_host=vm_name,
                kind=kind,
            )

    @docker_operation
    @serialize_environment
    def restart_vm(self, vm_id: str, timeout: int = 30) -> VmInfo:
        """VMコンテナを再起動する（ゲストOSを含む再起動）。中継は触らない。

        QEMU系（VM・Android）はKVM必須のため、KVMが利用できない環境では
        再起動を制限する（`KvmUnavailableError`）。
        コンテナ環境の再起動はどこでもできる。
        """
        identifier(vm_id)
        self.metadata.load_all()
        from ai_desktop_agent.server.kvm import (
            KvmUnavailableError,
            is_kvm_available,
            is_tcg_allowed,
        )

        docker = self._docker()
        targets = self._lifecycle_targets(vm_id, docker, include_relay=False)
        if not targets:
            raise ValueError(f"VMが見つかりません: {vm_id}")
        if (
            self._target_kind(vm_id, targets) in (KIND_QEMU, KIND_ANDROID)
            and not is_tcg_allowed()
            and not is_kvm_available(docker)
        ):
            raise KvmUnavailableError()
        for c in targets:
            try:
                c.restart(timeout=timeout)
            except Exception as error:
                raise DockerUnavailableError(
                    f"環境の再起動を確認できません。状態を確認してから操作してください: {c.name}"
                ) from error
            logger.info("VM再起動: %s", c.name)
        info = self.get_vm(vm_id)
        if info is None:
            raise ValueError(f"VMが見つかりません: {vm_id}")
        return info

    @docker_operation
    @serialize_environment
    def stop_vm(self, vm_id: str, timeout: int = 10) -> VmInfo:
        """VM/コンテナを停止する（固定・動的とも可）。中継も連動して止める。

        停止済みの場合は何もせず現在情報を返す。存在しなければ ValueError。
        """
        identifier(vm_id)
        self.metadata.load_all()
        docker = self._docker()
        targets = self._lifecycle_targets(vm_id, docker, include_relay=True)
        if not targets:
            raise ValueError(f"VMが見つかりません: {vm_id}")
        for c in targets:
            try:
                c.stop(timeout=timeout)
            except Exception as e:
                raise DockerUnavailableError(f"環境の停止に失敗しました: {c.name}") from e
            logger.info("VM停止: %s", c.name)
        info = self.get_vm(vm_id)
        if info is None:
            raise ValueError(f"VMが見つかりません: {vm_id}")
        return info

    @docker_operation
    @serialize_environment
    def start_vm(self, vm_id: str) -> VmInfo:
        """VM/コンテナを起動する（固定・動的とも可）。中継も連動して起動する。

        QEMU系（VM・Android）はKVM必須のため、KVMが利用できない環境では
        起動を制限する（`KvmUnavailableError`）。
        存在しなければ ValueError。
        """
        identifier(vm_id)
        self.metadata.load_all()
        from ai_desktop_agent.server.kvm import (
            KvmUnavailableError,
            is_kvm_available,
            is_tcg_allowed,
        )

        docker = self._docker()
        targets = self._lifecycle_targets(vm_id, docker, include_relay=True)
        if not targets:
            raise ValueError(f"VMが見つかりません: {vm_id}")
        if (
            self._target_kind(vm_id, targets) in (KIND_QEMU, KIND_ANDROID)
            and not is_tcg_allowed()
            and not is_kvm_available(docker)
        ):
            raise KvmUnavailableError()
        for c in targets:
            try:
                c.start()
            except Exception as e:
                raise DockerUnavailableError(f"環境の起動に失敗しました: {c.name}") from e
            logger.info("VM起動: %s", c.name)
        info = self.get_vm(vm_id)
        if info is None:
            raise ValueError(f"VMが見つかりません: {vm_id}")
        return info

    def _lifecycle_targets(self, vm_id: str, docker: Any, include_relay: bool) -> list[Any]:
        """停止/起動/再起動の対象コンテナを返す。

        固定サービス（vm/desktop/android）は compose サービスラベルで探す。
        include_relay=True の場合は対応する websockify 中継も含める。
        動的VMは LABEL_VM_ID で探し、include_relay=False では中継を除く。
        """
        if vm_id in (BASE_VM_SERVICE, DESKTOP_SERVICE, ANDROID_SERVICE):
            mains = self.discovery.fixed_containers(docker, vm_id)
            if not include_relay:
                return list(mains)
            relays: list[Any] = []
            relay_service = FIXED_RELAY_SERVICE.get(vm_id)
            if relay_service:
                relays = self.discovery.fixed_containers(docker, relay_service)
            return [*list(mains), *list(relays)]
        all_targets = [
            c
            for c in self.discovery.dynamic_containers(docker, vm_id)
            if LABEL_DISK_COPY not in self._labels(c)
        ]
        if include_relay:
            return list(all_targets)
        return [c for c in all_targets if LABEL_WS_FOR not in self._labels(c)]

    @docker_operation
    @serialize_environment
    def get_scheduled_instance(self, vm_id: str, receipt: str) -> VmInstance | None:
        target = self._primary_container(vm_id, self._docker())
        if target is None or self._labels(target).get(LABEL_SCHEDULE_RECEIPT) != receipt:
            return None
        info = self._from_container(target, vm_id, managed=True)
        if info is None or not isinstance(target.id, str) or not target.id:
            raise DockerUnavailableError("予約した環境の識別子を確認できません")
        return VmInstance(info, target.id)

    @docker_operation
    @serialize_environment
    def remove_scheduled_vm(self, vm_id: str, instance_id: str | None, receipt: str):
        # A failed creation may leave only volumes or disk state. Its receipt must match
        # even when there is no longer a container to inspect.
        state = self.metadata.get(vm_id)
        if not state or state.get("schedule_receipt") != receipt:
            return
        docker = self._docker()
        for container in self.discovery.dynamic_containers(docker, vm_id):
            labels = self._labels(container)
            owner = labels.get(LABEL_SCHEDULE_RECEIPT)
            if labels.get(LABEL_DISK_COPY) == vm_id:
                # Before receipts were propagated to copy helpers, the helper's
                # project and VM ID tie it to the still-reserved allocation.
                if labels.get(LABEL_PROJECT) == self.discovery.project_name(docker) and owner in (
                    None,
                    receipt,
                ):
                    continue
                return
            if owner != receipt or (instance_id and container.id != instance_id):
                return
        if not self.remove_vm(vm_id):
            raise DockerUnavailableError("予約した環境の削除を確認できません")

    @docker_operation
    @serialize_environment
    def remove_vm(self, vm_id: str) -> bool:
        """VM/コンテナを削除する（固定・動的とも可）。

        固定サービス（vm/desktop/android）は本体＋中継コンテナを停止・削除する
        （`docker compose up` で復元できる。ディスクイメージは消さない）。
        注意: 固定androidと同一composeラベルを持つ手動コンテナ
        （`android-nowiz` 等）も対象になる。
        動的VMは従来通りディスク・状態ファイルも消す。
        対象がなければ False。
        """
        identifier(vm_id)
        self.metadata.load_all()
        docker = self._docker()
        if vm_id in (BASE_VM_SERVICE, DESKTOP_SERVICE, ANDROID_SERVICE):
            targets = self._lifecycle_targets(vm_id, docker, include_relay=True)
            if not targets and self.metadata.get(vm_id) is None:
                return False
            for c in targets:
                try:
                    c.stop(timeout=10)
                except Exception:
                    logger.debug("コンテナ停止に失敗", exc_info=True)
                try:
                    c.remove(force=True)
                except Exception as e:
                    raise DockerUnavailableError(f"環境の削除に失敗しました: {c.name}") from e
            EnvironmentNetworks(docker, self.discovery.project_name(docker)).remove(vm_id)
            self.metadata.remove(vm_id)
            logger.info("VM削除: %s", vm_id)
            return True
        targets = self.discovery.dynamic_containers(docker, vm_id)
        if not targets:
            state = self.metadata.get(vm_id) or {}
            if not state.get("isolated_network") or docker.containers.list(
                all=True, filters={"label": f"{LABEL_VM_ID}={vm_id}"}, sparse=True
            ):
                return False
        for c in targets:
            try:
                c.stop(timeout=10)
            except Exception:
                logger.debug("コンテナ停止に失敗", exc_info=True)
            try:
                c.remove(force=True)
            except Exception as e:
                raise DockerUnavailableError(f"環境の削除に失敗しました: {c.name}") from e
        EnvironmentNetworks(docker, self.discovery.project_name(docker)).remove(vm_id)
        WorkspaceVolumes(docker, self.discovery.project_name(docker)).remove(vm_id)
        # This path is mounted into the backend; host paths belong to the Docker daemon.
        try:
            self._remove_disk(vm_id)
        except OSError as e:
            raise DockerUnavailableError(f"VMディスクの削除に失敗しました: {vm_id}") from e
        self.metadata.remove(vm_id)
        logger.info("VM削除: %s", vm_id)
        return True

    # ── 内部 ────────────────────────────────────────

    @staticmethod
    @_discovery_operation
    def _require_runsc(client: Any) -> None:
        if "runsc" not in (client.info().get("Runtimes") or {}):
            raise DockerUnavailableError(
                "DESKTOP_RUNTIME=runsc を使うにはDockerにrunscを登録してください"
            )

    @staticmethod
    def _labels(container: Any) -> dict:
        return container_labels(container)

    def _from_container(
        self, container: Any, vm_id: str, managed: bool, kind: str | None = None
    ) -> VmInfo | None:
        from docker.errors import NotFound

        try:
            container.reload()
            status = str(container.status)
            health = ((container.attrs.get("State") or {}).get("Health") or {}).get("Status")
        except NotFound:
            return None
        except Exception as error:
            raise DockerUnavailableError(
                "環境の状態を確認できません。Dockerの接続と権限を確認してください"
            ) from error
        saved = self.metadata.get(vm_id)
        name = container.name if managed else vm_id
        if saved and saved.get("name"):
            name = saved["name"]
        if kind is None:
            kind = self._labels(container).get(LABEL_KIND, KIND_QEMU)
        vnc_port = ws_port = adb_port = 0
        return VmInfo(
            id=vm_id,
            name=name,
            status=status,
            health=health,
            vnc_port=vnc_port,
            ws_port=ws_port,
            vnc_host=container.name,
            managed=managed,
            kind=kind,
            adb_port=adb_port,
        )

    def _create_overlay(
        self, vm_id: str, *, image: str | None = None, schedule_receipt: str | None = None
    ) -> str:
        """baseのフルコピーを作り、ホスト側パスを返す。

        読み取り専用テンプレートから独立したディスクを複製する。
        backing参照を使わず、テンプレートへの依存を残さない。
        """
        from docker.types import Mount

        docker = self._docker()
        overlay_host_dir = self.paths.host_path("vm/overlays", self.paths.overlays_dir, shared=True)
        base_host = self.paths.host_path("vm/desktop.qcow2", BASE_IMAGE_IN_VM)
        directory = self.paths.overlay_directory()
        directory.mkdir(parents=True, exist_ok=True)
        instance_dir = directory / vm_id
        instance_dir.mkdir(mode=0o700)
        overlay_host = str(Path(overlay_host_dir) / vm_id / "disk.qcow2")
        if image is None:
            image = self._vm_image_ref(docker)
        logger.info("VMディスク複製: %s", overlay_host)
        try:
            docker.containers.run(
                image,
                entrypoint=["bash", "-ceu"],
                network_mode="none",
                command=[
                    "if [ ! -r /prepare-boot.sh ] || [ ! -s /prepare-boot.sh ]; then exit 78; fi; "
                    "exec timeout --kill-after=5 300 cp --sparse=always --reflink=auto "
                    "/vm/desktop.qcow2 /vm/instance/disk.qcow2"
                ],
                volumes={
                    str(Path(overlay_host).parent): {"bind": "/vm/instance", "mode": "rw"},
                },
                # A missing template must not become an empty host directory.
                mounts=[Mount(BASE_IMAGE_IN_VM, base_host, type="bind", read_only=True)],
                labels={
                    LABEL_VM_ID: vm_id,
                    LABEL_PROJECT: self.discovery.project_name(docker),
                    LABEL_DISK_COPY: vm_id,
                    **({LABEL_SCHEDULE_RECEIPT: schedule_receipt} if schedule_receipt else {}),
                },
                cap_drop=["ALL"],
                user=f"{os.getuid()}:{os.getgid()}",
                remove=True,
            )
        except Exception as error:
            from docker.errors import ContainerError

            if isinstance(error, ContainerError) and error.exit_status == 78:
                raise DockerUnavailableError(
                    "VM実行イメージの更新が必要です。VMイメージを再ビルドしてください"
                ) from error
            raise DockerUnavailableError(
                "VMディスクを作成できません。テンプレートと保存先の状態を確認してください"
            ) from error
        return overlay_host

    def _target_kind(self, vm_id: str, targets: list[Any]) -> str:
        """Check the inspected targets before issuing a start or restart command."""
        kind = {
            DESKTOP_SERVICE: KIND_CONTAINER,
            BASE_VM_SERVICE: KIND_QEMU,
            ANDROID_SERVICE: KIND_ANDROID,
        }.get(vm_id)
        if kind is not None:
            mains = [c for c in targets if self._labels(c).get(COMPOSE_SERVICE_LABEL) == vm_id]
        else:
            mains = [c for c in targets if LABEL_WS_FOR not in self._labels(c)]
            if len(mains) > 1:
                raise DockerUnavailableError(f"同じ環境IDの本体が複数あります: {vm_id}")
        if not mains:
            raise ValueError(f"VMが見つかりません: {vm_id}")
        if kind is None:
            # Legacy dynamic guests without a kind label are QEMU environments.
            kind = self._labels(mains[0]).get(LABEL_KIND, KIND_QEMU)
        if kind not in ID_PREFIX:
            raise DockerUnavailableError(f"環境の種別を確認できません: {vm_id}")
        return kind

    def _runtime_image_ref(self, docker: Any, service: str, variable: str, fallback: str) -> str:
        explicit = os.environ.get(variable)
        if explicit:
            return explicit
        source = self.discovery.pick_fixed(
            self.discovery.fixed_containers(docker, service), service
        )
        if source is None:
            return fallback
        # Tags can move between discovery and creation. Match the visible primary
        # and use its immutable image ID without another image-inspection request.
        image = source.attrs.get("Image")
        if not isinstance(image, str) or not image.strip():
            raise DockerUnavailableError(
                "既定環境の実行イメージを確認できません。環境の状態を確認してください"
            )
        return image

    def _android_image_ref(self, docker: Any) -> str:
        """Android実行イメージの参照。環境変数優先、なければ既定から検出。"""
        return self._runtime_image_ref(
            docker, ANDROID_SERVICE, "ANDROID_IMAGE_REF", "ai-desktop-agent-android:latest"
        )

    def _android_iso_host(self) -> str | None:
        """ホスト側のAndroid ISOパスを返す。なければ None。

        明示指定（ANDROID_ISO_HOST）があれば優先。なければリポジトリ直下の
        `android/android-x86_64.iso` を使う。
        backendがコンテナ内で動く場合、ホストパスはDockerボリューム元として
        使い、存在確認はコンテナ内マウント（`/app/android-host`）でも行う。
        """
        explicit = os.environ.get("ANDROID_ISO_HOST")
        if explicit:
            host_path = Path(explicit)
            if not host_path.is_absolute():
                raise DockerUnavailableError(
                    "ANDROID_ISO_HOSTにはホスト側の絶対パスを指定してください"
                )
            if host_path.is_file():
                return str(host_path)
            container_path = Path("/app/android-host") / host_path.name
            if container_path.is_file() and self.paths.host_path(
                f"android/{host_path.name}", str(container_path), shared=True
            ) == str(host_path):
                return str(host_path)
            return None
        container_path = Path("/app/android-host/android-x86_64.iso")
        try:
            host_path = Path(
                self.paths.host_path("android/android-x86_64.iso", str(container_path), shared=True)
            )
        except _MissingResourceMountError:
            if not container_path.is_file():
                return None
            raise
        if host_path.is_file():
            return str(host_path)
        # backendコンテナ内からはホストパスが見えないため、マウント経由で確認する
        if container_path.is_file():
            return str(host_path)
        return None

    def _android_ro_files(self) -> dict:
        """カーネル等の読取専用マウント。存在するもののみ返す。

        ISO直起動フォールバックのため、カーネルがなくても起動できる。
        存在しないホストパスをマウントするとDockerがディレクトリを作って
        しまうため、事前に存在確認する。backendコンテナ内からはホストパスが
        見えないため、`/app/android-host` マウント経由でも確認する。
        """
        try:
            host_dir = self.paths.host_path("android", "/app/android-host", shared=True)
        except _MissingResourceMountError:
            return {}
        mounts: dict = {}
        for fname, guest in (
            ("kernel", "/android/kernel"),
            ("initrd.img", "/android/initrd.img"),
        ):
            host = f"{host_dir}/{fname}"
            if Path(host).is_file() or Path(f"/app/android-host/{fname}").is_file():
                mounts[host] = {"bind": guest, "mode": "ro"}
        return mounts

    def _desktop_image_ref(self, docker: Any) -> str:
        """軽量デスクトップ実行イメージの参照。環境変数優先、なければ既定から検出。"""
        return self._runtime_image_ref(
            docker, DESKTOP_SERVICE, "DESKTOP_IMAGE_REF", "ai-desktop-agent-desktop:latest"
        )

    def _vm_image_ref(self, docker: Any) -> str:
        """QEMU実行イメージの参照。環境変数優先、なければ既定VMから検出。"""
        return self._runtime_image_ref(
            docker, BASE_VM_SERVICE, "VM_IMAGE_REF", "ai-desktop-agent-vm:latest"
        )

    def _remove_disk(self, vm_id: str) -> None:
        """Remove this VM's files through the backend mount, including legacy disks."""
        if not vm_id or Path(vm_id).name != vm_id or vm_id in {".", ".."}:
            raise ValueError("環境IDが不正です")
        directory = self.paths.overlay_directory() / vm_id
        if directory.exists() or directory.is_symlink():
            shutil.rmtree(directory)
        (self.paths.overlay_directory() / f"{vm_id}.qcow2").unlink(missing_ok=True)

    @contextmanager
    def _creation(self, docker: Any, vm_id: str, allocation: dict):
        # Reserve durable metadata before allocating containers or disk space.
        self.metadata.save(vm_id, allocation, require_new=True)
        try:
            yield
        except Exception as failure:
            removed = True
            try:
                project = self.discovery.project_name(docker)
                targets = docker.containers.list(
                    all=True,
                    filters={
                        "label": [
                            f"{LABEL_VM_ID}={vm_id}",
                            f"{LABEL_PROJECT}={project}",
                        ]
                    },
                    sparse=True,
                )
                owned = (c for c in targets if self._labels(c).get(LABEL_PROJECT) == project)
                for container in refresh_existing(owned):
                    if self._labels(container).get(LABEL_PROJECT) != project:
                        continue
                    try:
                        container.remove(force=True)
                    except Exception:
                        removed = False
                        logger.exception("作成失敗後のコンテナ削除に失敗: %s", container.name)
                if removed:
                    EnvironmentNetworks(docker, self.discovery.project_name(docker)).remove(vm_id)
                    if allocation.get("home_volume"):
                        WorkspaceVolumes(docker, self.discovery.project_name(docker)).remove(vm_id)
                    self._remove_disk(vm_id)
                    self.metadata.remove(vm_id)
            except Exception:
                logger.exception("作成失敗後のリソースを回収できませんでした: %s", vm_id)
            from docker.errors import DockerException

            if isinstance(failure, (DockerException, OSError)):
                raise DockerUnavailableError(
                    "作業環境を作成できません。Dockerと保存先の状態を確認してください"
                ) from failure
            raise
