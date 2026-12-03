"""Optional verified cell edits through the Calc AT-SPI guest helper."""

import asyncio
import contextlib
import json

from ai_desktop_agent.actions.primitives import validate_cells
from ai_desktop_agent.privacy import redact
from ai_desktop_agent.vm.async_io import wait_for_worker
from ai_desktop_agent.vm.cua_target import STALE, UNCERTAIN, DriverError, SheetTarget


class CalcCellWriter:
    def __init__(self, container_id: str):
        self.container_id = container_id
        self.available = True

    def sheet_target(self, front: dict, elements: list[dict]) -> SheetTarget | None:
        # The window manager's application identity selects this implementation.
        # The guest independently checks the active process, document and cell on delivery.
        if not self.available or front.get("app_name") != "libreoffice-calc":
            return None
        sheets = [
            row for row in elements if row.get("role") == "table" and row.get("visible", True)
        ]
        if len(sheets) != 1 or not isinstance(label := sheets[0].get("label"), str) or not label:
            return None
        return SheetTarget(
            "write_cells",
            front["pid"],
            front["window_id"],
            label,
            "table",
            front["title"],
            writer=self,
        )

    async def write_batch(self, target: SheetTarget, cells: list[dict], save: bool) -> str:
        validate_cells(cells)
        proc = None
        confirmed = 0
        reason = UNCERTAIN
        try:
            async with asyncio.timeout(38):
                proc = await asyncio.create_subprocess_exec(
                    "docker",
                    "exec",
                    "-i",
                    "-u",
                    "agent",
                    self.container_id,
                    "/usr/local/bin/start-calc-cells",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    limit=16384,
                )

                async def exchange(value):
                    proc.stdin.write((json.dumps(value) + "\n").encode())
                    await proc.stdin.drain()
                    return await proc.stdout.readline()

                version = await exchange([target.pid, target.window, target.label, target.token])
                if version not in {b"ready\n", b"ready-2\n"}:
                    if await proc.wait() == 127:
                        self.available = False  # A desktop image from before calc_write.
                    raise DriverError(STALE)
                for cell in cells:
                    reply = await exchange(cell)
                    if reply != b"ok\n":
                        reason = {
                            b"formula error\n": "数式の計算結果がエラーです。",
                            b"display differs\n": "セルの表示値が指定値と異なります。",
                            b"editor differs\n": "編集欄の内容が指定値と異なります。",
                            b"ambiguous target or pending edit\n": "編集中のセルを確認。",
                        }.get(reply, UNCERTAIN)
                        raise DriverError(UNCERTAIN)
                    confirmed += 1
                if save and await exchange({"save": True}) != b"ok\n":
                    raise DriverError(UNCERTAIN)
                addresses = {c["address"] for c in cells if c["value"].startswith("=")}
                if version == b"ready-2\n" and addresses:
                    raw = await exchange({"read_results": True})
                    try:
                        values = json.loads(raw)
                    except ValueError:
                        return ""
                    if isinstance(values, dict) and values.keys() <= addresses:
                        values = {
                            k: v
                            for k, v in values.items()
                            if isinstance(v, str) and 0 < len(v) <= 80
                        }
                        if values:
                            return redact(
                                f"Calc {target.token[:100]} / {target.label[:100]} 数式の表示値 "
                                + json.dumps(values, ensure_ascii=False, separators=(",", ":"))
                            )
                return ""
        except (OSError, ValueError, TimeoutError, DriverError) as exc:
            if confirmed < len(cells):
                raise DriverError(
                    f"{reason}{confirmed}/{len(cells)}セルを確認済み。{cells[confirmed]['address']}から先を画面で確認してください。"
                ) from exc
            raise DriverError(
                f"{confirmed}セルを照合済みです。保存状態を画面で確認してください。"
            ) from exc
        finally:
            if proc is not None:
                # Closing the input prevents the guest from starting another cell. Drain the
                # current bounded edit before releasing this task's display reservation.
                proc.stdin.close()
                await wait_for_worker(asyncio.create_task(self._finish_edit(proc)))

    @staticmethod
    async def _finish_edit(proc):
        try:
            # The guest's own hard deadline is 40s (+1s to kill). Killing only the
            # local docker CLI earlier could leave the last cell editing a reassigned VM.
            await asyncio.wait_for(proc.communicate(), 43)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
