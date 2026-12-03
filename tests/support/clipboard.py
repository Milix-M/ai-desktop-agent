from struct import pack
from unittest.mock import Mock

import pytest

from ai_desktop_agent.vm.clipboard import (
    CAPS,
    NOTIFY,
    PROVIDE,
    TEXT,
    ClipboardClient,
)


def server_message(flags, payload=b""):
    body = pack("!I", flags) + payload
    return pack("!Bxxxi", 3, -len(body)) + body


@pytest.fixture
def protocol():
    client = ClipboardClient()
    client.transport = Mock()
    client.factory = Mock()
    client._handler = client._handleExpected
    client.expect(client._handleConnection, 1)
    return client


def negotiate(protocol):
    protocol.dataReceived(server_message(CAPS | TEXT | NOTIFY | PROVIDE, pack("!I", 0)))
