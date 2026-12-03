"""Durable creation receipts across response loss and a real backend replacement."""

import asyncio
import os
import uuid

import pytest

from ai_desktop_agent.server.networks import LABEL_PROJECT
from tests.support.live_vm_creations import CreationProject

pytestmark = [
    pytest.mark.desktop_integration,
    pytest.mark.skipif(os.environ.get("RUN_DESKTOP_SMOKE") != "1", reason="real Docker opt-in"),
]


@pytest.fixture
async def project(tmp_path):
    project = CreationProject(tmp_path)
    try:
        await project.boot()
        yield project
    finally:
        project.close()


async def completed(api, job_id):
    for _ in range(150):
        response = await api.get("/vm-creations/" + job_id)
        assert response.status_code == 200, response.text
        record = response.json()
        if record["state"] in {"succeeded", "failed"}:
            return record
        await asyncio.sleep(0.1)
    pytest.fail("creation did not reach a terminal state")


async def test_response_loss_and_backend_replacement_do_not_duplicate_a_created_desktop(project):
    headers = {"Idempotency-Key": "retry-desktop-" + uuid.uuid4().hex}
    payload = {"kind": "container", "name": "保存する作業環境"}
    async with project.api() as api:
        accepted = await api.post("/vm-creations", json=payload, headers=headers)
        assert accepted.status_code == 202, accepted.text
        # Do not use the first outcome: a caller may lose it after the server accepted it.
        replay = await api.post("/vm-creations", json=payload, headers=headers)
        assert replay.status_code in (200, 202), replay.text
        assert replay.json()["id"] == accepted.json()["id"]
        result = await completed(api, replay.json()["id"])
        assert result["state"] == "succeeded", result
        vm_id = result["vm_id"]
        assert len(project.targets(vm_id)) == 1
    await project.replace_backend()
    async with project.api() as api:
        replay = await api.post("/vm-creations", json=payload, headers=headers)
        assert replay.status_code == 200, replay.text
        assert replay.json()["vm_id"] == vm_id
        assert len(project.targets(vm_id)) == 1
        assert (await api.delete("/vms/" + vm_id)).status_code == 200
        replay = await api.post("/vm-creations", json=payload, headers=headers)
        assert replay.status_code == 200 and replay.json()["vm_id"] == vm_id
        assert project.targets(vm_id) == []


async def test_a_crashed_copy_is_cleaned_up_without_replaying_the_creation(project):
    os.mkfifo(project.root / "vm/desktop.qcow2")
    headers = {"Idempotency-Key": "retry-copy-" + uuid.uuid4().hex}
    payload = {"kind": "qemu", "name": "中断する環境"}
    async with project.api() as api:
        accepted = await api.post("/vm-creations", json=payload, headers=headers)
        assert accepted.status_code == 202, accepted.text
        job_id, vm_id = accepted.json()["id"], accepted.json()["vm_id"]
    writer = await project.writer_for_copy()
    try:
        assert len(project.targets(vm_id)) == 1  # the owned copy helper, not a guest
        await project.replace_backend()
        async with project.api() as api:
            result = await completed(api, job_id)
            assert result["state"] == "failed" and result["error_status"] == 503, result
            assert project.targets(vm_id) == []
            replay = await api.post("/vm-creations", json=payload, headers=headers)
            assert replay.status_code == 200 and replay.json()["state"] == "failed"
            assert project.targets(vm_id) == []
    finally:
        os.close(writer)


async def test_duplicate_backend_cannot_rewrite_live_history_or_attach_to_desktops(project):
    async with project.api() as api:
        accepted = await api.post(
            "/vm-creations",
            json={"kind": "container", "name": "二重起動の検査"},
            headers={"Idempotency-Key": "ownership-" + uuid.uuid4().hex},
        )
        assert accepted.status_code == 202, accepted.text
        result = await completed(api, accepted.json()["id"])
        assert result["state"] == "succeeded", result

    seeded = project.backend.exec_run(
        [
            "/app/.venv/bin/python",
            "-c",
            "from ai_desktop_agent.server.store import TaskRecord, TaskStore; "
            "store=TaskStore(); "
            "store.save(TaskRecord(id='owner-active', instruction='save report', "
            "state='executing'))",
        ]
    )
    assert seeded.exit_code == 0, seeded.output
    async with project.api() as api:
        before = (await api.get("/tasks/owner-active")).json()
        assert before["state"] == "executing"

    duplicate = project.spawn_backend()
    result = await asyncio.to_thread(duplicate.wait, timeout=20)
    assert result["StatusCode"] != 0
    assert "同じ保存先" in duplicate.logs().decode(errors="replace")
    duplicate.reload()
    assert set(duplicate.attrs["NetworkSettings"]["Networks"]) == {project.control.name}
    async with project.api() as api:
        assert (await api.get("/health")).status_code == 200
        assert (await api.get("/tasks/owner-active")).json() == before

    # SIGKILL releases the kernel lease even though its lock file remains on disk.
    await project.replace_backend()
    async with project.api() as api:
        restored = (await api.get("/tasks/owner-active")).json()
        assert restored["state"] == "interrupted"
        assert restored["success"] is False
        assert restored["instruction"] == before["instruction"]


async def test_disposable_schedule_removes_desktop_and_home_but_keeps_result(project):
    import time

    async with project.api() as api:
        response = await api.post(
            "/schedules",
            json={
                "instruction": "画面を確認",
                "vm_kind": "container",
                "run_at": int(time.time()) + 2,
            },
        )
        assert response.status_code == 201, response.text
        async with asyncio.timeout(180):
            while True:
                [schedule] = (await api.get("/schedules")).json()
                assert not schedule["last_error"], schedule
                if schedule["last_task_id"]:
                    task = (await api.get("/tasks/" + schedule["last_task_id"])).json()
                    if task["state"] in {"completed", "failed"} and not project.targets(
                        task["vm_id"]
                    ):
                        break
                await asyncio.sleep(0.5)
            while project.client.volumes.list(
                filters={"label": f"{LABEL_PROJECT}={project.project}"}
            ):
                await asyncio.sleep(0.2)
        assert task["state"] == "completed", task
        assert schedule["next_run"] is None
