import pytest

from ai_desktop_agent.server import backend_runtime
from ai_desktop_agent.server.store import TaskStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    monkeypatch.setattr(backend_runtime, "store", store)
    monkeypatch.setattr(backend_runtime, "sessions", {})
    monkeypatch.setattr(backend_runtime, "active_session", None)
    for name in ("ws_state_cbs", "ws_action_cbs", "ws_error_cbs", "ws_complete_cbs"):
        monkeypatch.setattr(backend_runtime, name, [])
    return store
