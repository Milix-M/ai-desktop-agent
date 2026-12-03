"""Resolve display targets and serialize operations on each environment."""

import asyncio
import os
from contextlib import asynccontextmanager
from functools import wraps

from fastapi import (
    HTTPException,
)

from ai_desktop_agent.server import backend_runtime
from ai_desktop_agent.server.session import _drain_task
from ai_desktop_agent.server.vm_pool import KIND_ANDROID, VmInfo
from ai_desktop_agent.vm.adb_display import AdbDisplay
from ai_desktop_agent.vm.vnc_client import VNCClient


@asynccontextmanager
async def suspend_android_provisioning(vm_id: str | None):
    provisioner = backend_runtime.android_provisioner
    if provisioner is None or vm_id is None:
        yield
    else:
        async with provisioner.suspend(vm_id):
            yield


@asynccontextmanager
async def vm_operation(vm_id: str):
    async with backend_runtime.vm_operations.hold(vm_id), suspend_android_provisioning(vm_id):
        yield


def serialize_vm_operation(fn):
    @wraps(fn)
    async def submit(*args, **kwargs):
        vm_id = kwargs.get("vm_id", args[0] if args else None)
        async with vm_operation(vm_id):
            return await fn(*args, **kwargs)

    return submit


ADB_DEVICE_ID = "and-adb"


def attached_device():
    if os.environ.get("ANDROID_ADB_SERIAL"):
        return VmInfo(
            id=ADB_DEVICE_ID,
            name="Android (ADB)",
            status="running",
            managed=False,
            kind=KIND_ANDROID,
        )
    return None


def default_vm_id() -> str:
    vm = backend_runtime.get_pool().default_vm()
    if vm is None:
        raise HTTPException(status_code=409, detail="利用可能なVMがありません")
    return vm.id


def resolve_vm(vm_id: str | None, *, require_ready: bool = True):
    """タスク投入先のVMを解決する。"""

    from ai_desktop_agent.server.vm_locks import environment_lock

    pool = backend_runtime.get_pool()
    if not vm_id:
        vm_id = default_vm_id()
    with environment_lock(vm_id):
        return resolve_named_vm(pool, vm_id, require_ready=require_ready)


def resolve_named_vm(pool, vm_id: str, *, require_ready: bool):
    from fastapi import HTTPException

    if vm_id == ADB_DEVICE_ID and (device := attached_device()):
        return device
    vm = pool.get_vm(vm_id)
    if vm is None:
        raise HTTPException(status_code=404, detail=f"vm not found: {vm_id}")
    if vm.status != "running":
        raise HTTPException(status_code=409, detail=f"vm not running: {vm_id}")
    if require_ready:
        from ai_desktop_agent.server.readiness import is_ready

        if not is_ready(vm.status, vm.health):
            detail = (
                "環境は起動準備中です"
                if vm.health == "starting"
                else "環境の接続状態を確認してください"
            )
            raise HTTPException(status_code=409, detail=detail)
    pool.prepare_vm(vm.id)
    return vm


def connect_vm_display(vm):
    """対象環境に設定された画面操作バックエンドに接続する。"""
    from fastapi import HTTPException

    transport = "VNC"
    try:
        if vm.id == ADB_DEVICE_ID and (serial := os.environ.get("ANDROID_ADB_SERIAL")):
            transport = "ADB"
            device = AdbDisplay(serial)
            device.connect()
            return device
        display = VNCClient()
        display.connect(vm.vnc_host or "vm", 5900)
        return display
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"{transport}接続に失敗: {e}") from e


async def stop_sessions_for_vm(vm_id: str) -> None:
    """指定VMに紐づく実行中セッションを停止する。"""

    sessions = [s for s in backend_runtime.sessions.values() if getattr(s, "vm_id", None) == vm_id]
    if (
        backend_runtime.active_session is not None
        and backend_runtime.active_session.vm_id == vm_id
        and backend_runtime.active_session not in sessions
    ):
        sessions.append(backend_runtime.active_session)
    for sess in sessions:
        sess.stop()
    await _drain_task(
        asyncio.gather(*(s._task for s in sessions if s._task is not None), return_exceptions=True)
    )
    for sess in sessions:
        backend_runtime.sessions.pop(sess.id, None)
    if (
        backend_runtime.active_session
        and getattr(backend_runtime.active_session, "vm_id", None) == vm_id
    ):
        backend_runtime.active_session = None
