"""System and metadata routes."""

from __future__ import annotations

from typing import NoReturn

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from aistudio_api.application.api_service import stats_response
from aistudio_api.api.response_models import (
    HealthResponse,
    ReadinessResponse,
    StatsResponse,
)
from aistudio_api.api.state import runtime_state

public_router = APIRouter()
protected_router = APIRouter()


@public_router.get("/health", response_model=HealthResponse)
async def health():
    """Pure process liveness; never opens or leases a browser runtime."""

    manager = runtime_state.runtime_manager
    pool = None
    if manager is not None and not getattr(manager, "is_closed", False):
        pool = getattr(manager, "pool", None)
    ready_count = int(getattr(pool, "ready_count", 0)) if pool is not None else 0
    in_flight = int(getattr(pool, "in_flight", 0)) if pool is not None else 0
    return HealthResponse(
        status="ok",
        busy=ready_count > 0 and in_flight >= ready_count,
    )


@public_router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
)
async def readiness(response: Response):
    """Report sanitized serving capacity without probing an account."""

    manager = runtime_state.runtime_manager
    pool = None
    if manager is not None and not getattr(manager, "is_closed", False):
        pool = getattr(manager, "pool", None)

    ready_count = int(getattr(pool, "ready_count", 0)) if pool is not None else 0
    managed_count = int(getattr(pool, "size", 0)) if pool is not None else 0
    in_flight = int(getattr(pool, "in_flight", 0)) if pool is not None else 0
    is_ready = ready_count >= runtime_state.runtime_min_ready
    response.status_code = 200 if is_ready else 503
    return ReadinessResponse(
        status="ready" if is_ready else "not_ready",
        phase=runtime_state.bootstrap_phase,
        ready_runtimes=ready_count,
        managed_runtimes=managed_count,
        target_runtimes=runtime_state.runtime_target,
        in_flight=in_flight,
    )


@protected_router.get("/stats", response_model=StatsResponse)
async def stats():
    return stats_response()


# ========== 模型配置 API ==========

@protected_router.get("/config/model-defaults")
async def get_model_defaults_config():
    """获取模型默认配置。"""
    import yaml
    from aistudio_api.infrastructure.gateway.model_defaults import (
        _resolve_config_path,
        _default_config,
    )

    path = _resolve_config_path(None)
    if not path.exists():
        return _default_config().get("model_defaults", {})
    try:
        content = yaml.safe_load(path.read_text()) or {}
        return content.get("model_defaults", {})
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(500, detail=f"读取配置失败: {e}")


class ModelDefaultsConfigPayload(BaseModel):
    profiles: list[dict]
    models: dict[str, dict]


@protected_router.post("/config/model-defaults")
async def save_model_defaults_config(payload: ModelDefaultsConfigPayload):
    """保存模型默认配置并清理缓存。"""
    import yaml
    from aistudio_api.infrastructure.gateway.model_defaults import (
        _resolve_config_path,
        _compiled_profiles,
        _compiled_model_overrides,
    )

    path = _resolve_config_path(None)
    data = {
        "model_defaults": {
            "profiles": payload.profiles,
            "models": payload.models,
        }
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump(
                data,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ),
            encoding="utf-8",
        )
        _compiled_profiles.cache_clear()
        _compiled_model_overrides.cache_clear()
        return {"ok": True}
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(500, detail=f"保存配置失败: {e}")


# ========== Removed singleton rotation API ==========


@protected_router.get("/rotation", deprecated=True, response_model=None, status_code=410)
@protected_router.post(
    "/rotation/mode", deprecated=True, response_model=None, status_code=410
)
@protected_router.get(
    "/rotation/accounts", deprecated=True, response_model=None, status_code=410
)
@protected_router.post(
    "/rotation/next", deprecated=True, response_model=None, status_code=410
)
async def legacy_rotation_api_gone() -> NoReturn:
    """Fail closed instead of mutating the removed singleton browser client."""

    raise HTTPException(
        status_code=410,
        detail={
            "message": (
                "This legacy singleton rotation endpoint has been removed; "
                "runtime selection is request-scoped."
            ),
            "type": "legacy_rotation_api_gone",
        },
    )
