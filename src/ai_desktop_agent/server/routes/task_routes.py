"""Task submission, history and operator controls."""

import asyncio
import inspect
from typing import Annotated

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Query,
    Response,
)

from ai_desktop_agent.agent.state import AgentState
from ai_desktop_agent.server import backend_runtime, task_events, task_submission
from ai_desktop_agent.server.api_models import (
    ControlSessionId,
    CreateTaskRequest,
    ResumeTaskRequest,
    StoredActionItem,
    TaskDetail,
    TaskResultExport,
    TaskStatus,
    TaskSummary,
    _to_summary,
)
from ai_desktop_agent.server.persistence import DeletionError
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskRecord
from ai_desktop_agent.vm.async_io import (
    run_display_call,
)

router = APIRouter()


@router.post("/tasks", response_model=TaskStatus)
async def create_task(
    req: CreateTaskRequest,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
    ] = None,
) -> TaskStatus:
    """新しいタスクを作成し、バックグラウンドで実行開始する。

    vm_id 省略時は稼働中の既定VMを使う。複数VMで並列実行できる。
    """
    return await task_submission.submit_task(req, idempotency_key)


def _current_session() -> TaskSession | None:
    if backend_runtime.active_session is not None:
        return backend_runtime.active_session
    # Removing or stopping the latest VM can leave other VMs' tasks running.
    return max(
        backend_runtime.sessions.values(), key=lambda session: session.session_order, default=None
    )


@router.get("/tasks/current", response_model=TaskStatus)
async def get_current_task(vm_id: str | None = None) -> TaskStatus:
    """現在のタスク状態を返す。

    ライブセッションがなければ、永続化された最新タスクを返す
    （ブラウザリロード後も状態が分かるように）。
    """
    if vm_id is not None:
        statuses = await task_events.task_snapshot()
        match = next((s for s in statuses if s.vm_id == vm_id), None)
        if match is not None:
            return match
    elif (session := _current_session()) is not None:
        return task_events.make_status(session)
    latest = await asyncio.to_thread(backend_runtime.get_store().latest) if vm_id is None else None
    if latest is not None:
        return task_events.stored_status(latest)
    return TaskStatus(
        session_id=None,
        state="idle",
        is_running=False,
        action_count=0,
        success_count=0,
        failure_count=0,
        vm_id=vm_id,
    )


@router.get("/tasks", response_model=list[TaskSummary])
async def list_tasks(limit: int = Query(default=20, ge=1, le=1000)) -> list[TaskSummary]:
    """タスク履歴を新しい順に返す。"""
    records = await asyncio.to_thread(backend_runtime.get_store().summaries, limit=limit)
    return [_to_summary(record) for record in records]


def _load_task_record(task_id: str) -> TaskRecord:
    rec = backend_runtime.get_store().load(task_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="task not found")
    return rec


@router.get("/tasks/{task_id}/result.json", response_model=TaskResultExport)
def export_task_result(task_id: str) -> Response:
    """保存済みの実行結果を UTF-8 の JSON ファイルとして返す。"""
    rec = _load_task_record(task_id)
    document = TaskResultExport(task_id=rec.id, result=rec.result)
    return Response(
        content=document.model_dump_json(indent=2) + "\n",
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="result-{rec.id}.json"'},
    )


@router.get("/tasks/{task_id}", response_model=TaskDetail)
async def get_task(task_id: str) -> TaskDetail:
    """タスク詳細（操作履歴つき）を返す。リロード後のログ復元用。"""
    rec = await asyncio.to_thread(_load_task_record, task_id)
    d = rec.to_dict()
    summary = _to_summary(d)
    return TaskDetail(
        **summary.model_dump(),
        result=rec.result,
        actions=[StoredActionItem(**a) for a in d.get("actions", [])],
        subtasks=d.get("subtasks", []),
        current_subtask_index=d.get("current_subtask_index", 0),
        goal=d.get("goal", {}),
        created_at=d.get("created_at", 0.0),
        execution_limits=d.get("execution_limits", {}),
        execution_usage=d.get("execution_usage", {}),
    )


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: str) -> dict[str, str]:
    """タスク履歴を1件削除する。実行中なら先に停止する。"""
    from fastapi import HTTPException

    session = backend_runtime.sessions.get(task_id)
    if (
        session is None
        and backend_runtime.active_session
        and backend_runtime.active_session.id == task_id
    ):
        session = backend_runtime.active_session
    if session is not None:
        task = session._task
        if task is None:
            raise HTTPException(
                status_code=409,
                detail="タスクを開始しています。開始後にもう一度削除してください",
                headers={"Retry-After": "1"},
            )
        session.stop()
        await asyncio.gather(task, return_exceptions=True)
        if session._cleanup_task is not None:
            await asyncio.shield(session._cleanup_task)
        backend_runtime.sessions.pop(task_id, None)
    if backend_runtime.active_session is session:
        backend_runtime.active_session = None

    deleted = False

    def remove():
        nonlocal deleted
        try:
            deleted = backend_runtime.get_store().delete(task_id)
        except DeletionError as error:
            # A failed directory sync cannot restore an entry already unlinked.
            deleted = error.removed
            raise

    try:
        await run_display_call(remove)
    finally:
        # run_display_call drains the worker even when the HTTP request is cancelled.
        if deleted:
            task_events.remember_snapshot_change(task_id, None)
            for notify in backend_runtime.ws_deleted_cbs:
                notify(task_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="task not found")
    return {"status": "deleted"}


def _control_session(vm_id: str | None, session_id: str | None = None) -> TaskSession | None:
    if vm_id is None:
        session = _current_session()
    else:
        session = next(
            (
                s
                for s in reversed(list(backend_runtime.sessions.values()))
                if s.vm_id == vm_id and s.is_running
            ),
            None,
        )
    if session_id is not None and (session is None or session.id != session_id):
        raise HTTPException(
            status_code=409,
            detail="操作対象のタスクは終了したか、切り替わりました。状態を確認してください",
        )
    # No await between this comparison and the caller's synchronous control method:
    # another submission cannot replace the session in the middle of the operation.
    return session


@router.post("/tasks/current/pause")
async def pause_task(
    vm_id: str | None = None, session_id: ControlSessionId = None
) -> dict[str, str]:
    session = _control_session(vm_id, session_id)
    if session:
        notification = session.pause()
        if notification is None and session.loop.state != AgentState.PAUSED:
            raise HTTPException(409, "現在の状態では一時停止できません")
        if inspect.isawaitable(notification):
            await asyncio.shield(notification)
        return {"status": "paused"}
    return {"status": "no_session"}


@router.post("/tasks/current/resume")
async def resume_task(
    vm_id: str | None = None,
    req: ResumeTaskRequest | None = None,
    session_id: ControlSessionId = None,
) -> dict[str, str]:
    session = _control_session(vm_id, session_id)
    if session:
        if isinstance(getattr(session, "manual_input", None), dict):
            try:
                notification = session.resume(
                    manual_input_id=req.manual_input_id if req else None,
                    allow_screen_share=req.allow_screen_share if req else False,
                )
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error
        else:
            notification = session.resume()
            if notification is None and session.loop.state != AgentState.EXECUTING:
                raise HTTPException(409, "現在の状態では再開できません")
        if inspect.isawaitable(notification):
            await asyncio.shield(notification)
        return {"status": "resumed"}
    return {"status": "no_session"}


@router.post("/tasks/current/stop")
async def stop_task(
    vm_id: str | None = None, session_id: ControlSessionId = None
) -> dict[str, str]:
    session = _control_session(vm_id, session_id)
    if session:
        session.stop()
        return {"status": "stopped"}
    return {"status": "no_session"}


# ── VM 管理（デバッグ用） ─────────────────────────────
