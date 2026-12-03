"""Use real backend startup and task APIs to arbitrate Android setup ownership."""

import asyncio
import json

import httpx
import pytest

from ai_desktop_agent.server import app as server
from ai_desktop_agent.server import backend_runtime
from tests.http import AuthenticatedClient
from tests.support.android_task_handover import backend as backend


@pytest.mark.parametrize("finish", ["stop", "complete"])
async def test_setup_skips_only_live_tasks_and_resumes_after_their_real_lifecycle(backend, finish):
    async with server.lifespan(server.app):
        assert backend.store.load("old-running").state == "interrupted"
        setup = backend.services[0]
        await asyncio.to_thread(setup.ensure)
        assert backend.attempts == ["and-first", "and-other"]
        assert not backend.setup_file.exists()
        backend.attempts.clear()

        async with AuthenticatedClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        ) as api:

            async def start(vm_id):
                response = await api.post(
                    "/tasks", json={"instruction": "inspect report", "vm_id": vm_id}
                )
                assert response.status_code == 200, response.text
                session = backend.sessions[-1]
                await asyncio.wait_for(session.llm.entered.wait(), 2)
                assert response.json()["session_id"] == session.id and session.is_running
                return session

            first = await start("and-first")
            await asyncio.to_thread(setup.ensure)
            assert backend.attempts == ["and-other"]
            backend.attempts.clear()
            other = await start("and-other")
            await asyncio.to_thread(setup.ensure)
            assert backend.attempts == [] and not backend.setup_file.exists()

            async def finish_session(session):
                if finish == "stop":
                    response = await api.post(
                        "/tasks/current/stop",
                        params={"vm_id": session.vm_id, "session_id": session.id},
                    )
                    assert response.status_code == 200 and response.json()["status"] == "stopped"
                    result = await asyncio.gather(session._task, return_exceptions=True)
                    assert isinstance(result[0], asyncio.CancelledError)
                else:
                    session.llm.release.set()
                    assert await asyncio.wait_for(asyncio.shield(session._task), 3) is True
                assert not session.is_running and not session.display.is_connected
                assert backend.store.load(session.id).state == (
                    "failed" if finish == "stop" else "completed"
                )

            await finish_session(first)
            assert other.is_running
            await asyncio.to_thread(setup.ensure)
            assert backend.attempts == ["and-first"]
            backend.attempts.clear()
            await finish_session(other)
            setup.complete = True
            await asyncio.to_thread(setup.ensure)
            assert backend.attempts == ["and-first", "and-other"]
            state = json.loads(backend.setup_file.read_text())
            assert set(state) == {"and-first", "and-other"}
            assert all(record["done"] for record in state.values())
            assert {record["data_id"] for record in state.values()} == {
                "container:container-and-first",
                "container:container-and-other",
            }
            backend.attempts.clear()
            await asyncio.to_thread(setup.ensure)
            assert backend.attempts == []
    backend.pool.close.assert_called_once()
    assert backend_runtime.android_provisioner is None and not backend_runtime.sessions
