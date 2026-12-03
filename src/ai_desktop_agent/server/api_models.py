"""Request and response models for the desktop HTTP API."""

from typing import Annotated

from fastapi import (
    Query,
)
from pydantic import BaseModel, Field, StringConstraints

from ai_desktop_agent.agent.output import TaskOutput
from ai_desktop_agent.server import backend_runtime
from ai_desktop_agent.server.workspaces import IDENTIFIER_PATTERN


class CreateTaskRequest(BaseModel):
    instruction: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)
    ]
    vm_id: str | None = None  # 省略時は稼働中の既定VM
    allow_vm_restart: bool = False  # エージェント判断でのVM再起動を許可
    replace_running: bool = True
    workspace: str | None = Field(default=None, min_length=1, max_length=500)


class TaskStatus(BaseModel):
    server_id: str = Field(default_factory=lambda: backend_runtime.server_id)
    session_id: str | None
    state: str
    is_running: bool
    action_count: int
    success_count: int
    failure_count: int
    subtasks: list[dict] = []
    current_subtask_index: int = 0
    vm_id: str | None = None
    revision: int = 0
    session_order: int = 0
    manual_input: dict | None = None
    replayed: bool = False


class ResumeTaskRequest(BaseModel):
    manual_input_id: str | None = Field(default=None, max_length=64)
    allow_screen_share: bool = False


ControlSessionId = Annotated[
    str | None, Query(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
]


class VmStatus(BaseModel):
    running: bool
    status: str
    health: str | None = None
    name: str | None = None
    qmp_status: str | None = None


class VmInfoModel(BaseModel):
    id: str
    name: str
    status: str
    health: str | None = None
    vnc_port: int = 0
    ws_port: int = 0
    vnc_host: str = ""
    managed: bool = True
    kind: str = "qemu"
    adb_port: int = 0
    workspace_tools: bool = False


VmId = Annotated[str, StringConstraints(pattern=rf"^{IDENTIFIER_PATTERN}$")]


class CreateVmRequest(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    kind: str | None = None  # qemu（既定） / container / android。省略時は qemu


class StoredActionItem(BaseModel):
    action_type: str
    params: dict = {}
    description: str = ""
    success: bool = True
    error_message: str = ""
    duration_ms: float = 0.0
    at: float = 0.0
    reasoning: str = ""
    confidence: float = 1.0
    subtask_description: str | None = None
    expected_outcome: str | None = None
    verification_success: bool | None = None


class TaskSummary(BaseModel):
    id: str
    instruction: str
    state: str
    success: bool | None = None
    action_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    updated_at: float = 0.0
    vm_id: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_calls: int = 0
    decision_calls: int = 0
    decision_escalations: int = 0
    stop_reason: str | None = None
    error_message: str = ""
    session_order: int = 0


class TaskDetail(TaskSummary):
    result: list[TaskOutput] = []
    actions: list[StoredActionItem] = []
    subtasks: list[dict] = []
    current_subtask_index: int = 0
    goal: dict = {}
    created_at: float = 0.0
    execution_limits: dict = {}
    execution_usage: dict = {}


class TaskResultExport(BaseModel):
    task_id: str
    result: list[TaskOutput]


def _to_summary(d: dict) -> TaskSummary:
    return TaskSummary(
        id=d.get("id", ""),
        instruction=d.get("instruction", ""),
        state=d.get("state", "idle"),
        success=d.get("success"),
        action_count=d.get("action_count", 0),
        success_count=d.get("success_count", 0),
        failure_count=d.get("failure_count", 0),
        updated_at=d.get("updated_at", 0.0),
        vm_id=d.get("vm_id"),
        prompt_tokens=d.get("prompt_tokens", 0),
        completion_tokens=d.get("completion_tokens", 0),
        llm_calls=d.get("llm_calls", 0),
        decision_calls=d.get("decision_calls", 0),
        decision_escalations=d.get("decision_escalations", 0),
        stop_reason=d.get("stop_reason"),
        error_message=d.get("error_message", ""),
        session_order=d.get("session_order", 0),
    )
