"""Shared FastAPI dependencies."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import HTTPException, Request

from aistudio_api.application.runtime_pool import (
    RuntimeAcquireTimeout,
    RuntimePoolClosed,
)
from aistudio_api.config import settings

from .request_runtime import (
    RequestRuntimeClosed,
    RequestRuntimeContextMissing,
    RequestRuntimePoolUnavailable,
    RuntimeClientProxy,
    get_current_request_binding,
    get_request_runtime_client,
)
from .state import runtime_state


def _extract_request_token(request: Request) -> str | None:
    """Accept the key spellings of all three client ecosystems.

    Anthropic clients send ``x-api-key``, OpenAI clients send a bearer token,
    and native Gemini clients send ``x-goog-api-key`` or the ``?key=`` query
    parameter.  The query form is Google's documented default, so it has to be
    honoured even though it is the weakest: see the access-log redaction in
    ``app.py`` for why it does not leak into container logs.
    """

    api_key = (request.headers.get("x-api-key") or "").strip()
    if api_key:
        return api_key

    goog_api_key = (request.headers.get("x-goog-api-key") or "").strip()
    if goog_api_key:
        return goog_api_key

    authorization = (request.headers.get("authorization") or "").strip()
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer":
            token = token.strip()
            if token:
                return token
        return None

    query_key = (request.query_params.get("key") or "").strip()
    return query_key or None


def require_api_key(request: Request) -> None:
    if not settings.auth_enabled:
        return

    token = _extract_request_token(request)
    if token in settings.api_keys:
        return

    raise HTTPException(
        status_code=401,
        detail={"message": "Invalid or missing API key", "type": "authentication_error"},
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_management_key(request: Request) -> None:
    """Authenticate the management plane independently from inference keys."""

    expected = settings.management_key
    if expected is None:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Management API is disabled",
                "type": "management_unavailable",
            },
        )

    supplied = (request.headers.get("x-management-key") or "").strip()
    if supplied and hmac.compare_digest(supplied, expected):
        return
    raise HTTPException(
        status_code=401,
        detail={
            "message": "Invalid or missing management key",
            "type": "management_authentication_error",
        },
        headers={"WWW-Authenticate": "X-Management-Key"},
    )


def require_console_key(request: Request) -> None:
    """Accept either the management key or an inference API key.

    The console returns stored credentials in clear text, so it must stay
    authenticated whenever any key is configured.  A deployment with neither
    key configured is an explicitly unauthenticated local deployment.
    """

    expected = settings.management_key
    if expected is not None:
        supplied = (request.headers.get("x-management-key") or "").strip()
        if supplied and hmac.compare_digest(supplied, expected):
            return

    if settings.auth_enabled:
        token = _extract_request_token(request)
        if token in settings.api_keys:
            return
    elif expected is None:
        return

    raise HTTPException(
        status_code=401,
        detail={
            "message": "Invalid or missing console credentials",
            "type": "authentication_error",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


def _ready_runtime_count() -> int:
    manager = runtime_state.runtime_manager
    if manager is None or getattr(manager, "is_closed", False):
        return 0
    pool = getattr(manager, "pool", None)
    if pool is None:
        return 0
    return int(getattr(pool, "ready_count", 0))


def _runtime_http_error(*, capacity_busy: bool = False) -> HTTPException:
    if capacity_busy:
        return HTTPException(
            429,
            detail={
                "message": "Server is busy",
                "type": "rate_limit_exceeded",
            },
        )
    return HTTPException(
        503,
        detail={
            "message": "Server not ready",
            "type": "service_unavailable",
        },
    )


async def get_client() -> RuntimeClientProxy[Any]:
    """Pre-acquire a request lease and return a rotation-aware client facade."""

    try:
        binding = get_current_request_binding()
        await binding.client()
    except RuntimeAcquireTimeout:
        # RuntimePool.ready_count includes leased healthy slots. Therefore a
        # positive count here distinguishes capacity saturation from startup or
        # an inventory where every slot is failed/cooling.
        raise _runtime_http_error(capacity_busy=_ready_runtime_count() > 0)
    except (
        RequestRuntimeContextMissing,
        RequestRuntimePoolUnavailable,
        RequestRuntimeClosed,
        RuntimePoolClosed,
    ):
        raise _runtime_http_error() from None
    return get_request_runtime_client(binding)


def get_busy_lock():
    """Legacy dependency retained only to fail closed during route migration."""

    raise _runtime_http_error()


def get_account_service():
    if runtime_state.account_service is None:
        raise HTTPException(503, detail={"message": "Account service not initialized", "type": "service_unavailable"})
    return runtime_state.account_service


def get_enrollment_service():
    service = runtime_state.enrollment_service
    if service is None or getattr(service, "is_closed", False):
        raise HTTPException(
            503,
            detail={
                "message": "Enrollment service is unavailable",
                "type": "management_unavailable",
            },
        )
    return service


def get_profile_import_service():
    service = runtime_state.profile_import_service
    if service is None or getattr(service, "is_closed", False):
        raise HTTPException(
            503,
            detail={
                "message": "Profile bundle import is unavailable",
                "type": "management_unavailable",
            },
        )
    return service


def get_account_store():
    store = runtime_state.account_store
    if store is None:
        raise HTTPException(
            503,
            detail={
                "message": "Account inventory is unavailable",
                "type": "management_unavailable",
            },
        )
    return store


def get_runtime_state():
    return runtime_state
