"""Shared API runtime state."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from aistudio_api.application.request_log import annotate


@dataclass
class RuntimeState:
    """Process-local control state.

    ``runtime_manager.pool`` is the only authoritative inference data plane.
    The legacy fields remain as permanently-empty compatibility tombstones until
    the old management routes are removed; no request may fall back to them.
    """

    runtime_manager: object | None = None
    proxy_vault: object | None = None
    account_store: object | None = None
    enrollment_service: object | None = None
    profile_import_service: object | None = None
    bootstrap_task: asyncio.Task[None] | None = None
    bootstrap_phase: str = "stopped"
    runtime_target: int = 1
    runtime_min_ready: int = 1

    # Deprecated singleton data-plane fields. They are never initialized by the
    # new lifespan and exist only so legacy routes fail closed with 503 instead
    # of raising AttributeError while their migration is pending.
    client: None = None
    busy_lock: asyncio.Semaphore | None = None
    browser_port: int = 9222
    snapshot_cache: None = None
    account_service: None = None
    rotator: None = None
    anthropic_tool_context: dict[str, dict] = field(default_factory=dict)
    model_stats: dict[str, dict] = field(
        default_factory=lambda: defaultdict(
            lambda: {
                "requests": 0,
                "success": 0,
                "rate_limited": 0,
                "errors": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "last_used": None,
            }
        )
    )

    def record(self, model: str, event: str, usage: dict | None = None):
        stats = self.model_stats[model]
        stats["requests"] += 1
        stats[event] += 1
        stats["last_used"] = datetime.now(timezone(timedelta(hours=8))).isoformat()
        if usage and event == "success":
            pt = usage.get("prompt_tokens", 0)
            ct = usage.get("completion_tokens", 0)
            tt = usage.get("total_tokens", 0)
            stats["prompt_tokens"] += pt if isinstance(pt, int) else 0
            stats["completion_tokens"] += ct if isinstance(ct, int) else 0
            stats["total_tokens"] += tt if isinstance(tt, int) else 0
        # Every protocol funnels its per-model stats through here, so this is
        # also the one place that always sees the token usage of a request.
        if usage:
            annotate(usage=usage)


runtime_state = RuntimeState()
