from __future__ import annotations

import asyncio

from aistudio_api.api.request_runtime import (
    RequestRuntimeBinding,
    RuntimeRotationReason,
    _current_request_binding,
)
from aistudio_api.application.account_usage import AccountUsageTracker, account_usage
from aistudio_api.application.api_service_common import record_rotator_event
from aistudio_api.application.runtime_pool import RuntimePool, RuntimeSlot


def _pool() -> RuntimePool[object]:
    return RuntimePool([RuntimeSlot("acc_one", "gen_one", object())])


def test_counters_are_per_account_and_bounded():
    tracker = AccountUsageTracker(max_accounts=1)
    tracker.record_request("acc_one")
    tracker.record_success("acc_one")
    tracker.record_error("acc_one")
    tracker.record_request("acc_two")

    snapshot = tracker.snapshot()
    assert set(snapshot) == {"acc_one"}
    assert snapshot["acc_one"]["requests"] == 1
    assert snapshot["acc_one"]["success"] == 1
    assert snapshot["acc_one"]["errors"] == 1
    assert snapshot["acc_one"]["last_used"] is not None


def test_unusable_account_ids_are_ignored_without_raising():
    tracker = AccountUsageTracker()
    tracker.record_request(None)
    tracker.record_success(b"acc")
    tracker.record_rate_limited("")

    assert tracker.snapshot() == {}
    assert tracker.totals()["requests"] == 0


def test_totals_aggregate_every_tracked_account():
    tracker = AccountUsageTracker()
    tracker.record_request("acc_one")
    tracker.record_request("acc_two")
    tracker.record_rate_limited("acc_two")

    assert tracker.totals() == {
        "accounts": 2,
        "requests": 2,
        "success": 0,
        "rate_limited": 1,
        "errors": 0,
    }


def test_lease_and_success_are_counted_for_the_leased_account():
    account_usage.reset()

    async def scenario() -> None:
        binding = RequestRuntimeBinding(_pool(), acquire_timeout=0)
        await binding.lease()
        await binding.record_success()
        await binding.release()

    asyncio.run(scenario())

    usage = account_usage.get("acc_one")
    assert usage.requests == 1
    assert usage.success == 1
    assert usage.errors == 0


def test_rotation_only_counts_the_lease_it_takes():
    """Outcomes belong to the protocol handler; rotation must not count twice."""

    account_usage.reset()

    async def scenario(reason: RuntimeRotationReason) -> None:
        binding = RequestRuntimeBinding(_pool(), acquire_timeout=0)
        await binding.lease()
        await binding.rotate(reason)
        await binding.release()

    asyncio.run(scenario(RuntimeRotationReason.RATE_LIMITED))
    asyncio.run(scenario(RuntimeRotationReason.AUTH))
    asyncio.run(scenario(RuntimeRotationReason.TRANSIENT))

    usage = account_usage.get("acc_one")
    assert usage.requests == 3
    assert usage.rate_limited == 0
    assert usage.errors == 0
    account_usage.reset()


def test_handler_outcomes_are_attributed_to_the_serving_account():
    account_usage.reset()

    async def scenario() -> None:
        binding = RequestRuntimeBinding(_pool(), acquire_timeout=0)
        token = _current_request_binding.set(binding)
        try:
            await binding.lease()
            record_rotator_event("success")
            await binding.release()
        finally:
            _current_request_binding.reset(token)

    asyncio.run(scenario())

    usage = account_usage.get("acc_one")
    assert usage.requests == 1
    assert usage.success == 1
    assert usage.last_success is not None
    account_usage.reset()


def test_a_rate_limited_retry_counts_one_429_and_one_success():
    """The panel must show which account was throttled and which one served."""

    account_usage.reset()
    pool = RuntimePool(
        [
            RuntimeSlot("acc_one", "gen_one", object()),
            RuntimeSlot("acc_two", "gen_two", object()),
        ]
    )

    async def scenario() -> None:
        binding = RequestRuntimeBinding(pool, acquire_timeout=0)
        token = _current_request_binding.set(binding)
        try:
            await binding.lease()
            record_rotator_event("rate_limited")
            await binding.rotate(RuntimeRotationReason.RATE_LIMITED)
            await binding.client()
            record_rotator_event("success")
            await binding.release()
        finally:
            _current_request_binding.reset(token)

    asyncio.run(scenario())

    first = account_usage.get("acc_one")
    second = account_usage.get("acc_two")
    assert (first.requests, first.rate_limited, first.success) == (1, 1, 0)
    assert (second.requests, second.rate_limited, second.success) == (1, 0, 1)
    account_usage.reset()


def test_outcome_recording_outside_a_request_is_ignored():
    account_usage.reset()

    record_rotator_event("success")

    assert account_usage.totals()["success"] == 0
