import struct
from types import SimpleNamespace

import pytest
from twisted.internet.testing import StringTransport

from ai_desktop_agent.vm import vnc_transport
from ai_desktop_agent.vm.vnc_client import VNCClient


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr(
        vnc_transport, "reactor", SimpleNamespace(callFromThread=lambda fn, *args: fn(*args))
    )
    delays = []
    monkeypatch.setattr("ai_desktop_agent.vm.vnc_client.time.sleep", delays.append)
    factory = vnc_transport.ManagedVNCFactory()
    proxy = vnc_transport.ManagedVNCProxy(factory, timeout=0.2)
    protocol = vnc_transport.ManagedVNCProtocol()
    protocol.factory = factory
    protocol.transport = StringTransport()
    proxy.transport_connected(protocol)
    factory.clientConnectionMade(protocol)
    display = VNCClient()
    display._client, display._connected = proxy, True
    display._width, display._height = 100, 80
    yield SimpleNamespace(
        display=display, protocol=protocol, transport=protocol.transport, delays=delays
    )
    display.disconnect()


def events(wire):
    raw = wire.transport.value()
    result = []
    while raw:
        kind = raw[0]
        assert kind in {4, 5}
        length = 8 if kind == 4 else 6
        assert len(raw) >= length
        if kind == 5:
            _, buttons, x, y = struct.unpack("!BBHH", raw[:length])
            result.append(("pointer", buttons, x, y))
        else:
            _, down, _, key = struct.unpack("!BBHI", raw[:length])
            result.append(("key", down, key))
        raw = raw[length:]
    return result
