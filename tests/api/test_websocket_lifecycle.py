import asyncio
from types import SimpleNamespace

import pytest
from anyio import create_task_group

from ai_desktop_agent.server import backend_runtime, task_events, websocket_io
from ai_desktop_agent.server.routes import stream_routes, task_routes
from ai_desktop_agent.server.store import TaskRecord, TaskStore
from tests.support.websocket_lifecycle import Viewer


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(backend_runtime, "store", TaskStore(tmp_path))
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    for name in ("ws_state_cbs", "ws_action_cbs", "ws_error_cbs", "ws_complete_cbs"):
        monkeypatch.setattr(backend_runtime, name, [])


def assert_no_registrations():
    assert not backend_runtime.ws_state_cbs
    assert not backend_runtime.ws_action_cbs
    assert not backend_runtime.ws_error_cbs
    assert not backend_runtime.ws_complete_cbs
    assert not backend_runtime.ws_deleted_cbs


async def test_connected_viewers_observe_deletion_even_for_an_older_history_record(store):
    history = backend_runtime.get_store()
    for order, task_id in enumerate(("old", "current"), start=1):
        history.save(
            TaskRecord(task_id, "保存する", "completed", vm_id="desktop", session_order=order)
        )
    viewers = [Viewer(), Viewer()]
    async with create_task_group() as group:
        for viewer in viewers:
            group.start_soon(stream_routes.websocket_endpoint, viewer)
        async with asyncio.timeout(2):
            for viewer in viewers:
                initial = await viewer.sent.get()
                assert [task["session_id"] for task in initial["tasks"]] == ["current"]
            await task_routes.delete_task("old")
            for viewer in viewers:
                assert await viewer.sent.get() == {
                    "type": "task_deleted",
                    "session_id": "old",
                    "server_id": initial["server_id"],
                }
                await viewer.incoming.put({"type": "websocket.disconnect"})
    assert_no_registrations()


@pytest.mark.parametrize("fault", ["write-error", "write-timeout", "queue-overload"])
async def test_delivery_failure_cancels_receive_and_releases_callbacks_without_peer_cooperation(
    store, monkeypatch, fault
):
    original = task_events.send_json

    async def bounded_send(ws, payload):
        return await original(ws, payload, timeout=0.03)

    monkeypatch.setattr(task_events, "send_json", bounded_send)
    viewer = Viewer(fault)
    endpoint = asyncio.create_task(stream_routes.websocket_endpoint(viewer))
    try:
        await asyncio.wait_for(viewer.sending.wait(), 1)
        if fault == "queue-overload":
            session = SimpleNamespace(id="task", vm_id="desktop", session_order=1)
            for _ in range(300):
                await task_events.fanout(
                    backend_runtime.ws_error_cbs, session, "controlled backlog"
                )
            viewer.release.set()
        await asyncio.wait_for(asyncio.shield(endpoint), 0.5)
        assert 1013 in viewer.close_codes
        assert viewer.read_cancelled.is_set()
        if fault == "write-timeout":
            assert viewer.write_cancelled.is_set()
        assert_no_registrations()
    finally:
        viewer.release.set()
        endpoint.cancel()
        await asyncio.gather(endpoint, return_exceptions=True)


@pytest.mark.parametrize(
    "message",
    [
        {"type": "websocket.receive", "text": "unsupported"},
        {"type": "websocket.receive", "bytes": b"ping"},
    ],
)
async def test_invalid_control_messages_close_explicitly_and_release_callbacks(store, message):
    viewer = Viewer()
    endpoint = asyncio.create_task(stream_routes.websocket_endpoint(viewer))
    try:
        assert (await asyncio.wait_for(viewer.sent.get(), 1))["type"] == "snapshot"
        await viewer.incoming.put(message)
        await asyncio.wait_for(asyncio.shield(endpoint), 0.3)
        assert 1003 in viewer.close_codes
        assert_no_registrations()
    finally:
        endpoint.cancel()
        await asyncio.gather(endpoint, return_exceptions=True)


async def test_a_stalled_close_is_bounded_after_receive_and_callbacks_are_released(
    store, monkeypatch
):
    monkeypatch.setattr(websocket_io, "CLOSE_TIMEOUT", 0.03)
    viewer = Viewer("write-error")
    close_cancelled = asyncio.Event()

    async def close(code=1000):
        assert_no_registrations()
        assert viewer.read_cancelled.is_set()
        viewer.close_codes.append(code)
        try:
            await asyncio.Event().wait()
        finally:
            close_cancelled.set()

    viewer.close = close
    await asyncio.wait_for(stream_routes.websocket_endpoint(viewer), 0.5)
    assert close_cancelled.is_set()
    assert viewer.close_codes == [1013]


async def test_cancellation_releases_both_pumps_and_all_registrations(store):
    viewer = Viewer("write-timeout")
    endpoint = asyncio.create_task(stream_routes.websocket_endpoint(viewer))
    await asyncio.wait_for(viewer.sending.wait(), 1)
    endpoint.cancel()
    with pytest.raises(asyncio.CancelledError):
        await endpoint
    assert viewer.write_cancelled.is_set()
    assert viewer.read_cancelled.is_set()
    assert_no_registrations()


async def test_a_peer_disconnect_cancels_a_blocked_send(store):
    viewer = Viewer("write-timeout")
    endpoint = asyncio.create_task(stream_routes.websocket_endpoint(viewer))
    try:
        await asyncio.wait_for(viewer.sending.wait(), 1)
        await viewer.incoming.put({"type": "websocket.disconnect"})
        await asyncio.wait_for(asyncio.shield(endpoint), 0.5)
        assert viewer.write_cancelled.is_set()
        assert_no_registrations()
    finally:
        endpoint.cancel()
        await asyncio.gather(endpoint, return_exceptions=True)


async def test_ping_still_receives_pong_and_keeps_the_connection_available(store):
    viewer = Viewer()
    endpoint = asyncio.create_task(stream_routes.websocket_endpoint(viewer))
    try:
        assert (await asyncio.wait_for(viewer.sent.get(), 1))["type"] == "snapshot"
        for _ in range(3):
            await viewer.incoming.put({"type": "websocket.receive", "text": "ping"})
            assert await asyncio.wait_for(viewer.sent.get(), 1) == {"type": "pong"}
        assert not endpoint.done() and not viewer.closed.is_set()
    finally:
        endpoint.cancel()
        await asyncio.gather(endpoint, return_exceptions=True)


async def test_close_does_not_swallow_external_cancellation():
    class Closing:
        async def close(self, code):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await websocket_io.close_websocket(Closing())


async def test_asgi_cancel_scope_cannot_interrupt_cleanup_halfway(store):
    viewer = Viewer("write-timeout")
    async with create_task_group() as group:
        group.start_soon(stream_routes.websocket_endpoint, viewer)
        await asyncio.wait_for(viewer.sending.wait(), 1)
        group.cancel_scope.cancel()
    assert viewer.read_cancelled.is_set()
    assert viewer.write_cancelled.is_set()
    assert viewer.closed.is_set()
    assert_no_registrations()
