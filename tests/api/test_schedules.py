import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from ai_desktop_agent.server import (
    api_models,
    backend_runtime,
    schedule_execution,
    schedules,
    submissions,
    task_submission,
    vm_access,
)
from ai_desktop_agent.server import app as server
from ai_desktop_agent.server.schedules import CreateSchedule, Scheduler
from tests.http import TEST_ACCESS_KEY, AuthenticatedClient


async def test_schedule_api_dispatch_and_restart(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))
    submit = AsyncMock(return_value=SimpleNamespace(session_id="task-1"))
    monkeypatch.setattr(task_submission, "submit_task", submit)
    scheduler = Scheduler(schedule_execution._submit_scheduled_task, tmp_path)
    scheduler.initialize()
    monkeypatch.setattr(backend_runtime, "scheduler", scheduler, raising=False)
    async with AuthenticatedClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as api:
        payload = {
            "vm_id": "vm-1",
            "instruction": "件数を確認",
            "run_at": 200,
            "request_id": str(uuid4()),
        }
        response = await api.post("/schedules", json=payload)
        assert response.status_code == 201
        item = response.json()
        assert (await api.post("/schedules", json=payload)).json() == item
        conflict = await api.post("/schedules", json=payload | {"instruction": "別の作業"})
        assert conflict.status_code == 409
        for change in ({"run_at": 99}, {"interval": 2}, {"instruction": TEST_ACCESS_KEY}):
            invalid = await api.post("/schedules", json=payload | {"request_id": None} | change)
            assert invalid.status_code == 422
        await scheduler.dispatch_due()
        submit.assert_not_awaited()
        now = 210
        restarted = Scheduler(schedule_execution._submit_scheduled_task, tmp_path)
        restarted.initialize()
        await asyncio.gather(restarted.dispatch_due(), restarted.dispatch_due())
        submit.assert_awaited_once_with(
            api_models.CreateTaskRequest(
                vm_id="vm-1", instruction="件数を確認", replace_running=False
            ),
            f"schedule-{item['id']}-200",
        )
        [finished] = (await api.get("/schedules")).json()
        assert finished["next_run"] is None
        assert finished["last_task_id"] == "task-1"
        assert (await api.delete("/schedules/" + item["id"])).is_success
        assert (await api.get("/schedules")).json() == []


async def test_retry_after_cancel_cannot_recreate_a_future_schedule(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))
    submit = AsyncMock(return_value="rebooked")
    scheduler = Scheduler(submit, tmp_path)
    scheduler.initialize()
    monkeypatch.setattr(backend_runtime, "scheduler", scheduler, raising=False)
    async with AuthenticatedClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as api:
        payload = {
            "vm_kind": "android",
            "instruction": "予定を確認",
            "run_at": 200,
            "request_id": str(uuid4()),
        }
        accepted = await api.post("/schedules", json=payload)
        assert accepted.status_code == 201
        path = "/schedules/" + accepted.json()["id"]
        assert (await api.delete(path)).is_success
        assert (await api.delete(path)).is_success

        restarted = Scheduler(submit, tmp_path)
        restarted.initialize()
        monkeypatch.setattr(backend_runtime, "scheduler", restarted)
        assert (await api.post("/schedules", json=payload)).status_code == 410
        assert (await api.get("/schedules")).json() == []
        replacement = await api.post("/schedules", json=payload | {"request_id": str(uuid4())})
        assert replacement.status_code == 201
        now = 200
        await restarted.dispatch_due()
        submit.assert_awaited_once()


async def test_cancel_another_due_schedule_while_task_admission_is_waiting(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))
    entered, release = asyncio.Event(), asyncio.Event()
    started = []

    async def submit(item, key):
        started.append(item.id)
        entered.set()
        await release.wait()
        return "started-task"

    scheduler = Scheduler(submit, tmp_path)
    scheduler.initialize()
    first = await scheduler.add(CreateSchedule(vm_id="desk-a", instruction="先の予約", run_at=200))
    second = await scheduler.add(CreateSchedule(vm_id="desk-b", instruction="後の予約", run_at=201))
    now = 205
    dispatch = asyncio.create_task(scheduler.dispatch_due())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(scheduler.remove(second.id), 2)
    finally:
        release.set()
        await dispatch
    [remaining] = await scheduler.list_all()
    assert started == [first.id]
    assert remaining.id == first.id and remaining.last_task_id == "started-task"


@pytest.mark.parametrize("failure", [HTTPException(409, "実行中"), RuntimeError()])
async def test_recurring_schedule_coalesces_missed_runs_and_records_failure(
    tmp_path, monkeypatch, failure
):
    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))
    submit = AsyncMock(side_effect=failure)
    scheduler = Scheduler(submit, tmp_path)
    scheduler.initialize()
    item = await scheduler.add(
        CreateSchedule(vm_id="desktop", instruction="確認", run_at=200, interval=86400)
    )
    now = 3 * 86400 + 201
    await scheduler.dispatch_due()
    await scheduler.dispatch_due()
    submit.assert_awaited_once()
    [saved] = await scheduler.list_all()
    assert saved.next_run == 4 * 86400 + 200
    assert saved.last_error
    assert saved.last_task_id is None
    await scheduler.remove(item.id)
    now = saved.next_run
    await scheduler.dispatch_due()
    submit.assert_awaited_once()


async def test_worker_creates_one_history_record_after_interrupted_dispatch(tmp_path, monkeypatch):
    from ai_desktop_agent.agent.llm.mock import MockLLMProvider
    from ai_desktop_agent.server.session import TaskSession
    from ai_desktop_agent.server.store import TaskStore
    from ai_desktop_agent.vm.fake import FakeDisplayBackend

    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))
    store = TaskStore(tmp_path)
    session = TaskSession(
        llm=MockLLMProvider(), display=FakeDisplayBackend(), store=store, decision=None
    )
    monkeypatch.setattr(backend_runtime, "store", store)
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    monkeypatch.setattr(vm_access, "resolve_vm", lambda vm_id: SimpleNamespace(id=vm_id))
    monkeypatch.setattr(vm_access, "connect_vm_display", lambda _: session.display)
    monkeypatch.setattr(backend_runtime, "create_session", lambda _: session)
    scheduler = Scheduler(schedule_execution._submit_scheduled_task, tmp_path)
    scheduler.initialize()
    item = await scheduler.add(
        CreateSchedule(vm_id="desktop", instruction="画面を確認", run_at=200)
    )
    now = 200
    # Recreate a crash between durable task admission and the schedule update.
    task_id = await schedule_execution._submit_scheduled_task(item, f"schedule-{item.id}-200")
    await asyncio.wait_for(session._task, 5)
    assert store.load(task_id).state == "completed"
    restarted = Scheduler(schedule_execution._submit_scheduled_task, tmp_path)
    worker = asyncio.create_task(restarted.run())
    try:
        async with asyncio.timeout(5):
            while (await restarted.list_all())[0].next_run is not None:
                await asyncio.sleep(0.01)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert (await restarted.list_all())[0].last_task_id == task_id
    assert len(list((tmp_path / "tasks").glob("*.json"))) == 1


async def test_existing_database_migrates_without_changing_fixed_targets(tmp_path):
    import sqlite3
    from contextlib import closing

    scheduler = Scheduler(AsyncMock(), tmp_path)
    scheduler.path.parent.mkdir()
    with closing(sqlite3.connect(scheduler.path)) as db, db:
        db.execute("""CREATE TABLE schedules(id TEXT PRIMARY KEY, instruction TEXT NOT NULL,
            vm_id TEXT NOT NULL,run_at INTEGER,interval INTEGER,next_run INTEGER,
            last_task_id TEXT,last_error TEXT)""")
        db.execute(
            "INSERT INTO schedules VALUES ('fixed','元の予約','desktop',100,0,NULL,'task-1',NULL)"
        )
    scheduler.initialize()
    scheduler.initialize()
    [item] = await scheduler.list_all()
    assert (item.vm_id, item.vm_kind, item.last_task_id) == ("desktop", None, "task-1")


@pytest.mark.parametrize("target", [{}, {"vm_kind": "unknown"}, {"vm_kind": "qemu", "vm_id": "vm"}])
def test_schedule_rejects_ambiguous_targets(target):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CreateSchedule(instruction="確認", run_at=200, **target)


async def test_disposable_runs_use_fresh_workspaces_and_keep_history(tmp_path, monkeypatch):
    from ai_desktop_agent.agent.llm.mock import MockLLMProvider
    from ai_desktop_agent.server.session import TaskSession
    from ai_desktop_agent.server.store import TaskStore
    from ai_desktop_agent.server.vm_creations import CreationStore, VmCreationService
    from ai_desktop_agent.server.vm_pool import VmPool
    from ai_desktop_agent.vm.fake import FakeDisplayBackend
    from tests.support.docker_fakes import _FakeDocker

    docker = _FakeDocker()
    pool = VmPool(
        client=docker, state_file=tmp_path / "vms.json", overlays_dir=str(tmp_path / "vm")
    )
    service = VmCreationService(pool, CreationStore(tmp_path / "requests"))
    monkeypatch.setattr(backend_runtime, "pool", pool)
    monkeypatch.setattr(backend_runtime, "vm_creations", service)
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    store = TaskStore(tmp_path)
    monkeypatch.setattr(backend_runtime, "store", store)
    monkeypatch.setattr(vm_access, "connect_vm_display", lambda _: FakeDisplayBackend())
    sessions = []
    release = asyncio.Event()

    def create(display):
        llm = MockLLMProvider()
        understand = llm.understand_instruction

        async def wait_for_release(*args, **kwargs):
            await release.wait()
            return await understand(*args, **kwargs)

        llm.understand_instruction = wait_for_release
        session = TaskSession(llm=llm, display=display, store=store, decision=None)
        sessions.append(session)
        return session

    monkeypatch.setattr(backend_runtime, "create_session", create)
    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))

    def start_scheduler():
        scheduler = Scheduler(
            schedule_execution._submit_scheduled_task,
            tmp_path,
            retire=schedule_execution._retire_scheduled_environment,
        )
        scheduler.initialize()
        monkeypatch.setattr(backend_runtime, "scheduler", scheduler, raising=False)
        return scheduler

    scheduler = start_scheduler()
    request = CreateSchedule(
        vm_kind="container", instruction="確認", run_at=200, interval=86400, request_id=uuid4()
    )
    item = await scheduler.add(request)
    vm_ids = set()
    try:
        for due in [200, 200 + 86400]:
            now = due
            release.clear()
            await scheduler.dispatch_due()
            run = await scheduler.reserve_environment(item.model_copy(update={"next_run": due}))
            receipt = await service.wait("creation-" + submissions.key_digest(run.creation_key))
            assert receipt.state == "succeeded"
            assert run.vm_id not in vm_ids
            vm_ids.add(run.vm_id)
            container = docker.containers.list()[0]
            container.attrs["State"]["Health"] = {"Status": "starting"}
            await scheduler.dispatch_due()
            [pending] = await scheduler.list_all()
            assert pending.next_run == due and pending.preparing
            assert await scheduler.add(request) == pending
            with pytest.raises(HTTPException, match="予約タスク専用"):
                await task_submission.submit_task(
                    api_models.CreateTaskRequest(vm_id=run.vm_id, instruction="別の指示")
                )
            container.attrs["State"]["Health"]["Status"] = "healthy"
            await scheduler.dispatch_due()
            [saved] = await scheduler.list_all()
            assert saved.last_error is None
            assert saved.next_run == due + 86400
            # A new scheduler can recover cleanup even after removing the schedule itself.
            scheduler = start_scheduler()
            if due != 200:
                await scheduler.remove(item.id)
            await scheduler.retire_finished()
            assert not container.removed and docker.volumes.items
            release.set()
            await asyncio.wait_for(sessions[-1]._task, 5)
            # A temporary daemon outage must leave the allocation available for the next sweep.
            with monkeypatch.context() as outage:

                def unavailable(*args):
                    raise OSError("Docker unavailable")

                outage.setattr(pool, "remove_scheduled_vm", unavailable)
                await scheduler.retire_finished()
                assert await scheduler.environment_owner(run.vm_id)
            await scheduler.retire_finished()
            assert container.removed and not docker.volumes.items
            assert store.load(saved.last_task_id).state == "completed"
            assert await scheduler.environment_owner(run.vm_id) is None
    finally:
        release.set()
        await service.close()


async def test_replayed_schedule_creation_reports_the_current_environment_preparation(
    tmp_path, monkeypatch
):
    scheduler = Scheduler(AsyncMock(), tmp_path)
    scheduler.initialize()
    monkeypatch.setattr(backend_runtime, "scheduler", scheduler, raising=False)
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: 100))
    async with AuthenticatedClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as api:
        payload = {
            "vm_kind": "container",
            "instruction": "表を作る",
            "run_at": 200,
            "request_id": str(uuid4()),
        }
        accepted = await api.post("/schedules", json=payload)
        assert accepted.status_code == 201
        [item] = await scheduler.list_all()
        await scheduler.reserve_environment(item)
        [current] = (await api.get("/schedules")).json()
        assert current["preparing"] is True
        replay = await api.post("/schedules", json=payload)
        assert replay.status_code == 201 and replay.json() == current


async def test_manage_schedule_persists_pause_skips_missed_runs_and_preserves_history(
    tmp_path, monkeypatch
):
    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))
    submit = AsyncMock(return_value="task-9")
    scheduler = Scheduler(submit, tmp_path)
    scheduler.initialize()
    monkeypatch.setattr(backend_runtime, "scheduler", scheduler, raising=False)
    async with AuthenticatedClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as api:
        fields = {"vm_kind": "container", "instruction": "集計", "run_at": 200, "interval": 86400}
        original = {**fields, "request_id": str(uuid4())}
        item = (await api.post("/schedules", json=original)).json()
        url = "/schedules/" + item["id"]
        pause = {**fields, "revision": 0, "paused": True}
        assert (await api.put(url, json=pause)).json()["revision"] == 1
        assert (await api.put(url, json=pause)).json()["revision"] == 1
        stale = await api.put(url, json={**pause, "instruction": "古い変更"})
        assert stale.status_code == 409
        scheduler = Scheduler(submit, tmp_path)
        scheduler.initialize()
        monkeypatch.setattr(backend_runtime, "scheduler", scheduler)
        now = 86400 + 201
        await scheduler.dispatch_due()
        submit.assert_not_awaited()
        edit = {
            **pause,
            "revision": 1,
            "paused": False,
            "instruction": "月次集計",
            "vm_kind": None,
            "vm_id": "desktop",
        }
        changed = (await api.put(url, json=edit)).json()
        due = 200 + 2 * 86400
        assert (changed["id"], changed["next_run"], changed["revision"]) == (item["id"], due, 2)
        replay = await api.post("/schedules", json=original)
        assert replay.status_code == 201 and replay.json() == changed
        now = due
        assert (await api.put(url, json={**pause, "revision": 2})).status_code == 409
        await scheduler.dispatch_due()
        run, key = submit.await_args.args
        assert (run.instruction, run.vm_id, key) == (
            "月次集計",
            "desktop",
            f"schedule-{item['id']}-{due}",
        )
        [finished] = (await api.get("/schedules")).json()
        assert finished["last_task_id"] == "task-9" and finished["revision"] == 3
        weekly = await api.put(url, json={**edit, "revision": 3, "interval": 604800})
        assert weekly.status_code == 200 and weekly.json()["next_run"] == 200 + 604800
        assert (
            await api.put(url, json={**edit, "revision": 3, "instruction": TEST_ACCESS_KEY})
        ).status_code == 422
        assert (await api.delete(url)).status_code == 200
        assert (await api.put(url, json=edit)).status_code == 404


async def test_expired_paused_one_time_schedule_needs_new_future_date(tmp_path, monkeypatch):
    now = 100
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: now))
    scheduler = Scheduler(AsyncMock(return_value="task-1"), tmp_path)
    scheduler.initialize()
    item = await scheduler.add(
        CreateSchedule(vm_id="desktop", run_at=110, instruction="明細を確認")
    )
    settings = {"vm_id": item.vm_id, "instruction": item.instruction, "run_at": 110}
    await scheduler.update(item.id, schedules.UpdateSchedule(**settings, paused=True, revision=0))
    now = 120
    with pytest.raises(HTTPException) as error:
        await scheduler.update(
            item.id, schedules.UpdateSchedule(**settings, paused=False, revision=1)
        )
    assert error.value.status_code == 422
    settings["run_at"] = 150
    await scheduler.update(item.id, schedules.UpdateSchedule(**settings, paused=False, revision=1))
    now = 150
    await scheduler.dispatch_due()
    [result] = await scheduler.list_all()
    assert result.next_run is None and result.last_task_id == "task-1"
