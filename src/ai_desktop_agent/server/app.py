"""FastAPI アプリケーション — AI Desktop Agent のバックエンドサーバー。

WebSocket でフロントエンドと通信し、TaskSession を管理する。
フロントエンドは Next.js で別途配信される。
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import (
    FastAPI,
    HTTPException,
    Request,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from ai_desktop_agent.agent.budget import ExecutionLimits
from ai_desktop_agent.privacy import install_log_redaction, redact_data
from ai_desktop_agent.server import backend_runtime, schedule_execution
from ai_desktop_agent.server.auth import (
    AuthenticationMiddleware,
    AuthenticationRateLimitError,
    authentication_rate_limit_response,
    get_access,
)
from ai_desktop_agent.server.browser_access import (
    ALLOWED_ORIGINS,
    BrowserOriginMiddleware,
    ManagementNetworkMiddleware,
)
from ai_desktop_agent.server.desktop_resources import DesktopResources, desktop_runtime_from_env
from ai_desktop_agent.server.persistence import StorageError
from ai_desktop_agent.server.request_limits import RequestBodyLimitMiddleware
from ai_desktop_agent.server.routes import (
    auth_routes,
    schedule_routes,
    stream_routes,
    task_routes,
    vm_routes,
)
from ai_desktop_agent.server.schedules import (
    Scheduler,
)
from ai_desktop_agent.server.session import _drain_task
from ai_desktop_agent.server.task_admission import TaskAdmissionMiddleware
from ai_desktop_agent.server.vm_creations import (
    VmCreationService,
)
from ai_desktop_agent.server.webhook import open_task_webhook
from ai_desktop_agent.vm.async_io import (
    run_display_call,
    run_vm_call,
)
from ai_desktop_agent.vm.vnc_client import VNCClient

logging.basicConfig(level=logging.INFO)
install_log_redaction()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Own the shared data before recovery, and retain ownership through shutdown."""

    ExecutionLimits.from_env()
    DesktopResources.from_env()
    desktop_runtime_from_env()
    creations = backend_runtime.get_vm_creations()
    try:
        await creations.acquire_ownership()
        async with _owned_lifespan(creations):
            yield
    finally:

        async def close_services():
            try:
                await creations.close()
            finally:
                await run_vm_call(creations.pool.close)

        try:
            await _drain_task(asyncio.create_task(close_services()))
        finally:
            if backend_runtime.vm_creations is creations:
                backend_runtime.vm_creations = None
            if backend_runtime.pool is creations.pool:
                backend_runtime.pool = None


@asynccontextmanager
async def _owned_lifespan(creations: VmCreationService) -> AsyncIterator[None]:
    import faulthandler
    import signal

    backend_runtime.server_id = uuid.uuid4().hex
    # 固着診断用：SIGUSR1 で全スレッドのスタックをdocker logsへ出す（プロセスは継続）。
    # seccompでptrace/py-spyが使えない環境向け。
    with contextlib.suppress(Exception):
        faulthandler.register(signal.SIGUSR1)
    get_access()
    store = await run_display_call(backend_runtime.get_store)
    await run_display_call(store.redact_existing)
    marked = await run_display_call(store.mark_interrupted)
    await run_vm_call(backend_runtime.get_pool().retire_legacy_relays)
    await run_vm_call(backend_runtime.get_pool().isolate_environments)
    if marked:
        logger.info("起動時に中断タスク %d 件をマーク", marked)
    from ai_desktop_agent.server.android_provision import AndroidProvisioner

    def _android_busy(vm_id: str) -> bool:
        for sess in list(backend_runtime.sessions.values()):
            try:
                if getattr(sess, "vm_id", None) == vm_id and sess.is_running:
                    return True
            except Exception:
                return True
        if backend_runtime.active_session is not None:
            try:
                if (
                    getattr(backend_runtime.active_session, "vm_id", None) == vm_id
                    and backend_runtime.active_session.is_running
                ):
                    return True
            except Exception:
                return True
        return False

    provisioner = AndroidProvisioner(
        pool=backend_runtime.get_pool(), is_running_check=_android_busy
    )
    async with open_task_webhook() as webhook:
        backend_runtime.android_provisioner = provisioner
        backend_runtime.task_webhook = webhook
        try:
            await creations.start()
            await provisioner.start()
            scheduler = Scheduler(
                schedule_execution._submit_scheduled_task,
                retire=schedule_execution._retire_scheduled_environment,
            )
            await run_display_call(scheduler.initialize)
            backend_runtime.scheduler = scheduler
            worker = asyncio.create_task(scheduler.run())
            try:
                yield
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                backend_runtime.scheduler = None
        finally:
            try:
                await _drain_task(asyncio.create_task(_shutdown_backend(provisioner)))
            finally:
                backend_runtime.task_webhook = None


async def _shutdown_backend(provisioner) -> None:

    try:
        await provisioner.stop()
    finally:
        backend_runtime.android_provisioner = None
        sessions = list(backend_runtime.sessions.values())
        for session in sessions:
            session.stop()
        await asyncio.gather(
            *(s._task for s in sessions if s._task is not None), return_exceptions=True
        )
        await asyncio.gather(
            *(s._cleanup_task for s in sessions if s._cleanup_task is not None),
            return_exceptions=True,
        )
        await asyncio.gather(*(s.aclose() for s in sessions), return_exceptions=True)
        backend_runtime.sessions.clear()
        backend_runtime.active_session = None
        await run_display_call(VNCClient.shutdown_runtime)


app = FastAPI(title="AI Desktop Agent", version="0.1.0", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def invalid_request_handler(request: Request, error: RequestValidationError):
    # Never echo credentials or invalid Unicode from submitted values into errors.
    detail = [{key: item[key] for key in ("loc", "msg", "type")} for item in error.errors()]
    return JSONResponse(
        status_code=422, content={"detail": detail}, headers={"Cache-Control": "no-store"}
    )


@app.exception_handler(StorageError)
async def storage_error_handler(request, error: StorageError):
    return JSONResponse(status_code=503, content=redact_data({"detail": str(error)}))


@app.exception_handler(AuthenticationRateLimitError)
async def authentication_limit_handler(request, error: AuthenticationRateLimitError):
    return authentication_rate_limit_response(error)


@app.exception_handler(HTTPException)
async def http_error_handler(request, error: HTTPException):
    return JSONResponse(
        status_code=error.status_code,
        content=redact_data({"detail": error.detail}),
        headers=error.headers,
    )


app.add_middleware(RequestBodyLimitMiddleware)
app.add_middleware(TaskAdmissionMiddleware)
app.add_middleware(AuthenticationMiddleware)

# CORS: Next.js (port 3000) からの API 呼び出しを許可
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(BrowserOriginMiddleware)
app.add_middleware(ManagementNetworkMiddleware)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(auth_routes.router)
app.include_router(stream_routes.router)
app.include_router(vm_routes.router)
app.include_router(task_routes.router)
app.include_router(schedule_routes.router)
