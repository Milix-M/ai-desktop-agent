import io
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai_desktop_agent.evaluation import desktop
from ai_desktop_agent.evaluation.cases import (
    CASES,
)
from ai_desktop_agent.vm.fake import FakeDisplayBackend


def archive_file(data, *, link=False):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        info = tarfile.TarInfo("file")
        if link:
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
        else:
            info.size = len(data)
        archive.addfile(info, None if link else io.BytesIO(data))
    return output.getvalue()


@pytest.fixture
def environment(monkeypatch):
    case = CASES[0]
    container = Mock()
    container.id = "owned-evaluation-container"
    container.attrs = {"NetworkSettings": {"Ports": {"5900/tcp": [{"HostPort": "5900"}]}}}
    container.get_archive.side_effect = lambda _: ([archive_file(case.initial.encode())], {})
    client = Mock()
    client.containers.run.return_value = container
    client.containers.list.return_value = [container]
    network = SimpleNamespace(id="owned-evaluation-network", remove=Mock())
    client.networks.create.return_value = network
    client.networks.list.return_value = [network]
    monkeypatch.setattr(desktop, "VNCClient", FakeDisplayBackend)
    monkeypatch.setattr(desktop, "wait_desktop", lambda _: None)
    monkeypatch.setattr(
        desktop, "prepare_case", lambda *args: {case.filename: case.initial.encode()}
    )
    return client, container
