import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image
from twisted.internet.defer import Deferred
from twisted.internet.error import ConnectionLost
from twisted.python.failure import Failure

from ai_desktop_agent.vm import vnc_transport


class TestProtocol(vnc_transport.ManagedVNCProtocol):
    __test__ = False

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.values = []

    def invalid(self):
        raise ValueError("invalid input")

    def nothing(self):
        return None

    def echo(self, value):
        self.values.append(value)
        return value

    def delayed(self):
        self.deferred = Deferred()
        self.entered.set()
        return self.deferred

    def captureScreen(self, output, format="png"):  # noqa: N802, A002
        Image.new("RGB", (32, 32), "white").save(output, format=format)
        return self

    def keyPress(self, key):  # noqa: N802
        self.values.append(key)
        self.factory.clientConnectionLost(None, Failure(ConnectionLost("server disconnected")))
        return self


@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setattr(
        vnc_transport, "reactor", SimpleNamespace(callFromThread=lambda fn, *args: fn(*args))
    )
    factory = vnc_transport.ManagedVNCFactory()
    factory.protocol = TestProtocol
    proxy = vnc_transport.ManagedVNCProxy(factory, timeout=0.1)
    protocol = TestProtocol()
    protocol.factory = factory
    protocol.transport = SimpleNamespace(abortConnection=Mock(), write=Mock())
    proxy.transport_connected(protocol)
    factory.clientConnectionMade(protocol)
    yield proxy, protocol
    proxy.disconnect()
