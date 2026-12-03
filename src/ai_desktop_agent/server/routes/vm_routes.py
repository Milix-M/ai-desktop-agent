"""Environment creation and lifecycle endpoints."""

import os
from typing import Annotated

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
)
from fastapi.responses import JSONResponse

from ai_desktop_agent.server import backend_runtime, vm_access
from ai_desktop_agent.server.api_models import CreateVmRequest, VmId, VmInfoModel, VmStatus
from ai_desktop_agent.server.routes import stream_routes
from ai_desktop_agent.server.vm_control import (
    DockerUnavailableError,
)
from ai_desktop_agent.server.vm_creations import (
    CreationConflictError,
)
from ai_desktop_agent.server.vm_pool import KIND_CONTAINER
from ai_desktop_agent.vm.async_io import (
    VmCreationBusyError,
    run_vm_call,
    run_vm_creation,
)

router = APIRouter()


@router.get("/vms", response_model=list[VmInfoModel])
async def list_vms() -> list[VmInfoModel]:
    """VM一覧を返す。"""
    from fastapi import HTTPException

    try:
        await run_vm_call(backend_runtime.get_pool().isolate_environments)
        enabled = os.environ.get("CUA_DRIVER_ENABLED", "").lower() == "true"
        environments = await run_vm_call(backend_runtime.get_pool().list_vms)
        if device := vm_access.attached_device():
            environments = [*environments, device]
        return [
            VmInfoModel(**v.to_dict(), workspace_tools=enabled and v.kind == KIND_CONTAINER)
            for v in environments
        ]
    except DockerUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.post("/vms", response_model=VmInfoModel)
async def create_vm(
    req: CreateVmRequest,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
    ] = None,
) -> VmInfoModel:
    """新しい環境を作成して起動する。kind=qemu（既定・KVM必須）/ container。

    KVM非対応環境での qemu 作成は409。container はどこでも作れる。
    """
    from fastapi import HTTPException

    from ai_desktop_agent.server.kvm import KvmUnavailableError

    kind = (req.kind or "qemu").lower()
    if kind not in ("qemu", "container", "android"):
        raise HTTPException(status_code=400, detail="kind は qemu/container/android のいずれか")
    try:
        if idempotency_key is None:
            info = await run_vm_creation(
                backend_runtime.get_pool().create_vm, name=req.name, kind=kind
            )
        else:
            service = backend_runtime.get_vm_creations()
            accepted = await service.submit(idempotency_key, req.name, kind)
            finished = await service.wait(accepted.id)
            if finished is None:
                raise HTTPException(status_code=503, detail="環境作成の記録を確認できません")
            if finished.state == "failed":
                raise HTTPException(status_code=finished.error_status, detail=finished.error)
            info = finished.result
            if info is None:
                raise HTTPException(status_code=503, detail="環境作成の結果を確認できません")
    except CreationConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except VmCreationBusyError as e:
        raise HTTPException(status_code=429, detail=str(e), headers={"Retry-After": "1"}) from e
    except DockerUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except KvmUnavailableError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return VmInfoModel(**info.to_dict())


@router.post("/vm-creations")
async def submit_vm_creation(
    req: CreateVmRequest,
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
    ],
) -> JSONResponse:
    kind = (req.kind or "qemu").lower()
    try:
        record = await backend_runtime.get_vm_creations().submit(idempotency_key, req.name, kind)
    except CreationConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except VmCreationBusyError as error:
        raise HTTPException(
            status_code=429, detail=str(error), headers={"Retry-After": "1"}
        ) from error
    except DockerUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return JSONResponse(
        status_code=202 if record.state in {"queued", "running"} else 200,
        content=record.public(),
        headers={"Location": "/vm-creations/" + record.id, "Cache-Control": "no-store"},
    )


@router.get("/vm-creations/{job_id}")
async def get_vm_creation(job_id: str) -> JSONResponse:
    try:
        record = await backend_runtime.get_vm_creations().get(job_id)
    except VmCreationBusyError as error:
        raise HTTPException(
            status_code=429, detail=str(error), headers={"Retry-After": "1"}
        ) from error
    except DockerUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=404, detail="作成要求が見つかりません") from error
    if record is None:
        raise HTTPException(status_code=404, detail="作成要求が見つかりません")
    return JSONResponse(content=record.public(), headers={"Cache-Control": "no-store"})


@router.delete("/vms/{vm_id}")
@vm_access.serialize_vm_operation
async def delete_vm(vm_id: VmId) -> dict[str, str]:
    """VM/コンテナを削除する（上のタスクは停止する）。

    動的環境＋固定 vm/desktop/android が対象。
    固定androidと同一ラベルを持つ手動コンテナも対象になる点に注意。
    存在しなければ404。
    """
    from fastapi import HTTPException

    await vm_access.stop_sessions_for_vm(vm_id)

    try:
        ok = await run_vm_call(backend_runtime.get_pool().remove_vm, vm_id)
    except DockerUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=503, detail="Dockerの応答を確認してください") from e
    if not ok:
        raise HTTPException(status_code=404, detail="vm not found")
    return {"status": "deleted"}


@router.post("/vms/{vm_id}/stop", response_model=VmInfoModel)
@vm_access.serialize_vm_operation
async def stop_vm(vm_id: VmId) -> VmInfoModel:
    """VM/コンテナを停止する（固定・動的とも可）。上のタスクは停止する。"""
    from fastapi import HTTPException

    await vm_access.stop_sessions_for_vm(vm_id)

    try:
        info = await run_vm_call(backend_runtime.get_pool().stop_vm, vm_id)
    except DockerUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return VmInfoModel(**info.to_dict())


@router.post("/vms/{vm_id}/start", response_model=VmInfoModel)
@vm_access.serialize_vm_operation
async def start_vm(vm_id: VmId) -> VmInfoModel:
    """VM/コンテナを起動する（固定・動的とも可）。

    KVM非対応環境での QEMU系（VM・Android）起動は409。
    """
    from fastapi import HTTPException

    from ai_desktop_agent.server.kvm import KvmUnavailableError

    try:
        info = await run_vm_call(backend_runtime.get_pool().start_vm, vm_id)
    except DockerUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except KvmUnavailableError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return VmInfoModel(**info.to_dict())


@router.get("/vm/status", response_model=VmStatus)
async def vm_status() -> VmStatus:
    """VMコンテナの状態を返す。Docker未利用時は 503。"""
    from fastapi import HTTPException

    async with stream_routes._controller_connection() as controller:
        try:
            info = await run_vm_call(controller.status)
        except DockerUnavailableError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e
    return VmStatus(
        running=info.running,
        status=info.status,
        health=info.health,
        name=info.name,
        qmp_status=info.qmp_status,
    )


@router.post("/vm/restart", response_model=VmStatus)
async def vm_restart() -> VmStatus:
    """VMコンテナを再起動する（ゲストOSを含む再起動）。

    実行中のエージェントタスクがあれば先に停止する。
    再起動自体は即時戻り、デスクトップが使えるまで数分かかる。
    KVMが利用できない環境では409（コンテナ環境を使用すること）。
    """
    from fastapi import HTTPException

    from ai_desktop_agent.server.kvm import KvmUnavailableError

    async with stream_routes._controller_connection() as controller:
        try:
            vm_id = await run_vm_call(controller.target_vm_id)
            async with vm_access.vm_operation(vm_id):
                await vm_access.stop_sessions_for_vm(vm_id)
                info = await run_vm_call(controller.restart, expected_vm_id=vm_id)
        except DockerUnavailableError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e
        except KvmUnavailableError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
    return VmStatus(
        running=info.running,
        status=info.status,
        health=info.health,
        name=info.name,
        qmp_status=info.qmp_status,
    )


# ── WebSocket ─────────────────────────────────────────
