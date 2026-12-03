import asyncio
import uuid

import pytest

from ai_desktop_agent.vm.vnc_client import VNCClient


@pytest.fixture
async def terminal(desktop):
    token = uuid.uuid4().hex
    title, proof = "Metadata " + token, "/tmp/metadata-" + token
    ready = proof + "-ready"
    env = {"DISPLAY": ":0", "XAUTHORITY": "/home/agent/.Xauthority"}
    display, window = VNCClient(), None
    try:
        desktop.exec_run(
            ["xfce4-terminal", "--disable-server", f"--title={title}"],
            detach=True,
            user="agent",
            environment=env,
        )
        async with asyncio.timeout(10):
            while True:
                found = desktop.exec_run(
                    ["xdotool", "search", "--onlyvisible", "--name", title],
                    user="agent",
                    environment=env,
                )
                if found.exit_code == 0:
                    window = found.output.decode().splitlines()[0]
                    desktop.exec_run(
                        ["xdotool", "windowactivate", window], user="agent", environment=env
                    )
                    break
                await asyncio.sleep(0.05)
        desktop.reload()
        port = int(desktop.attrs["NetworkSettings"]["Ports"]["5900/tcp"][0]["HostPort"])
        await asyncio.to_thread(display.connect, "127.0.0.1", port)
        await asyncio.to_thread(display.type_text, f"printf ready > {ready}\n")
        async with asyncio.timeout(5):
            while desktop.exec_run(["cat", ready]).output != b"ready":
                await asyncio.sleep(0.05)
        yield display, proof
    finally:
        await asyncio.to_thread(display.disconnect)
        if window is not None:
            desktop.exec_run(["xdotool", "windowclose", window], user="agent", environment=env)
