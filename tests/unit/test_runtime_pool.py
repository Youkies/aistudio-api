import asyncio

import pytest

from aistudio_api.application.runtime_pool import (
    DuplicateRuntimeError,
    RuntimeAcquireTimeout,
    RuntimePool,
    RuntimePoolClosed,
    RuntimeSlot,
    RuntimeState,
)


class ConcurrencyProbe:
    def __init__(self) -> None:
        self.active = 0
        self.maximum = 0
        self.entered = 0
        self._lock = asyncio.Lock()

    async def call(self, release: asyncio.Event, all_entered: asyncio.Event, target: int):
        async with self._lock:
            self.active += 1
            self.entered += 1
            self.maximum = max(self.maximum, self.active)
            if self.entered == target:
                all_entered.set()
        try:
            await release.wait()
            return "ok"
        finally:
            async with self._lock:
                self.active -= 1


class FakeClient:
    def __init__(self, probe: ConcurrencyProbe) -> None:
        self.probe = probe
        self.closed = False
        self.close_calls = 0

    async def request(
        self,
        release: asyncio.Event,
        all_entered: asyncio.Event,
        target: int,
    ) -> str:
        return await self.probe.call(release, all_entered, target)

    async def aclose(self) -> None:
        self.close_calls += 1
        self.closed = True


def _slot(index: int, probe: ConcurrencyProbe) -> RuntimeSlot[FakeClient]:
    return RuntimeSlot(
        account_id=f"account-{index}",
        generation=f"generation-{index}",
        client=FakeClient(probe),
    )


def test_ten_slots_run_ten_real_coroutines_concurrently():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        pool = RuntimePool([_slot(index, probe) for index in range(10)])
        release = asyncio.Event()
        all_entered = asyncio.Event()

        async def worker() -> str:
            lease = await pool.acquire(timeout=1)
            async with lease:
                return await lease.client.request(release, all_entered, 10)

        tasks = [asyncio.create_task(worker()) for _ in range(10)]
        await asyncio.wait_for(all_entered.wait(), timeout=1)

        assert probe.active == 10
        assert probe.maximum == 10
        assert pool.in_flight == 10
        assert pool.ready_count == 10

        release.set()
        assert await asyncio.gather(*tasks) == ["ok"] * 10
        assert pool.in_flight == 0
        await pool.shutdown()

    asyncio.run(scenario())


def test_one_slot_never_runs_two_requests_concurrently():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        pool = RuntimePool([_slot(0, probe)])
        order: list[str] = []
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def first() -> None:
            lease = await pool.acquire(timeout=1)
            async with lease:
                order.append("first-enter")
                first_entered.set()
                await release_first.wait()
                order.append("first-exit")

        async def second() -> None:
            await first_entered.wait()
            lease = await pool.acquire(timeout=1)
            async with lease:
                order.append("second-enter")

        first_task = asyncio.create_task(first())
        second_task = asyncio.create_task(second())
        await asyncio.wait_for(first_entered.wait(), timeout=1)
        await asyncio.sleep(0)
        assert pool.in_flight == 1
        assert order == ["first-enter"]

        release_first.set()
        await asyncio.gather(first_task, second_task)

        assert order == ["first-enter", "first-exit", "second-enter"]
        assert pool.in_flight == 0
        await pool.shutdown()

    asyncio.run(scenario())


def test_exception_and_cancellation_both_release_a_slot():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        pool = RuntimePool([_slot(0, probe)])

        with pytest.raises(RuntimeError, match="request failed"):
            lease = await pool.acquire(timeout=0)
            async with lease:
                raise RuntimeError("request failed")

        assert pool.in_flight == 0

        entered = asyncio.Event()

        async def cancelled_worker() -> None:
            lease = await pool.acquire(timeout=0)
            async with lease:
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(cancelled_worker())
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert pool.in_flight == 0
        replacement = await pool.acquire(timeout=0)
        await replacement.release()
        await pool.shutdown()

    asyncio.run(scenario())


def test_acquire_times_out_and_non_healthy_slots_are_not_scheduled():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        first = _slot(0, probe)
        second = _slot(1, probe)
        pool = RuntimePool([first, second])

        await pool.mark_draining(first.account_id, first.generation)
        await pool.mark_failed(second.account_id, second.generation)
        assert first.state is RuntimeState.DRAINING
        assert second.state is RuntimeState.FAILED

        with pytest.raises(RuntimeAcquireTimeout):
            await pool.acquire(timeout=0.01)

        await pool.mark_healthy(second.account_id, second.generation)
        lease = await pool.acquire(timeout=0, account_id=second.account_id)
        assert lease.key == second.key
        await lease.release()
        await pool.shutdown()

    asyncio.run(scenario())


def test_account_generation_key_is_unique():
    probe = ConcurrencyProbe()
    original = _slot(0, probe)

    with pytest.raises(DuplicateRuntimeError):
        RuntimePool([original, _slot(0, probe)])

    async def scenario() -> None:
        pool = RuntimePool([original])
        with pytest.raises(DuplicateRuntimeError):
            await pool.add_slot(_slot(0, probe))
        await pool.shutdown()

    asyncio.run(scenario())


def test_excluded_slots_are_never_acquired():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        first = _slot(0, probe)
        second = _slot(1, probe)
        pool = RuntimePool([first, second])

        lease = await pool.acquire(timeout=0, exclude_keys={first.key})
        assert lease.key == second.key
        await lease.release()

        with pytest.raises(RuntimeAcquireTimeout):
            await pool.acquire(timeout=0, exclude_keys={first.key, second.key})

        await pool.shutdown()

    asyncio.run(scenario())


def test_acquire_wakes_for_nearest_cooldown_and_recover_resets_failures():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        slow = _slot(0, probe)
        fast = _slot(1, probe)
        pool = RuntimePool([slow, fast])

        await pool.cooldown(slow.account_id, slow.generation, 1.0)
        await pool.cooldown(fast.account_id, fast.generation, 0.02)
        assert pool.ready_count == 0
        assert slow.consecutive_failures == 1
        assert fast.consecutive_failures == 1

        started = asyncio.get_running_loop().time()
        lease = await pool.acquire(timeout=0.5)
        elapsed = asyncio.get_running_loop().time() - started
        assert lease.key == fast.key
        assert elapsed >= 0.01
        await lease.release()

        await pool.cooldown(fast.account_id, fast.generation, 0)
        assert fast.consecutive_failures == 2
        await pool.recover(fast.account_id, fast.generation)
        assert fast.available_at == 0
        assert fast.consecutive_failures == 0
        assert pool.ready_count == 1

        await pool.shutdown()

    asyncio.run(scenario())


def test_only_one_healthy_generation_per_account():
    probe = ConcurrencyProbe()
    first = RuntimeSlot("shared-account", "generation-1", FakeClient(probe))
    second = RuntimeSlot("shared-account", "generation-2", FakeClient(probe))

    with pytest.raises(DuplicateRuntimeError, match="healthy runtime"):
        RuntimePool([first, second])

    async def scenario() -> None:
        draining = RuntimeSlot(
            "shared-account",
            "generation-draining",
            FakeClient(probe),
            state=RuntimeState.DRAINING,
        )
        pool = RuntimePool([first, draining])

        with pytest.raises(DuplicateRuntimeError, match="healthy runtime"):
            await pool.add_slot(second)
        with pytest.raises(DuplicateRuntimeError, match="healthy runtime"):
            await pool.mark_healthy(draining.account_id, draining.generation)

        await pool.shutdown()

    asyncio.run(scenario())


def test_replace_is_atomic_and_retire_waits_then_closes_displaced_slot():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        old = RuntimeSlot("shared-account", "generation-old", FakeClient(probe))
        new = RuntimeSlot("shared-account", "generation-new", FakeClient(probe))
        pool = RuntimePool([old])
        old_lease = await pool.acquire(timeout=0)

        displaced = await pool.replace_account_slot(new)
        assert displaced == (old,)
        assert old.state is RuntimeState.DRAINING
        assert new.state is RuntimeState.HEALTHY
        assert pool.ready_count == 1

        new_lease = await pool.acquire(timeout=0, account_id="shared-account")
        assert new_lease.key == new.key
        await new_lease.release()

        retire_task = asyncio.create_task(
            pool.retire_slot(old.account_id, old.generation, timeout=1)
        )
        await asyncio.sleep(0)
        assert not retire_task.done()
        assert not old.client.closed

        await old_lease.release()
        retired = await retire_task
        assert retired is old
        assert old.client.closed
        assert old.client.close_calls == 1
        assert pool.size == 1

        await pool.shutdown()
        assert new.client.closed

    asyncio.run(scenario())


def test_retire_timeout_keeps_slot_draining_for_a_later_retry():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        slot = _slot(0, probe)
        pool = RuntimePool([slot])
        lease = await pool.acquire(timeout=0)

        with pytest.raises(RuntimeAcquireTimeout, match="timed out draining"):
            await pool.retire_slot(slot.account_id, slot.generation, timeout=0.01)

        assert slot.state is RuntimeState.DRAINING
        assert not slot.client.closed
        assert pool.size == 1

        await lease.release()
        await pool.retire_slot(slot.account_id, slot.generation, timeout=0)
        assert slot.client.closed
        assert pool.size == 0
        await pool.shutdown()

    asyncio.run(scenario())


def test_shutdown_drains_leases_invokes_hook_and_rejects_new_work():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        slots = [_slot(0, probe), _slot(1, probe)]
        hook_calls: list[tuple[str, str]] = []

        async def shutdown_hook(slot: RuntimeSlot[FakeClient]) -> None:
            hook_calls.append(slot.key)
            await slot.client.aclose()

        pool = RuntimePool(slots, shutdown_hook=shutdown_hook)
        lease = await pool.acquire(timeout=0)
        shutdown_task = asyncio.create_task(pool.shutdown(timeout=1))
        await asyncio.sleep(0)

        assert not shutdown_task.done()
        with pytest.raises(RuntimePoolClosed):
            await pool.acquire(timeout=0)

        await lease.release()
        await shutdown_task

        assert pool.is_closed
        assert set(hook_calls) == {slot.key for slot in slots}
        assert all(slot.client.closed for slot in slots)

        # Shutdown is idempotent and hooks run exactly once.
        await pool.shutdown()
        assert len(hook_calls) == 2

    asyncio.run(scenario())


def test_shutdown_timeout_still_closes_every_slot_before_reporting():
    async def scenario() -> None:
        probe = ConcurrencyProbe()
        slots = [_slot(0, probe), _slot(1, probe)]
        hook_calls: list[tuple[str, str]] = []

        async def shutdown_hook(slot: RuntimeSlot[FakeClient]) -> None:
            hook_calls.append(slot.key)
            await slot.client.aclose()

        pool = RuntimePool(slots, shutdown_hook=shutdown_hook)
        lease = await pool.acquire(timeout=0)

        with pytest.raises(RuntimeAcquireTimeout, match="pool shutdown"):
            await pool.shutdown(timeout=0.01)

        assert pool.is_closed
        assert set(hook_calls) == {slot.key for slot in slots}
        assert all(slot.client.closed for slot in slots)
        assert all(slot.client.close_calls == 1 for slot in slots)

        # A lease can still finish its cancellation-safe bookkeeping after the
        # forced resource close, and idempotent shutdown does not close twice.
        await lease.release()
        await pool.shutdown()
        assert all(slot.client.close_calls == 1 for slot in slots)

    asyncio.run(scenario())
