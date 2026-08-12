"""Shared runtime-status resolution for the management and console planes."""

from __future__ import annotations

import time
from typing import Any

from aistudio_api.api.state import runtime_state
from aistudio_api.application.runtime_pool import RuntimeState


def current_runtime_context() -> tuple[Any | None, Any | None]:
    """Return the live manager and pool, or ``(None, None)`` when closed."""

    manager = runtime_state.runtime_manager
    if manager is None or getattr(manager, "is_closed", False):
        return None, None
    return manager, getattr(manager, "pool", None)


def resolve_runtime_status(
    account_id: str,
    active_generation_id: str | None,
    *,
    manager: Any | None,
    pool: Any | None,
) -> str:
    """Describe how the active generation of one account is currently serving."""

    if active_generation_id is None:
        return "not_provisioned"
    if pool is not None:
        try:
            slot = pool.get_slot(account_id, active_generation_id)
        except Exception:
            slot = None
        if slot is not None:
            if slot.state is RuntimeState.HEALTHY:
                return "ready" if slot.available_at <= time.monotonic() else "cooldown"
            return slot.state.value
        if manager is not None:
            is_unavailable = getattr(manager, "is_generation_unavailable", None)
            try:
                unavailable = bool(
                    callable(is_unavailable)
                    and is_unavailable(account_id, active_generation_id)
                )
            except Exception:
                unavailable = False
            if unavailable:
                return "unavailable"
    return "cold"


__all__ = ["current_runtime_context", "resolve_runtime_status"]
