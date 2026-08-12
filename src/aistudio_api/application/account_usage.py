"""Per-account serving counters for the console dashboard.

Counters are process-local and intentionally additive: they observe the lease
lifecycle that ``RequestRuntimeBinding`` already drives and never influence
scheduling, retries, or request semantics.  Recording must never raise into a
request path, so every public method tolerates unusable input.
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

MAX_TRACKED_ACCOUNTS = 1024


@dataclass(slots=True)
class AccountUsage:
    """Counters for one account across the current process lifetime."""

    requests: int = 0
    success: int = 0
    rate_limited: int = 0
    errors: int = 0
    last_used: str | None = None
    last_success: str | None = None
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AccountUsageTracker:
    """Bounded, thread-safe counters keyed by managed account ID."""

    def __init__(self, max_accounts: int = MAX_TRACKED_ACCOUNTS) -> None:
        self._max_accounts = max(1, int(max_accounts))
        self._lock = threading.Lock()
        self._usage: dict[str, AccountUsage] = {}

    def _entry(self, account_id: object) -> AccountUsage | None:
        if not isinstance(account_id, str) or not account_id:
            return None
        entry = self._usage.get(account_id)
        if entry is not None:
            return entry
        if len(self._usage) >= self._max_accounts:
            return None
        entry = AccountUsage()
        self._usage[account_id] = entry
        return entry

    def record_request(self, account_id: object) -> None:
        with self._lock:
            entry = self._entry(account_id)
            if entry is None:
                return
            entry.requests += 1
            entry.last_used = _utc_now()

    def record_success(self, account_id: object) -> None:
        with self._lock:
            entry = self._entry(account_id)
            if entry is None:
                return
            entry.success += 1
            entry.last_success = _utc_now()

    def record_rate_limited(self, account_id: object) -> None:
        with self._lock:
            entry = self._entry(account_id)
            if entry is None:
                return
            entry.rate_limited += 1
            entry.last_error = _utc_now()

    def record_error(self, account_id: object) -> None:
        with self._lock:
            entry = self._entry(account_id)
            if entry is None:
                return
            entry.errors += 1
            entry.last_error = _utc_now()

    def get(self, account_id: object) -> AccountUsage:
        with self._lock:
            entry = self._usage.get(account_id) if isinstance(account_id, str) else None
            if entry is None:
                return AccountUsage()
            return AccountUsage(**asdict(entry))

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                account_id: usage.to_dict()
                for account_id, usage in self._usage.items()
            }

    def totals(self) -> dict[str, int]:
        with self._lock:
            values = list(self._usage.values())
        return {
            "accounts": len(values),
            "requests": sum(usage.requests for usage in values),
            "success": sum(usage.success for usage in values),
            "rate_limited": sum(usage.rate_limited for usage in values),
            "errors": sum(usage.errors for usage in values),
        }

    def reset(self) -> None:
        with self._lock:
            self._usage.clear()


account_usage = AccountUsageTracker()


__all__ = [
    "MAX_TRACKED_ACCOUNTS",
    "AccountUsage",
    "AccountUsageTracker",
    "account_usage",
]
