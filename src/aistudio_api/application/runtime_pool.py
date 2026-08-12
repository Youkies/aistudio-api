"""Concurrency-safe pool of account-scoped browser runtimes.

The pool deliberately owns only runtime scheduling and lifecycle.  It does not
know how an account logs in or where a profile is stored.  A slot identifies one
account/profile generation and exposes exactly one request lease at a time.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field
from enum import Enum
from itertools import count
from typing import Any, Generic, TypeVar


ClientT = TypeVar("ClientT")
RuntimeKey = tuple[str, str]
ShutdownHook = Callable[["RuntimeSlot[Any]"], Awaitable[None] | None]


class RuntimeState(str, Enum):
    """Whether a runtime is eligible to receive new requests."""

    HEALTHY = "healthy"
    DRAINING = "draining"
    FAILED = "failed"


class RuntimePoolError(RuntimeError):
    """Base class for runtime-pool failures."""


class RuntimePoolClosed(RuntimePoolError):
    """Raised when acquiring from a pool that is shutting down or closed."""


class RuntimeAcquireTimeout(TimeoutError, RuntimePoolError):
    """Raised when no matching healthy runtime becomes available in time."""


class DuplicateRuntimeError(ValueError, RuntimePoolError):
    """Raised when an account/generation pair is registered more than once."""


class UnknownRuntimeError(KeyError, RuntimePoolError):
    """Raised when a state operation targets an unknown runtime."""


@dataclass(slots=True)
class RuntimeSlot(Generic[ClientT]):
    """One account-scoped runtime and its scheduling state.

    ``account_id`` and ``generation`` form the stable unique key.  The same
    account may temporarily have multiple generations while an old generation
    drains and a replacement is staged.
    """

    account_id: str
    generation: str
    client: ClientT
    state: RuntimeState = RuntimeState.HEALTHY
    available_at: float = 0.0
    consecutive_failures: int = 0
    _lease_token: int | None = field(default=None, init=False, repr=False)
    _shutdown_called: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.account_id:
            raise ValueError("account_id must not be empty")
        if not self.generation:
            raise ValueError("generation must not be empty")
        if not isinstance(self.state, RuntimeState):
            self.state = RuntimeState(self.state)
        if self.available_at < 0:
            raise ValueError("available_at must be non-negative")
        if self.consecutive_failures < 0:
            raise ValueError("consecutive_failures must be non-negative")

    @property
    def key(self) -> RuntimeKey:
        return self.account_id, self.generation

    @property
    def busy(self) -> bool:
        return self._lease_token is not None


class RuntimeLease(Generic[ClientT]):
    """Exclusive, async context-managed access to a runtime slot."""

    __slots__ = ("_pool", "_slot", "_token", "_release_task", "_released")

    def __init__(
        self,
        pool: "RuntimePool[ClientT]",
        slot: RuntimeSlot[ClientT],
        token: int,
    ) -> None:
        self._pool = pool
        self._slot = slot
        self._token = token
        self._release_task: asyncio.Task[None] | None = None
        self._released = False

    @property
    def account_id(self) -> str:
        return self._slot.account_id

    @property
    def generation(self) -> str:
        return self._slot.generation

    @property
    def key(self) -> RuntimeKey:
        return self._slot.key

    @property
    def client(self) -> ClientT:
        return self._slot.client

    @property
    def released(self) -> bool:
        return self._released

    async def release(self) -> None:
        """Release the slot once; cancellation cannot strand the lease."""

        if self._released:
            return
        if self._release_task is None:
            self._release_task = asyncio.create_task(
                self._pool._release(self._slot.key, self._token)
            )

        try:
            await asyncio.shield(self._release_task)
        except asyncio.CancelledError:
            # Finish the tiny condition update before preserving cancellation.
            await self._release_task
            self._released = True
            raise
        self._released = True

    async def __aenter__(self) -> "RuntimeLease[ClientT]":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        await self.release()
        return False


class RuntimePool(Generic[ClientT]):
    """Schedule independent runtimes with a one-request-per-slot invariant."""

    def __init__(
        self,
        slots: Iterable[RuntimeSlot[ClientT]] = (),
        *,
        shutdown_hook: ShutdownHook | None = None,
    ) -> None:
        self._slots: dict[RuntimeKey, RuntimeSlot[ClientT]] = {}
        for slot in slots:
            if slot.key in self._slots:
                raise DuplicateRuntimeError(
                    f"runtime already registered: {slot.account_id}/{slot.generation}"
                )
            self._ensure_single_healthy_generation(slot)
            self._slots[slot.key] = slot

        self._condition = asyncio.Condition()
        self._shutdown_lock = asyncio.Lock()
        self._shutdown_hook = shutdown_hook
        self._tokens = count(1)
        self._cursor = 0
        self._shutting_down = False
        self._closed = False

    @property
    def size(self) -> int:
        return len(self._slots)

    @property
    def in_flight(self) -> int:
        return sum(slot.busy for slot in self._slots.values())

    @property
    def ready_count(self) -> int:
        """Number of healthy, non-cooling runtimes, including leased ones."""

        now = time.monotonic()
        return sum(
            slot.state is RuntimeState.HEALTHY and slot.available_at <= now
            for slot in self._slots.values()
        )

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def __aenter__(self) -> "RuntimePool[ClientT]":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        await self.shutdown()
        return False

    async def add_slot(self, slot: RuntimeSlot[ClientT]) -> None:
        """Register a unique account/generation runtime."""

        async with self._condition:
            if self._shutting_down or self._closed:
                raise RuntimePoolClosed("runtime pool is shutting down")
            if slot.key in self._slots:
                raise DuplicateRuntimeError(
                    f"runtime already registered: {slot.account_id}/{slot.generation}"
                )
            self._ensure_single_healthy_generation(slot)
            self._slots[slot.key] = slot
            self._condition.notify_all()

    async def replace_account_slot(
        self,
        slot: RuntimeSlot[ClientT],
    ) -> tuple[RuntimeSlot[ClientT], ...]:
        """Atomically admit a healthy generation and drain prior healthy ones.

        The displaced slots remain registered until a caller retires them.  This
        lets their existing leases finish while preventing any new admission.
        """

        if slot.state is not RuntimeState.HEALTHY:
            raise ValueError("replacement runtime must be healthy")

        async with self._condition:
            if self._shutting_down or self._closed:
                raise RuntimePoolClosed("runtime pool is shutting down")
            if slot.key in self._slots:
                raise DuplicateRuntimeError(
                    f"runtime already registered: {slot.account_id}/{slot.generation}"
                )

            displaced: list[RuntimeSlot[ClientT]] = []
            for existing in self._slots.values():
                if (
                    existing.account_id == slot.account_id
                    and existing.state is RuntimeState.HEALTHY
                ):
                    existing.state = RuntimeState.DRAINING
                    displaced.append(existing)

            self._slots[slot.key] = slot
            self._condition.notify_all()
            return tuple(displaced)

    async def acquire(
        self,
        *,
        timeout: float | None = None,
        account_id: str | None = None,
        generation: str | None = None,
        exclude_keys: Collection[RuntimeKey] | None = None,
    ) -> RuntimeLease[ClientT]:
        """Wait for and exclusively lease a matching healthy runtime.

        A timeout of zero performs a non-blocking attempt.  Filtering is useful
        for readiness probes and targeted drains; ordinary inference should
        normally leave both selectors unset.
        """

        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative or None")

        deadline = None if timeout is None else time.monotonic() + timeout
        excluded = frozenset(exclude_keys or ())

        async with self._condition:
            while True:
                if self._shutting_down or self._closed:
                    raise RuntimePoolClosed("runtime pool is shutting down")

                now = time.monotonic()
                slot = self._pick_available(
                    account_id,
                    generation,
                    excluded,
                    now,
                )
                if slot is not None:
                    token = next(self._tokens)
                    slot._lease_token = token
                    return RuntimeLease(self, slot, token)

                cooldown_delay = self._next_cooldown_delay(
                    account_id,
                    generation,
                    excluded,
                    now,
                )
                remaining = None if deadline is None else deadline - now
                if remaining is not None and remaining <= 0:
                    raise RuntimeAcquireTimeout(
                        "timed out waiting for a healthy runtime"
                    )

                wait_timeout = remaining
                if cooldown_delay is not None:
                    wait_timeout = (
                        cooldown_delay
                        if wait_timeout is None
                        else min(wait_timeout, cooldown_delay)
                    )

                if wait_timeout is None:
                    await self._condition.wait()
                    continue

                try:
                    await asyncio.wait_for(self._condition.wait(), wait_timeout)
                except asyncio.TimeoutError:
                    # Either the acquisition deadline or the nearest cooldown
                    # expired. Re-evaluate under the condition before deciding.
                    continue

    async def cooldown(
        self,
        account_id: str,
        generation: str,
        seconds: float,
        *,
        increment_failure: bool = True,
    ) -> None:
        """Temporarily remove a runtime from admission without spawning a timer."""

        if seconds < 0:
            raise ValueError("cooldown seconds must be non-negative")
        async with self._condition:
            slot = self._require_slot(account_id, generation)
            slot.available_at = max(slot.available_at, time.monotonic() + seconds)
            if increment_failure:
                slot.consecutive_failures += 1
            self._condition.notify_all()

    async def recover(self, account_id: str, generation: str) -> None:
        """Make a runtime healthy immediately and reset its failure streak."""

        async with self._condition:
            slot = self._require_slot(account_id, generation)
            self._ensure_single_healthy_generation(
                slot,
                ignore_key=slot.key,
                prospective_healthy=True,
            )
            slot.state = RuntimeState.HEALTHY
            slot.available_at = 0.0
            slot.consecutive_failures = 0
            self._condition.notify_all()

    async def set_state(
        self,
        account_id: str,
        generation: str,
        state: RuntimeState,
    ) -> None:
        """Set scheduling state without interrupting an in-flight request."""

        state = RuntimeState(state)
        async with self._condition:
            slot = self._require_slot(account_id, generation)
            if state is RuntimeState.HEALTHY:
                self._ensure_single_healthy_generation(
                    slot,
                    ignore_key=slot.key,
                    prospective_healthy=True,
                )
                slot.available_at = 0.0
                slot.consecutive_failures = 0
            slot.state = state
            self._condition.notify_all()

    async def mark_healthy(self, account_id: str, generation: str) -> None:
        await self.recover(account_id, generation)

    async def mark_draining(self, account_id: str, generation: str) -> None:
        await self.set_state(account_id, generation, RuntimeState.DRAINING)

    async def mark_failed(self, account_id: str, generation: str) -> None:
        await self.set_state(account_id, generation, RuntimeState.FAILED)

    async def wait_until_idle(
        self,
        account_id: str,
        generation: str,
        *,
        timeout: float | None = None,
    ) -> None:
        """Wait until a targeted slot has no in-flight request."""

        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative or None")

        async def _wait() -> None:
            async with self._condition:
                slot = self._require_slot(account_id, generation)
                await self._condition.wait_for(lambda: not slot.busy)

        try:
            if timeout is None:
                await _wait()
            else:
                await asyncio.wait_for(_wait(), timeout)
        except asyncio.TimeoutError as exc:
            raise RuntimeAcquireTimeout(
                f"timed out draining runtime {account_id}/{generation}"
            ) from exc

    async def retire_slot(
        self,
        account_id: str,
        generation: str,
        *,
        timeout: float | None = None,
    ) -> RuntimeSlot[ClientT]:
        """Drain, unregister, and close one runtime generation."""

        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative or None")

        deadline = None if timeout is None else time.monotonic() + timeout
        should_close = False

        async with self._condition:
            if self._closed:
                raise RuntimePoolClosed("runtime pool is closed")
            slot = self._require_slot(account_id, generation)
            slot.state = RuntimeState.DRAINING
            self._condition.notify_all()

            while slot.busy:
                if deadline is None:
                    await self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeAcquireTimeout(
                        f"timed out draining runtime {account_id}/{generation}"
                    )
                try:
                    await asyncio.wait_for(self._condition.wait(), remaining)
                except asyncio.TimeoutError as exc:
                    raise RuntimeAcquireTimeout(
                        f"timed out draining runtime {account_id}/{generation}"
                    ) from exc

            current = self._slots.get(slot.key)
            if current is not slot:
                raise UnknownRuntimeError(
                    f"unknown runtime: {account_id}/{generation}"
                )
            del self._slots[slot.key]
            if not slot._shutdown_called:
                slot._shutdown_called = True
                should_close = True
            self._condition.notify_all()

        if should_close:
            await self._close_claimed_slot(slot)
        return slot

    async def shutdown(self, *, timeout: float | None = None) -> None:
        """Stop admission, drain leases, then invoke each slot shutdown hook."""

        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative or None")

        async with self._shutdown_lock:
            if self._closed:
                return

            async with self._condition:
                self._shutting_down = True
                for slot in self._slots.values():
                    if slot.state is RuntimeState.HEALTHY:
                        slot.state = RuntimeState.DRAINING
                self._condition.notify_all()

            async def _wait_for_all_leases() -> None:
                async with self._condition:
                    await self._condition.wait_for(
                        lambda: all(not slot.busy for slot in self._slots.values())
                    )

            drain_error: RuntimeAcquireTimeout | None = None
            cancelled: asyncio.CancelledError | None = None
            try:
                if timeout is None:
                    await _wait_for_all_leases()
                else:
                    await asyncio.wait_for(_wait_for_all_leases(), timeout)
            except asyncio.TimeoutError as exc:
                drain_error = RuntimeAcquireTimeout(
                    "timed out waiting for runtime pool shutdown"
                )
                drain_error.__cause__ = exc
            except asyncio.CancelledError as exc:
                # Once shutdown has stopped admission, cancellation must not
                # strand browser processes or proxy forwarders.
                cancelled = exc

            errors: list[BaseException] = []
            async with self._condition:
                slots_to_close: list[RuntimeSlot[ClientT]] = []
                for slot in tuple(self._slots.values()):
                    if slot._shutdown_called:
                        continue
                    slot._shutdown_called = True
                    slots_to_close.append(slot)

            for slot in slots_to_close:
                try:
                    await self._shutdown_slot(slot)
                except BaseException as exc:  # finish all hooks before reporting
                    errors.append(exc)

            async with self._condition:
                self._closed = True
                self._condition.notify_all()

            if cancelled is not None:
                raise cancelled
            if drain_error is not None:
                if errors:
                    raise RuntimePoolError(
                        "runtime pool drain timed out and "
                        f"{len(errors)} shutdown hook(s) failed"
                    ) from errors[0]
                raise drain_error
            if errors:
                raise RuntimePoolError(
                    f"{len(errors)} runtime shutdown hook(s) failed"
                ) from errors[0]

    def get_slot(self, account_id: str, generation: str) -> RuntimeSlot[ClientT]:
        """Return a registered slot for inspection."""

        return self._require_slot(account_id, generation)

    def _pick_available(
        self,
        account_id: str | None,
        generation: str | None,
        exclude_keys: Collection[RuntimeKey],
        now: float,
    ) -> RuntimeSlot[ClientT] | None:
        slots = list(self._slots.values())
        if not slots:
            return None

        start = self._cursor % len(slots)
        for offset in range(len(slots)):
            index = (start + offset) % len(slots)
            slot = slots[index]
            if not self._matches(slot, account_id, generation, exclude_keys):
                continue
            if (
                slot.state is RuntimeState.HEALTHY
                and not slot.busy
                and slot.available_at <= now
            ):
                self._cursor = (index + 1) % len(slots)
                return slot
        return None

    def _next_cooldown_delay(
        self,
        account_id: str | None,
        generation: str | None,
        exclude_keys: Collection[RuntimeKey],
        now: float,
    ) -> float | None:
        delays = [
            slot.available_at - now
            for slot in self._slots.values()
            if self._matches(slot, account_id, generation, exclude_keys)
            and slot.state is RuntimeState.HEALTHY
            and not slot.busy
            and slot.available_at > now
        ]
        return min(delays) if delays else None

    @staticmethod
    def _matches(
        slot: RuntimeSlot[ClientT],
        account_id: str | None,
        generation: str | None,
        exclude_keys: Collection[RuntimeKey],
    ) -> bool:
        return (
            slot.key not in exclude_keys
            and (account_id is None or slot.account_id == account_id)
            and (generation is None or slot.generation == generation)
        )

    def _ensure_single_healthy_generation(
        self,
        slot: RuntimeSlot[ClientT],
        *,
        ignore_key: RuntimeKey | None = None,
        prospective_healthy: bool = False,
    ) -> None:
        if not prospective_healthy and slot.state is not RuntimeState.HEALTHY:
            return
        for existing in self._slots.values():
            if existing.key == ignore_key:
                continue
            if (
                existing.account_id == slot.account_id
                and existing.state is RuntimeState.HEALTHY
            ):
                raise DuplicateRuntimeError(
                    f"healthy runtime already registered for account {slot.account_id}"
                )

    def _require_slot(
        self,
        account_id: str,
        generation: str,
    ) -> RuntimeSlot[ClientT]:
        key = (account_id, generation)
        try:
            return self._slots[key]
        except KeyError as exc:
            raise UnknownRuntimeError(
                f"unknown runtime: {account_id}/{generation}"
            ) from exc

    async def _release(self, key: RuntimeKey, token: int) -> None:
        async with self._condition:
            slot = self._slots.get(key)
            if slot is None or slot._lease_token != token:
                return
            slot._lease_token = None
            self._condition.notify_all()

    async def _shutdown_slot(self, slot: RuntimeSlot[ClientT]) -> None:
        if self._shutdown_hook is not None:
            result = self._shutdown_hook(slot)
            if inspect.isawaitable(result):
                await result
            return

        close = getattr(slot.client, "aclose", None)
        if close is None:
            close = getattr(slot.client, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    async def _close_claimed_slot(self, slot: RuntimeSlot[ClientT]) -> None:
        """Finish an already-claimed close even if the caller is cancelled."""

        task = asyncio.create_task(self._shutdown_slot(slot))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise
