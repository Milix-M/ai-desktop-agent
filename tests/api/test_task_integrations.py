import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.llm.types import ActionDecision
from ai_desktop_agent.agent.output import TaskOutput
from ai_desktop_agent.privacy import REDACTED
from ai_desktop_agent.server import app as server
from ai_desktop_agent.server import backend_runtime, vm_access
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.server.store import TaskRecord, TaskStore
from ai_desktop_agent.server.webhook import TaskWebhook
from ai_desktop_agent.vm.fake import FakeDisplayBackend
from tests.http import AuthenticatedClient

SECRET = "webhook-test-secret-0123456789abcdef"


async def test_result_export_preserves_values_and_excludes_task_history(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    monkeypatch.setattr(backend_runtime, "store", store)
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    data = {"注文番号": [9007199254740993], "残り": 0, "注記": SECRET}
    store.save(
        TaskRecord(
            "orders",
            "指示には内部メモを含む",
            "completed",
            result=[
                TaskOutput(summary="発送待ち一覧", data=data),
                TaskOutput(summary="確認済み"),
            ],
        )
    )
    # Old records may predate the result field entirely.
    (store._dir / "legacy.json").write_text('{"id":"legacy","state":"completed"}')
    transport = httpx.ASGITransport(app=server.app)
    async with (
        AuthenticatedClient(transport=transport, base_url="http://test") as api,
        httpx.AsyncClient(transport=transport, base_url="http://test") as anonymous,
    ):
        path = "/tasks/orders/result.json"
        assert (await anonymous.get(path)).status_code == 401
        response = await api.get(path)
        assert response.status_code == 200
        assert response.headers["Content-Type"] == "application/json"
        assert (
            response.headers["Content-Disposition"] == 'attachment; filename="result-orders.json"'
        )
        assert response.json() == {
            "task_id": "orders",
            "result": [
                {"summary": "発送待ち一覧", "data": {**data, "注記": REDACTED}},
                {"summary": "確認済み", "data": None},
            ],
        }
        assert (await api.get("/tasks/legacy/result.json")).json() == {
            "task_id": "legacy",
            "result": [],
        }
        assert (await api.get("/tasks/missing/result.json")).status_code == 404


@pytest.mark.parametrize(
    "data_json",
    ['{"orders":[{"count":0,"count":5}]}', '{"orders":{"[REDACTED]":0,"sensitive-result-key":5}}'],
)
async def test_ambiguous_result_data_keeps_only_the_verified_summary(
    tmp_path, monkeypatch, data_json
):
    monkeypatch.setenv("RESULT_API_KEY", "sensitive-result-key")
    store = TaskStore(tmp_path)
    decision = ActionDecision(
        Action(ActionType.SUBTASK_COMPLETE, {"summary": "一覧を確認", "data_json": data_json}),
        "画面確認",
        1.0,
        "一覧を確認した",
    )
    session = TaskSession(
        llm=MockLLMProvider(decide_result=decision),
        display=FakeDisplayBackend(),
        store=store,
        decision=None,
    )
    assert await session.run("一覧を確認する")
    assert TaskStore(tmp_path).load(session.id).result == [TaskOutput(summary="一覧を確認")]


async def test_task_result_survives_reload_and_is_signed_for_webhook(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    session = TaskSession(
        llm=MockLLMProvider(
            decide_result=ActionDecision(
                Action(
                    ActionType.SUBTASK_COMPLETE,
                    {"summary": "発送待ち0件", "data_json": '{"count":0}'},
                ),
                "画面確認",
                1.0,
                "発送待ち一覧が空",
            )
        ),
        display=FakeDisplayBackend(),
        store=store,
        decision=None,
    )
    monkeypatch.setattr(backend_runtime, "store", store)
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    monkeypatch.setattr(vm_access, "resolve_vm", lambda vm_id: SimpleNamespace(id=vm_id))
    monkeypatch.setattr(vm_access, "connect_vm_display", lambda _: session.display)
    monkeypatch.setattr(backend_runtime, "create_session", lambda _: session)

    deliveries = []
    delivered = asyncio.Event()

    def receive(request):
        deliveries.append(request)
        if len(deliveries) == 1:
            return httpx.Response(503)
        delivered.set()
        return httpx.Response(204)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(receive)) as outgoing,
        AuthenticatedClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        ) as api,
    ):
        webhook = TaskWebhook("https://receiver.example.com/desktop", SECRET, outgoing)
        monkeypatch.setattr(backend_runtime, "task_webhook", webhook)
        delivery = asyncio.create_task(webhook.run())
        try:
            response = await api.post(
                "/tasks", json={"instruction": "発送待ちの件数を返す", "vm_id": "desktop"}
            )
            assert response.status_code == 200
            assert await asyncio.wait_for(session._task, 5)
            await asyncio.wait_for(delivered.wait(), 5)
            detail = (await api.get(f"/tasks/{response.json()['session_id']}")).json()
        finally:
            delivery.cancel()
            await asyncio.gather(delivery, return_exceptions=True)

    first, request = deliveries
    assert first.content == request.content and first.headers == request.headers
    payload = json.loads(request.content)
    assert payload["event_id"] == request.headers["X-Desktop-Agent-Event-Id"]
    assert (
        payload["result"] == detail["result"] == [{"summary": "発送待ち0件", "data": {"count": 0}}]
    )
    assert payload["state"] == detail["state"] == "completed"
    assert payload["task_id"] == detail["id"]
    assert request.headers["X-Desktop-Agent-Signature"] == (
        "sha256=" + hmac.new(SECRET.encode(), request.content, hashlib.sha256).hexdigest()
    )
    assert "instruction" not in payload and "actions" not in payload


async def test_mcp_submission_cannot_stop_an_existing_task(tmp_path, monkeypatch):
    monkeypatch.setattr(backend_runtime, "store", TaskStore(tmp_path))
    active = SimpleNamespace(vm_id="desktop", is_running=True, stop=Mock())
    monkeypatch.setattr(backend_runtime, "sessions", {"active": active})
    monkeypatch.setattr(vm_access, "resolve_vm", lambda vm_id: SimpleNamespace(id=vm_id))
    connect = Mock()
    monkeypatch.setattr(vm_access, "connect_vm_display", connect)

    async with AuthenticatedClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as api:
        response = await api.post(
            "/tasks",
            headers={"Idempotency-Key": "replay-000000000001"},
            json={"instruction": "件数を返す", "vm_id": "desktop", "replace_running": False},
        )
    assert response.status_code == 409
    active.stop.assert_not_called()
    connect.assert_not_called()
