import asyncio

import pytest


async def wait_for_manual(session):
    async with asyncio.timeout(3):
        while session.manual_input is None:
            if session._task is not None and session._task.done():
                pytest.fail("Task exited before requesting manual input")
            await asyncio.sleep(0.01)
    return dict(session.manual_input)
