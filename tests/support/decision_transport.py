import httpx
import pytest

from ai_desktop_agent.agent.decision.provider import OpenRouterClefProvider, WorkersAiClefProvider


@pytest.fixture
def transport(monkeypatch):
    original = httpx.AsyncClient.__init__
    observed = []
    opened = []

    def install(handler):
        def handle(request):
            observed.append(request)
            return handler(request)

        def client(instance, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handle)
            original(instance, **kwargs)
            opened.append(instance)

        monkeypatch.setattr(httpx.AsyncClient, "__init__", client)
        return observed

    install.opened = opened
    return install


def provider(kind, **kwargs):
    if kind == "workers":
        return WorkersAiClefProvider(account_id="local-account", api_token="local-token", **kwargs)
    return OpenRouterClefProvider(api_key="local-token", **kwargs)
