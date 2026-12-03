"""Schedule management endpoints."""

from fastapi import APIRouter

from ai_desktop_agent.server import backend_runtime
from ai_desktop_agent.server.schedules import (
    CreateSchedule,
    Schedule,
    UpdateSchedule,
)

router = APIRouter()


@router.post("/schedules", response_model=Schedule, status_code=201)
async def add_schedule(req: CreateSchedule):
    return await backend_runtime.scheduler.add(req)


@router.get("/schedules", response_model=list[Schedule])
async def list_schedules():
    return await backend_runtime.scheduler.list_all()


@router.put("/schedules/{schedule_id}", response_model=Schedule)
async def update_schedule(schedule_id: str, req: UpdateSchedule):
    return await backend_runtime.scheduler.update(schedule_id, req)


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(schedule_id: str):
    await backend_runtime.scheduler.remove(schedule_id)
    return {"status": "deleted"}
