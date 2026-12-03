"""Submit scheduled work and retire disposable environments."""

from fastapi import (
    HTTPException,
)

from ai_desktop_agent.server import backend_runtime, task_submission, vm_access
from ai_desktop_agent.server.api_models import CreateTaskRequest
from ai_desktop_agent.server.schedules import (
    DisposableRun,
    EnvironmentStartingError,
    Schedule,
)
from ai_desktop_agent.server.submissions import (
    key_digest,
)
from ai_desktop_agent.vm.async_io import (
    VmCreationBusyError,
    run_vm_call,
)


async def _submit_scheduled_task(item: Schedule, key: str) -> str:
    vm_id = item.vm_id
    if item.vm_kind:
        scheduler = backend_runtime.scheduler
        run = await scheduler.reserve_environment(item)
        try:
            receipt = await backend_runtime.get_vm_creations().submit(
                run.creation_key, "予約実行 · " + run.vm_id, item.vm_kind, disposable=True
            )
        except VmCreationBusyError as error:
            raise EnvironmentStartingError() from error
        if receipt.state in {"queued", "running"}:
            raise EnvironmentStartingError()
        if receipt.state == "failed":
            raise HTTPException(receipt.error_status, receipt.error)
        if not receipt.disposable or receipt.vm_id != run.vm_id:
            raise HTTPException(409, "予約した環境の作成結果が一致しません")
        vm_id, key = run.vm_id, run.task_key
    status = await task_submission.submit_task(
        CreateTaskRequest(instruction=item.instruction, vm_id=vm_id, replace_running=False),
        key,
    )
    assert status.session_id is not None
    return status.session_id


async def _retire_scheduled_environment(run: DisposableRun) -> bool:
    receipt = await backend_runtime.get_vm_creations().get(
        "creation-" + key_digest(run.creation_key)
    )
    if receipt is None:
        return True
    if receipt.state in {"queued", "running"}:
        return False
    if not receipt.disposable or receipt.vm_id != run.vm_id:
        raise RuntimeError("環境作成の記録が一致しません")
    async with vm_access.vm_operation(run.vm_id):
        if any(s.vm_id == run.vm_id and s.is_running for s in backend_runtime.sessions.values()):
            return False
        await run_vm_call(
            backend_runtime.get_pool().remove_scheduled_vm, run.vm_id, run.instance_id, receipt.id
        )
    return True
