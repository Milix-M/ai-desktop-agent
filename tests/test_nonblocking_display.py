import asyncio
import threading
from unittest.mock import Mock

import pytest
from httpx import ASGITransport

from ai_desktop_agent.actions.executor import ActionExecutor
from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.server.app import app
from ai_desktop_agent.vm.vnc_client import VNCClient
from tests.http import AuthenticatedClient as AsyncClient


async def test_stop_is_served_while_typing_and_worker_drains():
    entered = threading.Event()
    release = threading.Event()
    sent = []
    display = VNCClient()
    display._connected = True
    display._client = Mock()

    def press(key):
        sent.append(key)
        entered.set()
        assert release.wait(5)

    display._client.keyPress.side_effect = press
    task = asyncio.create_task(
        ActionExecutor(display).execute(Action(ActionType.TYPE, {"text": "a" * 100}))
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await asyncio.wait_for(client.get("/health"), timeout=0.5)
            assert response.status_code == 200
        display.request_stop()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()  # no new owner until the in-flight key finishes
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sent == ["a"]


@pytest.mark.parametrize("timeout, frames, elapsed", [(1.2, 3, 1.3), (0.4, 1, 0.4)])
async def test_still_wait_counts_capture_time_and_caps_the_final_sleep(
    monkeypatch, timeout, frames, elapsed
):
    from types import SimpleNamespace

    from ai_desktop_agent.actions import executor as module
    from ai_desktop_agent.vm.fake import FakeDisplayBackend

    display = FakeDisplayBackend(32, 32)
    capture = display.capture_raw
    clock = 0.0

    def slow_frame():
        nonlocal clock
        clock += 0.3
        return capture()

    async def sleep(seconds):
        nonlocal clock
        clock += seconds

    display.capture_raw = Mock(side_effect=slow_frame)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(**(vars(asyncio) | {"sleep": sleep})))
    assert await ActionExecutor(display).wait_for_still(timeout) is None
    assert display.capture_raw.call_count == frames
    assert clock == pytest.approx(elapsed)


@pytest.mark.parametrize("waiter", ["display", "session"])
async def test_cancelled_request_suspends_while_its_worker_drains(monkeypatch, waiter):
    import anyio

    from ai_desktop_agent.server.session import _drain_task
    from ai_desktop_agent.vm.async_io import wait_for_worker

    wait = wait_for_worker if waiter == "display" else _drain_task
    loop = asyncio.get_running_loop()
    worker = loop.create_future()
    started, cancelled = asyncio.Event(), asyncio.Event()
    shield = Mock(wraps=asyncio.shield)
    monkeypatch.setattr(asyncio, "shield", shield)

    async def request():
        started.set()
        try:
            await wait(worker)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async with anyio.create_task_group() as group:
        group.start_soon(request)
        await started.wait()
        group.cancel_scope.cancel()
        with anyio.CancelScope(shield=True):
            try:
                for _ in range(20):
                    await asyncio.sleep(0)
                assert not cancelled.is_set() and not worker.done()
                assert shield.call_count <= 3
            finally:
                worker.set_result(None)
    assert cancelled.is_set()
