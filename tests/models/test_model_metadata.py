"""A model's metadata is untrusted, including when the JSON syntax is valid."""

import json

import httpx
import pytest

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.budget import ExecutionLimits
from ai_desktop_agent.agent.llm.types import (
    ActionDecision,
    DecompositionResult,
    RecoveryPlan,
    RecoveryStrategy,
    UnderstandingResult,
    VerificationResult,
)
from ai_desktop_agent.agent.state import Subtask
from ai_desktop_agent.server import app as server
from ai_desktop_agent.server import backend_runtime
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskStore
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from tests.http import AuthenticatedClient
from tests.support.model_metadata import CORRUPTIONS, metadata_reply
from tests.support.model_transport import completion, llm_with_transport

# The keys name the wire stage and the invalid metadata, not an implementation helper.


@pytest.mark.parametrize("case", CORRUPTIONS)
async def test_invalid_metadata_stops_before_input_or_completion_and_keeps_readable_history(
    tmp_path, monkeypatch, case, session_retry_sleep
):
    requests = []
    actions = 0

    def respond(request):
        nonlocal actions
        stage = json.loads(request.content)["response_format"]["json_schema"]["name"]
        requests.append(stage)
        if stage == "action_decision":
            actions += 1
        return completion(json.dumps(metadata_reply(stage, case, action_number=actions or 1)))

    provider = await llm_with_transport(respond)
    display = FakeDisplayBackend()
    store = TaskStore(tmp_path)
    session = TaskSession(
        llm=provider,
        display=display,
        store=store,
        decision=None,
        limits=ExecutionLimits(max_requests=25, max_seconds=10),
    )
    assert await session.run("inspect the visible report without entering text") is False
    assert display.text_inputs == [] and display.key_combos == [] and not display.is_connected
    record = TaskStore(tmp_path).load(session.id)
    assert record is not None and record.state == "failed" and record.success is False
    assert record.stop_reason == "execution_error" and record.error_message
    group, field = case.split(".")
    assert field.split("-")[0] in record.error_message
    assert all(item.action_type == "subtask_complete" for item in record.actions)
    if group in {"understand", "plan", "action"}:
        assert record.actions == [] and record.current_subtask_index == 0
    else:
        assert record.current_subtask_index == 0
        assert requests.count("verify_result") == 1
    monkeypatch.setattr(backend_runtime, "store", TaskStore(tmp_path))
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    async with AuthenticatedClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as client:
        response = await client.get(f"/tasks/{session.id}")
    assert response.status_code == 200
    assert response.json()["error_message"] == record.error_message


@pytest.mark.parametrize("omit_optional_metadata", [False, True])
async def test_valid_unicode_and_legacy_defaults_remain_usable(
    tmp_path, omit_optional_metadata, session_retry_sleep
):
    text = "売上報告 👩‍💻 café\n"
    actions = 0

    def respond(request):
        nonlocal actions
        stage = json.loads(request.content)["response_format"]["json_schema"]["name"]
        if stage == "action_decision":
            actions += 1
        data = metadata_reply(stage, "action.valid", text, action_number=actions or 1)
        if omit_optional_metadata:
            for field in (
                "intent",
                "target_application",
                "constraints",
                "reasoning",
                "evidence",
                "expected_effect",
                "confidence",
            ):
                data.pop(field, None)
            if stage == "initial_plan":
                data["subtasks"] = [{"description": "inspect"}]
        return completion(json.dumps(data))

    provider = await llm_with_transport(respond)
    display = FakeDisplayBackend()
    session = TaskSession(llm=provider, display=display, store=TaskStore(tmp_path), decision=None)
    assert await session.run("売上報告を入力する") is True
    saved = TaskStore(tmp_path).load(session.id)
    assert display.text_inputs == [text] and not display.is_connected
    assert saved.state == "completed" and saved.success is True and saved.stop_reason is None
    assert [item.action_type for item in saved.actions] == ["type", "subtask_complete"]
    assert saved.actions[0].params["text"] == text


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: Action(ActionType.SUBTASK_COMPLETE, description={"invalid": True}),
            id="action-description-object",
        ),
        pytest.param(
            lambda: Action(ActionType.SUBTASK_COMPLETE, description="invalid \ud800"),
            id="action-description-unicode",
        ),
        pytest.param(
            lambda: UnderstandingResult("inspect", None, ("no typing",), ""), id="constraints-tuple"
        ),
        pytest.param(
            lambda: DecompositionResult((Subtask("s1", "inspect"),), ""), id="subtasks-tuple"
        ),
        pytest.param(lambda: DecompositionResult([{}], ""), id="untyped-subtask"),
        pytest.param(lambda: ActionDecision({}, "", 1, ""), id="untyped-action"),
        pytest.param(
            lambda: ActionDecision(Action(ActionType.SUBTASK_COMPLETE), "", 1, "", 1),
            id="zoom-flag",
        ),
        pytest.param(lambda: VerificationResult("false", "", ""), id="verification-flag"),
        pytest.param(lambda: RecoveryPlan("give_up", [], "", False), id="untyped-strategy"),
        pytest.param(
            lambda: RecoveryPlan(RecoveryStrategy.GIVE_UP, (), "", False), id="actions-tuple"
        ),
        pytest.param(
            lambda: RecoveryPlan(RecoveryStrategy.GIVE_UP, [{}], "", False),
            id="untyped-recovery-action",
        ),
        pytest.param(
            lambda: RecoveryPlan(RecoveryStrategy.GIVE_UP, [], "", "false"), id="recovery-flag"
        ),
    ],
)
def test_an_alternate_provider_cannot_construct_unsafe_response_objects(factory):
    with pytest.raises(ValueError):
        factory()


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_retries", True),
        ("max_retries", 0.5),
        ("max_retries", float("nan")),
        ("timeout_seconds", False),
        ("timeout_seconds", float("inf")),
        ("timeout_seconds", float("nan")),
        ("timeout_seconds", 10**1000),
        ("description", "unpaired \ud800"),
        ("expected_outcome", None),
    ],
    ids=[
        "boolean-retries",
        "fractional-retries",
        "nan-retries",
        "boolean-timeout",
        "infinite-timeout",
        "nan-timeout",
        "huge-timeout",
        "invalid-unicode",
        "null-outcome",
    ],
)
def test_subtask_metadata_cannot_bypass_its_bounds_or_break_history(field, value):
    with pytest.raises(ValueError, match=field):
        Subtask(**({"id": "s1", "description": "inspect"} | {field: value}))
