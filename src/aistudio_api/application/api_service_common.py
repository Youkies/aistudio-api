"""Shared helpers for API service handlers."""

from __future__ import annotations

import base64
import logging
import mimetypes
import time
from typing import Any

from fastapi import HTTPException

from aistudio_api.api.request_runtime import (
    RequestRuntimeError,
    get_current_request_binding,
)
from aistudio_api.api.response_models import (
    HealthResponse,
    ImageGenerationResponse,
    ImageResponseData,
    ModelStatsResponse,
    StatsResponse,
    StatsTotalsResponse,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_usage import account_usage
from aistudio_api.application.request_log import record_request_outcome
from aistudio_api.application.runtime_pool import RuntimePoolError
from aistudio_api.infrastructure.gateway.image_capabilities import (
    get_image_capabilities,
    resolve_openai_image_size,
)
from aistudio_api.infrastructure.gateway.model_routing import resolve_model_route
from aistudio_api.infrastructure.gateway.wire_types import AistudioPart

logger = logging.getLogger("aistudio.server")
MAX_RETRIES = 3


class _NoopRequestGate:
    """Shared stateless context; RuntimePool owns request admission."""

    __slots__ = ()

    async def __aenter__(self) -> "_NoopRequestGate":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> bool:
        return False


_REQUEST_GATE = _NoopRequestGate()


def validate_image_request_options(
    *,
    model: str,
    size: str,
    n: int,
    google_search: bool = False,
    image_search: bool = False,
) -> None:
    if n != 1:
        raise HTTPException(
            400,
            detail={"message": "Only n=1 is currently supported", "type": "invalid_request_error"},
        )
    try:
        route = resolve_model_route(model)
    except ValueError as exc:
        raise HTTPException(
            400,
            detail={"message": str(exc), "type": "invalid_request_error"},
        ) from exc
    capabilities = get_image_capabilities(route.upstream_id)
    if capabilities is None:
        raise HTTPException(
            400,
            detail={"message": f"Unsupported image model '{model}'", "type": "invalid_request_error"},
        )
    if resolve_openai_image_size(model, size) is None:
        raise HTTPException(
            400,
            detail={
                "message": f"Unsupported image size '{size}' for model '{capabilities.model}'",
                "type": "invalid_request_error",
            },
        )
    if google_search and not capabilities.supports_google_search:
        raise HTTPException(
            400,
            detail={
                "message": f"Google Search is not supported for model '{capabilities.model}'",
                "type": "invalid_request_error",
            },
        )
    if image_search and not capabilities.supports_image_search:
        raise HTTPException(
            400,
            detail={
                "message": f"Image Search is not supported for model '{capabilities.model}'",
                "type": "invalid_request_error",
            },
        )
    if not route.search_enabled and (google_search or image_search):
        raise HTTPException(
            400,
            detail={
                "message": (
                    f"Search options are not accepted for base image model '{route.public_id}'; "
                    f"use '{route.public_id}-search'"
                ),
                "type": "invalid_request_error",
            },
        )
    if route.search_enabled and image_search:
        raise HTTPException(
            400,
            detail={
                "message": f"Image Search is not supported for search model '{route.public_id}'",
                "type": "invalid_request_error",
            },
        )


async def build_inline_image_parts(image_files: list) -> list[AistudioPart]:
    parts: list[AistudioPart] = []
    for image_file in image_files:
        mime = image_file.content_type or mimetypes.guess_type(image_file.filename or "")[0] or "image/png"
        content = await image_file.read()
        parts.append(AistudioPart(inline_data=(mime, base64.b64encode(content).decode("ascii"))))
    return parts


async def try_switch_account() -> bool:
    """Preserve the upstream retry contract while switching RuntimePool slots."""

    try:
        binding = get_current_request_binding()
    except RequestRuntimeError:
        return False

    try:
        await binding.rotate("rate_limited")
        replacement = await binding.client()
    except (RequestRuntimeError, RuntimePoolError, TimeoutError):
        return False
    return replacement is not None


def require_busy_lock() -> _NoopRequestGate:
    """Return the compatibility context used by existing protocol handlers."""

    return _REQUEST_GATE


async def ensure_active_account(attempt: int) -> None:
    """Acquire the request-local runtime at the same point as upstream."""

    if attempt != 0:
        return
    try:
        binding = get_current_request_binding()
        client = await binding.client()
        if client is None:
            raise RequestRuntimeError("the request runtime has no client")
    except (RequestRuntimeError, RuntimePoolError, TimeoutError) as exc:
        raise HTTPException(
            503,
            detail={
                "message": "No inference runtime is available",
                "type": "service_unavailable",
            },
        ) from exc


def record_rotator_event(event: str) -> None:
    """Attribute one request outcome to the account that served it.

    Scheduling still happens exclusively in ``try_switch_account``: this stays
    synchronous and never touches pool state, so the upstream auth/transient
    retry semantics are unchanged.  It is the only place that sees every
    outcome of every protocol, which is why the console counters are updated
    from here instead of from the lease lifecycle.
    """

    if event not in ("success", "error", "rate_limited"):
        return
    try:
        key = get_current_request_binding().current_key
    except (RequestRuntimeError, LookupError):
        return
    if key is None:
        return
    try:
        getattr(account_usage, f"record_{event}")(key[0])
    except Exception:
        # Observation must never break a request path.
        pass
    record_request_outcome(event, account_id=key[0])


def image_response(output: Any) -> ImageGenerationResponse:
    data: list[ImageResponseData] = []
    for img in output.images:
        b64 = base64.b64encode(img.data).decode("ascii")
        data.append(ImageResponseData(b64_json=b64, revised_prompt=output.text or ""))
    return ImageGenerationResponse(created=int(time.time()), data=data)


def health_response() -> HealthResponse:
    busy_lock = runtime_state.busy_lock
    return HealthResponse(status="ok", busy=busy_lock.locked() if busy_lock else False)


def stats_response() -> StatsResponse:
    stats = dict(runtime_state.model_stats)
    totals = StatsTotalsResponse(
        requests=sum(s["requests"] for s in stats.values()),
        success=sum(s["success"] for s in stats.values()),
        rate_limited=sum(s["rate_limited"] for s in stats.values()),
        errors=sum(s["errors"] for s in stats.values()),
        prompt_tokens=sum(s["prompt_tokens"] for s in stats.values()),
        completion_tokens=sum(s["completion_tokens"] for s in stats.values()),
        total_tokens=sum(s["total_tokens"] for s in stats.values()),
    )
    models = {name: ModelStatsResponse(**values) for name, values in stats.items()}
    return StatsResponse(models=models, totals=totals)
