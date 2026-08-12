from __future__ import annotations

import asyncio

from aistudio_api.api.request_runtime import RequestRuntimeBinding, RuntimeRotationReason
from aistudio_api.application.account_usage import AccountUsageTracker, account_usage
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


def test_rotation_reason_selects_the_counter_it_increments():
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
    assert usage.rate_limited == 1
    assert usage.errors == 2
    account_usage.reset()
