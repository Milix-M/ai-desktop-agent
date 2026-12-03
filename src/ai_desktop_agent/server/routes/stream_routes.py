"""Authenticated status and display streams."""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from anyio import CancelScope
from fastapi import (
    APIRouter,
    WebSocket,
    WebSocketDisconnect,
)

from ai_desktop_agent.privacy import redact_data
from ai_desktop_agent.server import backend_runtime, task_events, vm_access
from ai_desktop_agent.server.persistence import StorageError
from ai_desktop_agent.server.vm_control import (
    DockerUnavailableError,
)
from ai_desktop_agent.server.websocket_io import close_websocket
from ai_desktop_agent.vm.async_io import (
    run_vm_call,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.websocket("/vnc/{vm_id}")
async def vnc_stream(ws: WebSocket, vm_id: str):
    from fastapi import HTTPException

    from ai_desktop_agent.server.vnc_proxy import proxy_vnc

    try:
        vm = await run_vm_call(vm_access.resolve_vm, vm_id, require_ready=False)
    except (HTTPException, DockerUnavailableError, StorageError):
        await ws.close(1008)
        return

    if vm.id == vm_access.ADB_DEVICE_ID:
        await ws.close(1008)
        return

    def input_authority():
        for session in backend_runtime.sessions.values():
            if (
                session.vm_id == vm.id
                and session.is_running
                and session._manual_resume is not None
                and not session._manual_resume.is_set()
            ):
                return session._input_authority
        return None

    await proxy_vnc(ws, vm.vnc_host or "vm", input_authority=input_authority)


@asynccontextmanager
async def _controller_connection():
    controller = backend_runtime.vm_controller()
    try:
        yield controller
    finally:
        close = getattr(controller, "close", None)
        if callable(close):
            await run_vm_call(close)


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    """WebSocket エンドポイント。

    フロントエンドが接続し、リアルタイムでエージェントの状態を受け取る。
    コールバックはグローバルレジストリに登録し、セッション生死をまたいで存続する。
    """
    await ws.accept()
    logger.info("WebSocket 接続")
    outbound: asyncio.Queue[dict] = asyncio.Queue(maxsize=256)
    server_id = backend_runtime.server_id
    overloaded = False

    def enqueue(payload: dict) -> None:
        nonlocal overloaded
        if overloaded:
            return
        if payload["type"] != "pong":
            payload = {**payload, "server_id": server_id}
        try:
            outbound.put_nowait(redact_data(payload))
        except asyncio.QueueFull:
            overloaded = True

    async def deliver() -> int:
        while True:
            payload = await outbound.get()
            if overloaded or not await task_events.send_json(ws, payload):
                return 1013

    async def receive() -> int:
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return 1000
            if message.get("text") != "ping":
                return 1003
            enqueue({"type": "pong"})

    # セッションのイベントを WebSocket に転送する。
    # 先頭引数にセッションを受け取り、送信先の選別用IDを付与する。
    # 送信は5秒で打ち切る（死んだ接続へのsend_json無限待ちで
    # セッション全体が固まるのを防ぐ。実測で発生済み）。
    def on_state(session, state, ctx):
        enqueue(
            {
                "type": "state",
                "session_id": session.id,
                "vm_id": getattr(session, "vm_id", None),
                "state": state.value,
                "manual_input": getattr(session, "manual_input", None),
                "revision": session.loop.transition_count,
                "session_order": session.session_order,
                "subtask_index": ctx.current_subtask_index,
                "subtask_count": len(ctx.subtasks),
                "action_count": len(ctx.action_history),
                "subtasks": task_events.subtask_list(ctx),
            },
        )

    def on_action(session, action, success):
        enqueue(
            {
                "type": "action",
                "session_id": session.id,
                "vm_id": getattr(session, "vm_id", None),
                "action_type": action.action_type.value,
                "session_order": session.session_order,
                "description": action.description,
                "success": success,
            },
        )

    def on_error(session, error):
        enqueue(
            {
                "type": "error",
                "session_id": session.id,
                "vm_id": getattr(session, "vm_id", None),
                "message": error,
                "session_order": session.session_order,
            },
        )

    def on_complete(session, success):
        enqueue(
            {
                "type": "complete",
                "session_id": session.id,
                "vm_id": getattr(session, "vm_id", None),
                "success": success,
                "revision": session.loop.transition_count,
                "session_order": session.session_order,
            },
        )

    # グローバルレジストリに登録（常に）
    backend_runtime.ws_state_cbs.append(on_state)
    backend_runtime.ws_action_cbs.append(on_action)
    backend_runtime.ws_error_cbs.append(on_error)
    backend_runtime.ws_complete_cbs.append(on_complete)

    def on_deleted(task_id: str) -> None:
        enqueue({"type": "task_deleted", "session_id": task_id})

    backend_runtime.ws_deleted_cbs.add(on_deleted)

    # 現在アクティブなセッションにも登録
    if backend_runtime.active_session:
        task_events.forward_registrations(backend_runtime.active_session)

    pumps: list[asyncio.Task] = []
    close_code = 1000
    try:
        # Read the fence first: a task created during the scan must never be cleared
        # just because its initial state was not yet present in that scan.
        through_order = await asyncio.to_thread(backend_runtime.get_store().current_session_order)
        enqueue(
            {
                "type": "snapshot",
                "through_session_order": through_order,
                "tasks": [s.model_dump() for s in await task_events.task_snapshot()],
            }
        )
        pumps = [asyncio.create_task(deliver()), asyncio.create_task(receive())]
        done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            close_code = max(close_code, await task)
    except WebSocketDisconnect:
        logger.info("WebSocket 切断")
    except Exception:
        close_code = 1011
    finally:
        # ASGI hosts may cancel repeatedly while a client disconnects.
        with CancelScope(shield=True):
            for task in pumps:
                task.cancel()
            # 切断時にグローバルレジストリから除去
            with contextlib.suppress(ValueError):
                backend_runtime.ws_state_cbs.remove(on_state)
            with contextlib.suppress(ValueError):
                backend_runtime.ws_action_cbs.remove(on_action)
            with contextlib.suppress(ValueError):
                backend_runtime.ws_error_cbs.remove(on_error)
            with contextlib.suppress(ValueError):
                backend_runtime.ws_complete_cbs.remove(on_complete)
            backend_runtime.ws_deleted_cbs.discard(on_deleted)
            await asyncio.gather(*pumps, return_exceptions=True)
            await close_websocket(ws, code=close_code)


# ── ヘルパー ──────────────────────────────────────────
