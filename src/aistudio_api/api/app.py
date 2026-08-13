"""FastAPI application entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from aistudio_api.application.enrollment_service import EnrollmentService
from aistudio_api.application.api_service_common import require_busy_lock
from aistudio_api.application.profile_probe import RestartedProfileProbe
from aistudio_api.application.profile_import_service import ProfileImportService
from aistudio_api.application.profile_provisioner import ProfileProvisioner
from aistudio_api.application.runtime_manager import RuntimeManager
from aistudio_api.config import settings
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.persistent_login import (
    PersistentProfileLoginService,
)
from aistudio_api.infrastructure.account.identity import ensure_identity_key_marker
from aistudio_api.infrastructure.account.proxy_vault import ProxyVault
from aistudio_api.infrastructure.account.profile_bundle import (
    ProfileBundleCodec,
    current_cloak_runtime_descriptor,
)
from aistudio_api.infrastructure.browser.browser_engine import (
    describe_browser_backend,
)

from .routes_anthropic import router as anthropic_router
from .dependencies import (
    require_api_key,
    require_console_key,
    require_management_key,
)
from aistudio_api.application.request_log import (
    configure as configure_request_log,
    record_client_error,
)

from .request_runtime import RequestRuntimeMiddleware
from .routes_accounts import router as accounts_router
from .routes_admin_accounts import router as admin_accounts_router
from .routes_gemini import router as gemini_router
from .routes_management import install_management_validation_handler
from .routes_management import router as management_router
from .routes_openai import router as openai_router
from .routes_system import protected_router as system_protected_router
from .routes_system import public_router as system_public_router
from .state import runtime_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("aistudio.server")
_RUNTIME_RETRY_SECONDS = 30.0

_QUERY_KEY_PATTERN = re.compile(r"([?&]key=)[^&\s\"']+")


class _RedactQueryKeyFilter(logging.Filter):
    """Keep ``?key=`` API keys out of the access log.

    Native Gemini clients may authenticate through the query string, which
    uvicorn would otherwise write verbatim into the container log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = tuple(
                _QUERY_KEY_PATTERN.sub(r"\1[redacted]", arg) if isinstance(arg, str) else arg
                for arg in (record.args if isinstance(record.args, tuple) else (record.args,))
            )
        if isinstance(record.msg, str):
            record.msg = _QUERY_KEY_PATTERN.sub(r"\1[redacted]", record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactQueryKeyFilter())


def _build_runtime_resources() -> tuple[
    RuntimeManager[Any],
    ProxyVault | None,
    AccountStore,
    EnrollmentService,
    ProfileImportService | None,
]:
    """Create one authoritative manager for one application lifespan."""

    if settings.management_key is not None and settings.identity_key is None:
        raise RuntimeError(
            "managed enrollment requires an account identity key"
        )
    account_store = AccountStore()
    accounts = account_store.list_accounts()
    # Console imports attach an operator-visible email to managed accounts, so
    # the ID shape alone decides whether the HMAC identity key is required.
    has_managed_accounts = any(
        re.fullmatch(r"acc_[0-9a-f]{64}", account.id) is not None
        for account in accounts
    )
    if has_managed_accounts and settings.identity_key is None:
        raise RuntimeError(
            "managed profiles require an account identity key"
        )
    if settings.identity_key is not None:
        ensure_identity_key_marker(
            Path(settings.identity_key_marker_path),
            settings.identity_key,
            accounts_dir=account_store.accounts_dir,
        )

    proxy_vault: ProxyVault | None = None
    proxy_resolver = None
    if settings.proxy_vault_key is not None:
        proxy_vault = ProxyVault(
            settings.proxy_vault_path,
            master_key=settings.proxy_vault_key,
        )
        proxy_resolver = proxy_vault.resolve
    manager: RuntimeManager[Any] = RuntimeManager(
        account_store,
        proxy_resolver=proxy_resolver,
    )
    provisioner = ProfileProvisioner(
        account_store,
        PersistentProfileLoginService(),
        RestartedProfileProbe(),
    )
    management_capacity_gate = asyncio.Semaphore(
        settings.enrollment_concurrency
    )
    enrollment_service = EnrollmentService(
        account_store,
        provisioner,
        proxy_vault=proxy_vault,
        identity_key=settings.identity_key,
        max_concurrency=settings.enrollment_concurrency,
        capacity_gate=management_capacity_gate,
    )
    profile_import_service: ProfileImportService | None = None
    if (
        settings.profile_bundle_key is not None
        and settings.browser_engine == "chromium"
    ):
        profile_import_service = ProfileImportService(
            account_store,
            ProfileBundleCodec(
                settings.profile_bundle_key,
                max_bundle_bytes=settings.profile_bundle_max_bytes,
            ),
            expected_runtime=current_cloak_runtime_descriptor(),
            probe_factory=RestartedProfileProbe,
            proxy_vault=proxy_vault,
            max_concurrency=settings.enrollment_concurrency,
            capacity_gate=management_capacity_gate,
        )
    return (
        manager,
        proxy_vault,
        account_store,
        enrollment_service,
        profile_import_service,
    )


def _runtime_pool_provider():
    """Resolve the current lifespan's pool without creating a fallback pool."""

    manager = runtime_state.runtime_manager
    if manager is None or getattr(manager, "is_closed", False):
        return None
    return getattr(manager, "pool", None)


async def _runtime_supervisor(manager: RuntimeManager[Any], target: int) -> None:
    """Fill the pool in the background, admitting each probed slot immediately."""

    while True:
        pool = manager.pool
        runtime_state.bootstrap_phase = (
            "starting" if pool.ready_count == 0 else "filling"
        )
        try:
            # RuntimeManager intentionally probes serially. Running it here keeps
            # ASGI startup/liveness independent from ten real browser probes.
            await manager.start(target)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Resolver and browser exceptions may contain credentials. Log only
            # their class and keep retrying with a bounded cadence.
            logger.warning(
                "Runtime bootstrap cycle failed (%s)",
                type(exc).__name__,
            )

        ready_count = pool.ready_count
        if ready_count >= target:
            runtime_state.bootstrap_phase = "ready"
        else:
            runtime_state.bootstrap_phase = (
                "degraded" if ready_count else "not_ready"
            )
        # Keep supervising after initial readiness. Request-time auth failures
        # can mark a slot FAILED long after startup; the next cycle retires it
        # and admits a probed replacement.
        await asyncio.sleep(_RUNTIME_RETRY_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    (
        manager,
        proxy_vault,
        account_store,
        enrollment_service,
        profile_import_service,
    ) = (
        _build_runtime_resources()
    )
    runtime_state.runtime_manager = manager
    runtime_state.proxy_vault = proxy_vault
    runtime_state.account_store = account_store
    runtime_state.enrollment_service = enrollment_service
    runtime_state.profile_import_service = profile_import_service
    runtime_state.runtime_target = settings.runtime_target
    runtime_state.runtime_min_ready = settings.runtime_min_ready
    runtime_state.bootstrap_phase = "starting"
    configure_request_log(settings.request_log_size)

    # Explicitly clear every legacy singleton path. Inference must either lease a
    # managed runtime or fail closed; it may never fall back to a shared client.
    runtime_state.client = None
    # Upstream streaming handlers enter this compatibility context after the
    # route returns its StreamingResponse.  RuntimePool already owns the real
    # per-slot admission, so keep the upstream control flow with a no-op gate.
    runtime_state.busy_lock = require_busy_lock()
    runtime_state.snapshot_cache = None
    runtime_state.account_service = None
    runtime_state.rotator = None

    bootstrap_task = asyncio.create_task(
        _runtime_supervisor(manager, settings.runtime_target),
        name="aistudio-runtime-supervisor",
    )
    runtime_state.bootstrap_task = bootstrap_task

    logger.info(
        "Runtime manager initialized (browser=%s, target=%d, proxy_vault=%s)",
        describe_browser_backend(),
        settings.runtime_target,
        "configured" if proxy_vault is not None else "unavailable",
    )

    try:
        # Do not await browser probes here. /health must become available even
        # when the account inventory is empty or every upstream proxy is down.
        yield
    finally:
        logger.info("Shutting down runtime manager")
        runtime_state.bootstrap_phase = "stopping"
        bootstrap_task.cancel()
        await asyncio.gather(bootstrap_task, return_exceptions=True)
        try:
            if profile_import_service is not None:
                await profile_import_service.shutdown()
        finally:
            try:
                await enrollment_service.shutdown()
            finally:
                try:
                    await manager.shutdown(timeout=settings.runtime_shutdown_timeout)
                finally:
                    if runtime_state.runtime_manager is manager:
                        runtime_state.runtime_manager = None
                        runtime_state.proxy_vault = None
                        runtime_state.account_store = None
                        runtime_state.enrollment_service = None
                        runtime_state.profile_import_service = None
                        runtime_state.bootstrap_task = None
                        runtime_state.bootstrap_phase = "stopped"


app = FastAPI(title="AI Studio API", lifespan=lifespan)
install_management_validation_handler(app)


@app.exception_handler(StarletteHTTPException)
async def _record_and_return_http_error(request: Request, exc: StarletteHTTPException):
    """Attach the client-visible failure to the request record, then answer."""

    record_client_error(exc.status_code, exc.detail)
    return await http_exception_handler(request, exc)


app.add_middleware(
    RequestRuntimeMiddleware,
    pool_provider=_runtime_pool_provider,
    acquire_timeout=settings.runtime_acquire_timeout,
    rate_limit_cooldown=float(settings.account_cooldown_seconds),
)
app.include_router(system_public_router)
app.include_router(system_protected_router, dependencies=[Depends(require_api_key)])
app.include_router(
    management_router,
    dependencies=[Depends(require_management_key)],
)
app.include_router(
    admin_accounts_router,
    dependencies=[Depends(require_console_key)],
)
app.include_router(gemini_router, dependencies=[Depends(require_api_key)])
app.include_router(openai_router, dependencies=[Depends(require_api_key)])
app.include_router(anthropic_router, dependencies=[Depends(require_api_key)])
app.include_router(accounts_router, dependencies=[Depends(require_api_key)])

# 挂载静态文件
import os
static_dir = os.path.join(os.path.dirname(__file__), "..", "static")
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/")
async def root():
    return RedirectResponse(url="/static/index.html")


@app.get("/login")
async def login_page():
    return RedirectResponse(url="/static/login.html")


@app.get("/auth/check")
async def auth_check():
    """检查认证状态，用于前端判断是否需要登录。"""
    return {"auth_enabled": settings.auth_enabled}


def main():
    parser = argparse.ArgumentParser(description="AI Studio OpenAI-compatible API Server")
    parser.add_argument("--port", type=int, default=settings.port)
    parser.add_argument("--browser-port", type=int, default=settings.browser_port)
    parser.add_argument("--camoufox-port", type=int, dest="browser_port", help=argparse.SUPPRESS)
    args = parser.parse_args()

    runtime_state.browser_port = args.browser_port

    import uvicorn

    logger.info("Starting server on port %s", args.port)
    uvicorn.run(app, host="0.0.0.0", port=args.port, log_level="info")
