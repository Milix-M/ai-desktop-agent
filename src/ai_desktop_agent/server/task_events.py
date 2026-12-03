"""Build consistent task snapshots and notify subscribers."""

import asyncio
import inspect

from fastapi import (
    WebSocket,
)

from ai_desktop_agent.server import backend_runtime
from ai_desktop_agent.server.api_models import TaskStatus
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskRecord


def stored_status(record: TaskRecord) -> TaskStatus:
    return TaskStatus(
        session_id=record.id,
        state=record.state,
        is_running=False,
        action_count=len(record.actions),
        success_count=sum(a.success for a in record.actions),
        failure_count=sum(not a.success for a in record.actions),
        subtasks=record.subtasks,
        current_subtask_index=record.current_subtask_index,
        vm_id=record.vm_id,
        revision=record.revision,
        session_order=record.session_order,
    )


def remember_snapshot_change(task_id: str, session: TaskSession | None) -> None:
    for changes in backend_runtime.snapshot_readers.values():
        changes[task_id] = session


async def task_snapshot() -> list[TaskStatus]:
    """Merge history with starts, completions and deletions occurring during its scan."""
    token = object()
    changes: dict[str, TaskSession | None] = {s.id: s for s in backend_runtime.sessions.values()}
    if backend_runtime.active_session is not None:
        changes.setdefault(backend_runtime.active_session.id, backend_runtime.active_session)
    backend_runtime.snapshot_readers[token] = changes
    try:
        while True:
            records = await asyncio.to_thread(backend_runtime.get_store().latest_per_vm)
            # Removing a selected record exposes the preceding task on that VM.
            # Keep tracking changes during the reread, including another deletion.
            if not any(
                record["id"] in changes and changes[record["id"]] is None for record in records
            ):
                break
        for session in backend_runtime.sessions.values():
            changes.setdefault(session.id, session)
        if backend_runtime.active_session is not None:
            changes.setdefault(backend_runtime.active_session.id, backend_runtime.active_session)
        statuses: dict[str, TaskStatus] = {}
        for record in records:
            statuses[record["vm_id"]] = TaskStatus(
                session_id=record["id"],
                vm_id=record["vm_id"],
                state=record["state"],
                is_running=False,
                action_count=record["action_count"],
                success_count=record["success_count"],
                failure_count=record["failure_count"],
                subtasks=record["subtasks"],
                current_subtask_index=record["current_subtask_index"],
                revision=record["revision"],
                session_order=record["session_order"],
            )
        for session in changes.values():
            if session is None or session.vm_id is None:
                continue
            status = make_status(session)
            previous = statuses.get(session.vm_id)
            if previous is None or status.session_order >= previous.session_order:
                statuses[session.vm_id] = status
        return list(statuses.values())
    finally:
        backend_runtime.snapshot_readers.pop(token, None)


async def send_json(ws: WebSocket, payload: dict, timeout: float = 5.0) -> bool:
    """WebSocketへ送信する（打ち切り付き）。

    死んだ接続への ``send_json`` 無限待ちでセッション全体が固まるのを防ぐ。
    タイムアウト・送信エラーは黙って捨てる（切断検出は受信側で行う）。
    """
    try:
        await asyncio.wait_for(ws.send_json(payload), timeout=timeout)
        return True
    except Exception:
        return False


async def fanout(cbs: list, *args) -> None:
    """WSレジストリの全コールバックに配送する。"""
    for cb in list(cbs):
        result = cb(*args)
        if inspect.isawaitable(result):
            await result


def forward_registrations(session: TaskSession) -> None:
    """セッションのイベントをWSレジストリへ転送するラッパを登録する。

    WS接続ごとに呼ばれるが、同一セッションへの重複登録は
    ログ二重表示の原因になるため初回のみ登録する。
    ラッパはグローバルレジストリを参照するため、1組あれば
    後から接続したWSにも配送される。
    """
    if getattr(session, "_ws_forwarded", False):
        return
    session._ws_forwarded = True  # type: ignore[attr-defined]

    async def _st(st, cx):
        await fanout(backend_runtime.ws_state_cbs, session, st, cx)

    async def _ac(a, ok):
        await fanout(backend_runtime.ws_action_cbs, session, a, ok)

    async def _er(e):
        await fanout(backend_runtime.ws_error_cbs, session, e)

    async def _co(ok):
        await fanout(backend_runtime.ws_complete_cbs, session, ok)

    session.on_state_change(_st)
    session.on_action(_ac)
    session.on_error(_er)
    session.on_complete(_co)


def make_status(session: TaskSession) -> TaskStatus:
    ctx = session.loop.context
    return TaskStatus(
        session_id=session.id,
        state=(
            "understanding"
            if session.is_running and session.loop.state.value == "idle"
            else session.loop.state.value
        ),
        is_running=session.is_running,
        action_count=len(ctx.action_history),
        success_count=ctx.success_count,
        failure_count=ctx.failure_count,
        subtasks=[{"id": s.id, "description": s.description} for s in ctx.subtasks],
        current_subtask_index=ctx.current_subtask_index,
        vm_id=getattr(session, "vm_id", None),
        revision=session.loop.transition_count,
        session_order=getattr(session, "session_order", 0),
        manual_input=getattr(session, "manual_input", None),
    )


def subtask_list(ctx) -> list[dict]:
    """WS配信用のサブタスク一覧。"""
    return [{"id": s.id, "description": s.description} for s in ctx.subtasks]
