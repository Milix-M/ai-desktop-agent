import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from ai_desktop_agent.actions.executor import ActionExecutor
from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import ActionDecision
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.vm.fake import FakeDisplayBackend


async def test_cancel_releases_held_key():
    display = FakeDisplayBackend()
    pressed = threading.Event()
    display.key_down = Mock(side_effect=lambda key: pressed.set())
    display.key_up = Mock()
    task = asyncio.create_task(
        ActionExecutor(display).execute(
            Action(ActionType.KEY_HOLD, {"key": "shift", "duration_ms": 1000})
        )
    )
    assert await asyncio.to_thread(pressed.wait, 5)
    display.key_down.assert_called_once_with("shift")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    display.key_up.assert_called_once_with("shift")


async def test_failed_hold_releases_key(monkeypatch):
    display = FakeDisplayBackend()
    display.key_down = Mock()
    display.key_up = Mock()

    async def fail(_):
        raise RuntimeError("wait failed")

    monkeypatch.setattr(asyncio, "sleep", fail)
    assert not await ActionExecutor(display).execute(
        Action(ActionType.KEY_HOLD, {"key": "shift", "duration_ms": 1000})
    )
    display.key_up.assert_called_once_with("shift")


async def test_repeated_cancellation_does_not_release_display_ownership_before_key_up_finishes():
    display = FakeDisplayBackend()
    pressed, releasing, released = threading.Event(), threading.Event(), threading.Event()
    display.key_down = Mock(side_effect=lambda key: pressed.set())

    def key_up(key):
        releasing.set()
        assert released.wait(5)

    display.key_up = Mock(side_effect=key_up)
    action = Action(ActionType.KEY_HOLD, {"key": "shift", "duration_ms": 10000})
    model = MockLLMProvider()
    model.decide_next_action = AsyncMock(return_value=ActionDecision(action, "hold", 1, "hold"))
    session = TaskSession(llm=model, display=display, decision=None)
    await session.start_async("キーを長押しする")
    try:
        assert await asyncio.to_thread(pressed.wait, 2)
        session.stop()
        assert await asyncio.to_thread(releasing.wait, 2)
        session.stop()
        done, _ = await asyncio.wait([session._task], timeout=0.1)
        assert not done and session.is_running and display.is_connected
    finally:
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await session._task
        await session.aclose()
    assert not display.is_connected
    display.key_up.assert_called_once_with("shift")
