"""Admit a task, reserve its receipt, and hand over its target environment."""

import asyncio
import os
import time
from contextlib import asynccontextmanager

from fastapi import (
    HTTPException,
)

from ai_desktop_agent.server import backend_runtime, task_events, vm_access
from ai_desktop_agent.server.api_models import CreateTaskRequest, TaskStatus
from ai_desktop_agent.server.readiness import is_ready
from ai_desktop_agent.server.schedules import (
    DisposableRun,
    EnvironmentStartingError,
    Scheduler,
)
from ai_desktop_agent.server.session import _drain_task
from ai_desktop_agent.server.submissions import (
    SubmissionClaim,
    SubmissionConflictError,
    SubmissionGoneError,
    SubmissionPendingError,
    fingerprint,
    key_digest,
)
from ai_desktop_agent.server.vm_control import (
    DockerUnavailableError,
)
from ai_desktop_agent.server.vm_pool import KIND_CONTAINER
from ai_desktop_agent.vm.async_io import (
    run_display_call,
    run_vm_call,
)


async def submit_task(req: CreateTaskRequest, idempotency_key: str | None = None) -> TaskStatus:
    if idempotency_key is None:
        return await _create_new_task(req)
    try:
        async with (
            backend_runtime.task_submissions.hold(key_digest(idempotency_key)),
            _submission_claim(idempotency_key, req) as claim,
        ):
            if claim.record is not None:
                live = backend_runtime.sessions.get(claim.task_id)
                if (
                    live is None
                    and backend_runtime.active_session
                    and backend_runtime.active_session.id == claim.task_id
                ):
                    live = backend_runtime.active_session
                status = (
                    task_events.make_status(live)
                    if live is not None
                    else task_events.stored_status(claim.record)
                )
                return status.model_copy(update={"replayed": True})
            return await _create_new_task(req, claim)
    except SubmissionConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except SubmissionPendingError as error:
        raise HTTPException(
            status_code=409, detail=str(error), headers={"Retry-After": "1"}
        ) from error
    except SubmissionGoneError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error


@asynccontextmanager
async def _submission_claim(key: str, req: CreateTaskRequest):
    claim = None

    def acquire():
        nonlocal claim
        payload = req.model_dump()
        if req.workspace is None:
            del payload["workspace"]
        if req.replace_running:
            # Preserve fingerprints written before replacement was configurable.
            del payload["replace_running"]
        claim = backend_runtime.get_store().claim_submission(key_digest(key), fingerprint(payload))

    try:
        await run_display_call(acquire)
        yield claim
    finally:
        if claim is not None:
            try:
                session = claim.session
                if session is not None and session._task is not None:
                    # An abandoned HTTP request does not cancel its background task.
                    # Retain the claim until its initial durable write has finished.
                    await _drain_task(
                        asyncio.create_task(session._started.wait()), ignore_cancellation=True
                    )
            finally:
                await run_display_call(claim.close)


async def _check_scheduled_instance(scheduler: Scheduler, owner: DisposableRun):
    receipt_id = "creation-" + key_digest(owner.creation_key)
    instance = await run_vm_call(
        backend_runtime.get_pool().get_scheduled_instance, owner.vm_id, receipt_id
    )
    if instance is None:
        raise HTTPException(409, "予約した環境が見つかりません")
    await scheduler.bind_instance(owner, instance.container_id)
    if is_ready(instance.info.status, instance.info.health):
        return
    receipt = await backend_runtime.get_vm_creations().get(receipt_id)
    if (
        receipt
        and time.time() < receipt.updated_at + 600
        and instance.info.status in {"created", "running", "creating"}
        and instance.info.health in {None, "starting"}
    ):
        raise EnvironmentStartingError()
    raise HTTPException(409, "予約した環境を起動できませんでした")


async def _create_new_task(
    req: CreateTaskRequest, claim: SubmissionClaim | None = None
) -> TaskStatus:
    await run_display_call(backend_runtime.get_store().check_writable)

    try:
        vm_id = req.vm_id or await run_vm_call(vm_access.default_vm_id)
        scheduler = backend_runtime.scheduler
        owner = await scheduler.environment_owner(vm_id) if scheduler else None
        if owner:
            if claim is None or claim.digest != key_digest(owner.task_key):
                raise HTTPException(409, "この環境は予約タスク専用です")
            await _check_scheduled_instance(scheduler, owner)
        async with vm_access.vm_operation(vm_id):
            if owner:
                # Revalidate the physical target after acquiring the task handover lock.
                await _check_scheduled_instance(scheduler, owner)
            # Revalidate after waiting; a stop or deletion may have finished meanwhile.
            vm = await run_vm_call(vm_access.resolve_vm, vm_id)
            return await _start_task_on_vm(req, vm, claim)
    except DockerUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


async def _start_task_on_vm(req, vm, claim: SubmissionClaim | None = None):

    previous = [s for s in backend_runtime.sessions.values() if s.vm_id == vm.id and s.is_running]
    if previous and not req.replace_running:
        raise HTTPException(status_code=409, detail="この環境で別のタスクを実行中です")
    _check_task_replacement(previous)
    display = None
    session = None

    hybrid = (
        os.environ.get("CUA_DRIVER_ENABLED", "").lower() == "true" and vm.kind == KIND_CONTAINER
    )
    container_id = None
    if req.workspace is not None and (
        not hybrid
        or any(
            not part or part in {".", ".."} or any(ord(c) < 32 for c in part)
            for part in req.workspace.split("/")
        )
    ):
        raise HTTPException(status_code=422, detail="Documents内の作業フォルダーを指定してください")

    def connect():
        nonlocal display, container_id
        if hybrid:
            container_id = backend_runtime.get_pool().instance_id(vm.id)
        display = vm_access.connect_vm_display(vm)

    scoped_driver = None

    def create():
        nonlocal session
        session = backend_runtime.create_session(display)
        if container_id and backend_runtime.get_pool().instance_id(vm.id) == container_id:
            from ai_desktop_agent.vm.cua import CuaDesktop

            session.executor.cua = scoped_driver or CuaDesktop(container_id)
        elif req.workspace is not None:
            raise HTTPException(status_code=409, detail="対象の環境が変更されました")

    try:
        # Keep ownership even if cancellation discards the worker's return value.
        # run_display_call drains the worker before this scope releases anything.
        await run_display_call(connect)
        _check_task_replacement(previous)
        if req.workspace is not None:
            from ai_desktop_agent.vm.cua import CuaDesktop, DriverError

            if not container_id:
                raise HTTPException(status_code=409, detail="対象のコンテナを確認できません")
            scoped_driver = CuaDesktop(container_id)
            try:
                await scoped_driver.select_workspace(req.workspace)
            except (DriverError, ValueError, TimeoutError, OSError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail="指定フォルダーを開けません。場所とファイル数を確認してください",
                ) from exc
        await run_display_call(create)
        if claim is not None:
            session.bind_submission(claim, backend_runtime.get_store())
        await session.reserve_start_order()
        # Keep the old run live until the replacement is ready. It may enter
        # manual input during any of the asynchronous preparation steps.
        _check_task_replacement(previous)
        for running in previous:
            running.stop()
        if previous:
            await _drain_task(
                asyncio.gather(*(s._task for s in previous if s._task), return_exceptions=True)
            )
            if container_id and session.executor.cua is not None:
                current_id = await run_vm_call(backend_runtime.get_pool().instance_id, vm.id)
                if current_id != container_id:
                    raise HTTPException(409, "対象の環境が変更されました")
    except BaseException:
        if session is not None:
            await session.aclose()
        elif display is not None:
            await run_display_call(display.disconnect)
        raise
    session.vm_id = vm.id
    session.allow_vm_restart = req.allow_vm_restart

    webhook = backend_runtime.task_webhook
    if webhook is not None:
        store = backend_runtime.get_store()

        async def notify_webhook(success: bool) -> None:
            await webhook.task_finished(store, session.id, success)

        session.on_complete(notify_webhook)

    # 全 WebSocket 接続にセッション情報を付与して配送する
    task_events.forward_registrations(session)

    if (
        backend_runtime.active_session is None
        or session.session_order >= backend_runtime.active_session.session_order
    ):
        backend_runtime.active_session = session
    backend_runtime.sessions[session.id] = session
    task_events.remember_snapshot_change(session.id, session)

    try:
        await _drain_task(asyncio.create_task(session.start_async(req.instruction)))
    finally:
        if session._task is not None:
            session._task.add_done_callback(
                lambda _: backend_runtime.sessions.pop(session.id, None)
            )
    return task_events.make_status(session)


def _check_task_replacement(sessions):
    if any(isinstance(getattr(session, "manual_input", None), dict) for session in sessions):
        raise HTTPException(
            status_code=409, detail="手動入力を終えて再開するか、タスクを停止してください"
        )
