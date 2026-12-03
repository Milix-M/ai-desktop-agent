"""Persistent task schedules owned by the active backend process."""

import asyncio
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints, model_validator

from ai_desktop_agent.privacy import redact
from ai_desktop_agent.server.submissions import fingerprint, key_digest
from ai_desktop_agent.server.vm_locks import AsyncKeyedLocks
from ai_desktop_agent.server.vm_pool import ID_PREFIX
from ai_desktop_agent.server.workspaces import IDENTIFIER_PATTERN
from ai_desktop_agent.vm.async_io import run_display_call

logger = logging.getLogger(__name__)


class ScheduleRequest(BaseModel):
    instruction: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)
    ]
    vm_id: Annotated[str, StringConstraints(pattern=rf"^{IDENTIFIER_PATTERN}$")] | None = None
    vm_kind: Literal["qemu", "container", "android"] | None = None
    run_at: int = Field(gt=0, le=253402300799)
    interval: Literal[0, 86400, 604800] = 0

    def creation_fingerprint(self) -> str:
        return fingerprint(self.model_dump(include=set(ScheduleRequest.model_fields)))

    @model_validator(mode="after")
    def exactly_one_target(self):
        if (self.vm_kind is None) == (self.vm_id is None):
            raise ValueError("既存環境または使い捨て環境のタイプを指定してください")
        return self


class CreateSchedule(ScheduleRequest):
    request_id: UUID | None = None


class UpdateSchedule(ScheduleRequest):
    revision: int = Field(ge=0)
    paused: bool


class Schedule(ScheduleRequest):
    id: str
    next_run: int | None
    paused: bool = False
    revision: int = 0
    preparing: bool = False
    last_task_id: str | None = None
    last_error: str | None = None


class EnvironmentStartingError(Exception):
    """Leave this occurrence pending while its environment boots."""


class DisposableRun(BaseModel):
    token: str
    vm_id: str
    schedule_id: str
    due: int
    instance_id: str | None

    @property
    def creation_key(self):
        return "environment-" + self.token

    @property
    def task_key(self):
        return "task-" + self.token


_SELECT_SCHEDULES = """SELECT s.*, EXISTS (
    SELECT 1 FROM disposable_runs r WHERE r.schedule_id=s.id AND r.due=s.next_run
) AS preparing FROM schedules s"""


class Scheduler:
    def __init__(
        self,
        submit: Callable[[Schedule, str], Awaitable[str]],
        root: Path | None = None,
        *,
        retire: Callable[[DisposableRun], Awaitable[bool]] | None = None,
    ):
        self.retire = retire
        self.submit = submit
        self.path = (root or Path(os.environ.get("DATA_DIR", "./data"))) / "schedules" / "tasks.db"
        self.dispatch_locks = AsyncKeyedLocks()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in db.execute("PRAGMA table_info(schedules)")}
            legacy = bool(columns) and "vm_kind" not in columns
            if legacy:
                db.execute("ALTER TABLE schedules RENAME TO fixed_schedules")
            db.execute("""CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY, instruction TEXT NOT NULL, vm_id TEXT, vm_kind TEXT,
                run_at INTEGER NOT NULL, interval INTEGER NOT NULL, next_run INTEGER,
                last_task_id TEXT, last_error TEXT,
                CHECK ((vm_id IS NULL) != (vm_kind IS NULL)))""")
            if legacy:
                fields = "id,instruction,vm_id,run_at,interval,next_run,last_task_id,last_error"
                db.execute(f"INSERT INTO schedules ({fields}) SELECT {fields} FROM fixed_schedules")
                db.execute("DROP TABLE fixed_schedules")
            columns = {r[1] for r in db.execute("PRAGMA table_info(schedules)")}
            for field in ("paused", "revision"):
                if field not in columns:
                    db.execute(
                        f"ALTER TABLE schedules ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0"
                    )
            if "creation_hash" not in columns:
                db.execute("ALTER TABLE schedules ADD COLUMN creation_hash TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS schedules_due ON schedules(next_run,id)")
            db.execute("CREATE TABLE IF NOT EXISTS cancelled_schedules (id TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS disposable_runs (
                token TEXT PRIMARY KEY, vm_id TEXT UNIQUE NOT NULL, schedule_id TEXT NOT NULL,
                due INTEGER NOT NULL, instance_id TEXT, UNIQUE(schedule_id,due))""")

    async def reserve_environment(self, item: Schedule) -> DisposableRun:
        # Persist ownership before creation can reach Docker. Retries reuse this private key.
        token = uuid4().hex
        digest = key_digest("environment-" + token)
        vm_id = f"{ID_PREFIX[item.vm_kind]}-{digest[:24]}"
        rows = await run_display_call(
            self._query,
            """
            INSERT INTO disposable_runs (token,vm_id,schedule_id,due) VALUES (?,?,?,?)
            ON CONFLICT(schedule_id,due) DO UPDATE SET due=excluded.due RETURNING *""",
            (token, vm_id, item.id, item.next_run),
        )
        return DisposableRun(**rows[0])

    async def environment_owner(self, vm_id: str) -> DisposableRun | None:
        rows = await run_display_call(
            self._query, "SELECT * FROM disposable_runs WHERE vm_id=?", (vm_id,)
        )
        return DisposableRun(**rows[0]) if rows else None

    async def bind_instance(self, run: DisposableRun, instance_id: str):
        if run.instance_id is None:
            rows = await run_display_call(
                self._query,
                """UPDATE disposable_runs SET instance_id=? WHERE token=?
                   AND (instance_id IS NULL OR instance_id=?) RETURNING token""",
                (instance_id, run.token, instance_id),
            )
            if not rows:
                raise HTTPException(409, "予約した環境が置き換えられました")
            run.instance_id = instance_id
        elif run.instance_id != instance_id:
            raise HTTPException(409, "予約した環境が置き換えられました")

    async def retire_finished(self):
        if self.retire is None:
            return
        rows = await run_display_call(
            self._query,
            """SELECT r.* FROM disposable_runs r
            WHERE NOT EXISTS (SELECT 1 FROM schedules s WHERE s.id=r.schedule_id
                              AND s.next_run=r.due AND s.vm_kind IS NOT NULL)""",
        )
        for row in rows:
            run = DisposableRun(**row)
            try:
                if await self.retire(run):
                    await run_display_call(
                        self._query, "DELETE FROM disposable_runs WHERE token=?", (run.token,)
                    )
            except Exception:
                logger.exception("使い捨て環境の削除を再試行します: %s", run.vm_id)

    def _query(self, sql, params=()):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(sql, params).fetchall()

    def _insert(self, item: Schedule):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM cancelled_schedules WHERE id=?", (item.id,)).fetchone():
                raise HTTPException(410, "この予約は削除されています")
            row = conn.execute(_SELECT_SCHEDULES + " WHERE s.id=?", (item.id,)).fetchone()
            if row:
                existing = Schedule(**row)
                original = row["creation_hash"] or existing.creation_fingerprint()
                if original != item.creation_fingerprint():
                    raise HTTPException(409, "この予約IDは別の予約で使用されています")
                return existing
            if item.run_at <= time.time():
                raise HTTPException(422, "未来の日時を指定してください")
            conn.execute(
                """INSERT INTO schedules (id,instruction,vm_id,vm_kind,run_at,interval,next_run)
                   VALUES (:id,:instruction,:vm_id,:vm_kind,:run_at,:interval,:next_run)""",
                item.model_dump(),
            )
            return item

    async def add(self, req: CreateSchedule):
        if redact(req.instruction) != req.instruction:
            raise HTTPException(422, "予約する指示から認証情報を取り除いてください")
        item = Schedule(
            **req.model_dump(exclude={"request_id"}),
            id=(req.request_id or uuid4()).hex,
            next_run=req.run_at,
        )
        return await run_display_call(self._insert, item)

    async def update(self, schedule_id: str, req: UpdateSchedule):
        if redact(req.instruction) != req.instruction:
            raise HTTPException(422, "予約する指示から認証情報を取り除いてください")
        async with self.dispatch_locks.hold(schedule_id):
            return await run_display_call(self._update, schedule_id, req)

    def _update(self, schedule_id: str, req: UpdateSchedule):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            query = _SELECT_SCHEDULES + " WHERE s.id=?"
            row = db.execute(query, (schedule_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "予約が見つかりません")
            current = Schedule(**row)
            if all(
                getattr(current, k) == v for k, v in req.model_dump(exclude={"revision"}).items()
            ):
                return current
            now = int(time.time())
            due = current.next_run
            if current.revision != req.revision:
                raise HTTPException(409, "予約が更新されました。一覧を確認して編集し直してください")
            if current.preparing or (not current.paused and due is not None and due <= now):
                raise HTTPException(409, "この回の受付中です。受付後に編集してください")
            if req.run_at != current.run_at or due is None:
                due = req.run_at
                if due <= now:
                    raise HTTPException(422, "次の実行には未来の開始日時を指定してください")
            elif req.interval != current.interval and req.interval:
                # Anchor the new frequency to the original start, even after several runs.
                due = req.run_at + max(0, (now - req.run_at) // req.interval + 1) * req.interval
            elif not req.paused and due <= now:
                if not req.interval:
                    raise HTTPException(422, "再開するには未来の開始日時を指定してください")
                due += ((now - due) // req.interval + 1) * req.interval
            db.execute(
                """UPDATE schedules SET instruction=:instruction, vm_id=:vm_id, vm_kind=:vm_kind,
                   run_at=:run_at, interval=:interval, paused=:paused, next_run=:due,
                   creation_hash=COALESCE(creation_hash,:original), revision=revision+1
                   WHERE id=:id""",
                {
                    **req.model_dump(),
                    "due": due,
                    "id": schedule_id,
                    "original": current.creation_fingerprint(),
                },
            )
            return Schedule(**db.execute(query, (schedule_id,)).fetchone())

    async def list_all(self):
        rows = await run_display_call(
            self._query,
            _SELECT_SCHEDULES + " ORDER BY next_run IS NULL, next_run, run_at DESC",
        )
        return [Schedule(**row) for row in rows]

    def _remove(self, schedule_id: str):
        with closing(sqlite3.connect(self.path)) as db, db:
            # Keep only the accepted ID so a late POST cannot restore a cancelled instruction.
            db.execute(
                "INSERT OR IGNORE INTO cancelled_schedules SELECT id FROM schedules WHERE id=?",
                (schedule_id,),
            )
            db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))

    async def remove(self, schedule_id: str):
        async with self.dispatch_locks.hold(schedule_id):
            await run_display_call(self._remove, schedule_id)

    async def dispatch_due(self):
        rows = await run_display_call(
            self._query,
            "SELECT id FROM schedules WHERE paused=0 AND next_run<=? ORDER BY next_run,id",
            (int(time.time()),),
        )
        for row in rows:
            async with self.dispatch_locks.hold(row["id"]):
                current = await run_display_call(
                    self._query,
                    "SELECT * FROM schedules WHERE id=? AND paused=0 AND next_run<=?",
                    (row["id"], int(time.time())),
                )
                if not current:
                    continue
                item = Schedule(**current[0])
                due = item.next_run
                assert due is not None
                task_id = error = None
                try:
                    task_id = await self.submit(item, f"schedule-{item.id}-{due}")
                except EnvironmentStartingError:
                    continue
                except HTTPException as exc:
                    error = redact(str(exc.detail))
                except Exception:
                    logger.exception("予約タスクを開始できませんでした")
                    error = "タスクを開始できませんでした"
                next_run = None
                if item.interval:
                    elapsed = max(0, int(time.time()) - due)
                    next_run = due + (elapsed // item.interval + 1) * item.interval
                await run_display_call(
                    self._query,
                    """UPDATE schedules SET next_run=?,last_task_id=?,last_error=?,
                        revision=revision+1 WHERE id=?""",
                    (next_run, task_id, error, item.id),
                )

    async def run(self):
        while True:
            try:
                await self.retire_finished()
                await self.dispatch_due()
            except Exception:
                logger.exception("スケジュールを処理できませんでした")
            await asyncio.sleep(1)
