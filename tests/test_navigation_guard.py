import io
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import ActionDecision
from ai_desktop_agent.agent.state import Goal, Subtask
from ai_desktop_agent.server.navigation_guard import NavigationGuard
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from ai_desktop_agent.vm.screenshot import Screenshot

BACK = Action(ActionType.KEY_PRESS, {"key": "escape"})
TAP = Action(ActionType.LEFT_CLICK, {"x": 15, "y": 20})


def screen(tick=0, modal=True):
    image = Image.new("RGB", (360, 640), "#bbbbbb")
    draw = ImageDraw.Draw(image)
    if modal:
        draw.rectangle((25, 80, 330, 550), fill="white")
    draw.rectangle((tick * 4, 8, tick * 4 + 4, 14), fill="black")
    data = io.BytesIO()
    image.save(data, format="PNG")
    return Screenshot(data.getvalue(), *image.size)


async def test_alternating_dismissals_on_animated_view_stop_before_dispatch():
    session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
    session.loop.start(Goal("leave the current view"))
    session.loop.understanding_done()
    session.loop.plan_ready([Subtask("s1", "leave the current view")])
    session._capture_screenshot = AsyncMock(side_effect=[screen(i) for i in range(5)])
    session._decide_action = AsyncMock(
        side_effect=[
            ActionDecision(a, "dismiss", 1.0, "close") for a in (BACK, TAP, BACK, BACK, BACK)
        ]
    )
    session.executor.wait_for_still = AsyncMock()
    try:
        for _ in range(5):
            await session._execute_phase()
            if session.loop.state.value == "verifying":
                session.loop.verify_success()
        assert [r.action for r in session.loop.context.action_history] == [BACK, TAP, BACK]
        assert session._failure[0] == "navigation_stalled"
        assert "タップ(15,20)" in session._decide_action.await_args.args[2].error_message
    finally:
        await session.aclose()


def test_new_screen_or_subtask_allows_navigation_again():
    guard = NavigationGuard()
    for target, frame in [("one", screen(modal=False)), ("two", screen())]:
        for action in (BACK, TAP, BACK):
            guard.record("one", screen(), action)
        assert guard.needs_zoom(TAP)
        assert guard.blocks(BACK)
        assert not guard.observe(target, frame)
        assert not guard.blocks(BACK)


def drag(x, y, end_y):
    return Action(ActionType.DRAG, {"start_x": x, "start_y": y, "end_x": x + 5, "end_y": end_y})


async def test_failed_swipes_prompt_an_alternative_before_another_dispatch():
    session = TaskSession(llm=MockLLMProvider(), display=FakeDisplayBackend())
    session.loop.start(Goal("return to the list"))
    session.loop.understanding_done()
    session.loop.plan_ready([Subtask("list", "return to the list")])
    session._capture_screenshot = AsyncMock(side_effect=[screen(i) for i in range(4)])
    first, second, third = drag(170, 330, 40), drag(180, 430, 12), drag(210, 470, 15)
    session._decide_action = AsyncMock(
        side_effect=[
            ActionDecision(a, "navigate", 1.0, "target") for a in (first, second, third, TAP)
        ]
    )
    session.executor.wait_for_still = AsyncMock()
    try:
        for _ in range(4):
            await session._execute_phase()
            if session.loop.state.value == "verifying":
                session.loop.verify_success()
        assert [r.action for r in session.loop.context.action_history] == [first, second, TAP]
        assert "上向きの画面移動" in session._decide_action.await_args.args[2].error_message
    finally:
        await session.aclose()


def test_scroll_alias_direction_and_changed_view():
    guard = NavigationGuard()
    up = drag(15, 320, 40)
    for a in (up, Action(ActionType.SCROLL, {"direction": "down", "amount": 1})):
        guard.record("list", screen(), a)
        guard.observe("list", screen(1))
    assert guard.blocks(up)
    assert not guard.blocks(drag(15, 40, 320))
    guard.observe("list", screen(modal=False))
    assert not guard.blocks(up)


def test_repeated_scroll_route_resets_after_interaction():
    guard = NavigationGuard()
    forward, reverse = drag(40, 320, 40), drag(40, 40, 320)
    for _ in range(2):
        for frame, action in ((screen(), forward), (screen(modal=False), reverse)):
            guard.observe("list", frame)
            assert not guard.blocks(action)
            guard.record("list", frame, action)
    assert guard.observe("list", screen(1))
    assert guard.blocks(forward)
    assert not guard.blocks(reverse)
    guard.record("list", screen(), TAP)
    guard.observe("list", screen())
    assert not guard.blocks(forward)


async def test_click_origin_frames_and_original_goal_reach_actor():
    from ai_desktop_agent.server.session import _image_hash

    llm = MockLLMProvider()
    llm.supports_reference_frames = True
    llm.decide_next_action = AsyncMock(return_value=ActionDecision(BACK, "", 1, "done"))
    session = TaskSession(llm=llm, display=FakeDisplayBackend())
    session._instruction = "visit the item once"
    session.loop.start(Goal("reach the next level"))
    session.loop.understanding_done()
    step = Subtask("visit", "open item")
    session.loop.plan_ready([step])
    origin = screen()
    key = _image_hash(origin.content_bytes)
    session._evidence_frames[key] = origin.image_bytes
    session._visited_clicks[(step.id, key)] = 0
    try:
        await session._decide_action(step, screen(modal=False))
        args = llm.decide_next_action.await_args.kwargs
        assert args["goal"].description == "visit the item once"
        assert args["prior_frames"] == (origin.image_bytes,)
        await session._decide_action(Subtask("other", "other"), screen(modal=False))
        assert "prior_frames" not in llm.decide_next_action.await_args.kwargs
    finally:
        await session.aclose()
