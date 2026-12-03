"""Window-bound targets shared by desktop observation and execution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

STALE = "対象が変わりました。最新の画面で操作先を選び直してください。"
UNCERTAIN = "操作結果を確認できません。再操作の前に最新の画面で結果を確認してください。"


class DriverError(RuntimeError):
    pass


@dataclass(frozen=True)
class Target:
    action: str
    pid: int
    window: int
    label: str
    role: str
    token: str = ""


@dataclass(frozen=True, kw_only=True)
class SheetTarget(Target):
    writer: CellWriter


class CellWriter(Protocol):
    """Match an observed sheet and verify each batch written to that same target."""

    def sheet_target(self, front: dict, elements: list[dict]) -> SheetTarget | None: ...

    async def write_batch(self, target: SheetTarget, cells: list[dict], save: bool) -> str: ...
