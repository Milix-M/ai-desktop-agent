import pytest

from ai_desktop_agent.server import app as server
from ai_desktop_agent.server.store import TaskStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    monkeypatch.setattr(server, "_store", store)
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_active_session", None)
    for name in ("_ws_state_cbs", "_ws_action_cbs", "_ws_error_cbs", "_ws_complete_cbs"):
        monkeypatch.setattr(server, name, [])
    return store
