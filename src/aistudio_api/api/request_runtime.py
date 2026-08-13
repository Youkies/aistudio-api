"""Bind one exclusive browser runtime to the lifetime of an HTTP request.

The runtime pool owns scheduling; this module owns request scope.  A binding is
created for every HTTP request but acquires no runtime until an inference path
actually asks for a client.  Keeping acquisition lazy means health, static and
management routes can share the middleware without consuming browser slots.

``RequestRuntimeMiddleware`` is deliberately pure ASGI.  Awaiting the wrapped
application covers the complete ``StreamingResponse`` send lifecycle, so its
``finally`` block releases the lease after the final body chunk, an exception,
or client-disconnect cancellation.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar, Token
from enum import Enum
from typing import Any, Generic, TypeAlias, TypeVar, cast

from aistudio_api.application.account_usage import account_usage
from aistudio_api.application.request_log import (
    finish_request,
    record_attempt,
    reset_request,
    start_request,
)
from aistudio_api.application.runtime_pool import (
    RuntimeKey,
    RuntimeLease,
    RuntimePool,
)


ClientT = TypeVar("ClientT")
ASGIMessage: TypeAlias = dict[str, Any]
ASGIScope: TypeAlias = dict[str, Any]
ASGIReceive: TypeAlias = Callable[[], Awaitable[ASGIMessage]]
ASGISend: TypeAlias = Callable[[ASGIMessage], Awaitable[None]]
ASGIApp: TypeAlias = Callable[[ASGIScope, ASGIReceive, ASGISend], Awaitable[None]]
PoolProvider: TypeAlias = Callable[[], RuntimePool[ClientT] | None]


DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60.0
DEFAULT_TRANSIENT_COOLDOWN_SECONDS = 5.0


class RequestRuntimeError(RuntimeError):
    """Base class for request/runtime binding errors."""


class RequestRuntimeContextMissing(RequestRuntimeError):
    """No HTTP request binding exists in the current async context."""


class RequestRuntimePoolUnavailable(RequestRuntimeError):
    """The application has not installed a usable authoritative pool."""


class RequestRuntimeClosed(RequestRuntimeError):
    """A request tried to use its binding after response cleanup began."""


class RequestRuntimeNotAcquired(RequestRuntimeError):
    """A synchronous operation needs the request's already-acquired client."""


class RuntimeRotationReason(str, Enum):
    """Scheduling action to apply before retrying on another runtime."""

    RATE_LIMITED = "rate_limited"
    AUTH = "auth"
    TRANSIENT = "transient"


_current_request_binding: ContextVar["RequestRuntimeBinding[Any] | None"] = (
    ContextVar("aistudio_request_runtime_binding", default=None)
)


def _record_usage(event: str, key: RuntimeKey | None) -> None:
    """Update console counters; observation may never break a request."""

    if key is None:
        return
    try:
        recorder = getattr(account_usage, f"record_{event}")
        recorder(key[0])
    except Exception:
        pass
    if event == "request":
        try:
            record_attempt(key[0])
        except Exception:
            pass


def _as_pool_provider(
    pool_or_provider: RuntimePool[ClientT] | PoolProvider[ClientT],
) -> PoolProvider[ClientT]:
    if isinstance(pool_or_provider, RuntimePool):
        return lambda: pool_or_provider
    if callable(pool_or_provider):
        return pool_or_provider
    raise TypeError("a RuntimePool or pool provider is required")


class RequestRuntimeBinding(Generic[ClientT]):
    """A lazy, request-local exclusive runtime lease.

    Rotation excludes every runtime already rejected by this request.  That
    prevents an immediate retry from round-robinning back to the same account,
    even when a zero-length cooldown is configured.  The binding itself does
    not decide whether an SSE response may retry after emitting data; callers
    retain that protocol-level responsibility.
    """

    def __init__(
        self,
        pool: RuntimePool[ClientT] | PoolProvider[ClientT],
        *,
        acquire_timeout: float | None = None,
        rate_limit_cooldown: float = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
        transient_cooldown: float = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    ) -> None:
        if acquire_timeout is not None and acquire_timeout < 0:
            raise ValueError("acquire_timeout must be non-negative or None")
        if rate_limit_cooldown < 0:
            raise ValueError("rate_limit_cooldown must be non-negative")
        if transient_cooldown < 0:
            raise ValueError("transient_cooldown must be non-negative")

        self._pool_provider = _as_pool_provider(pool)
        self._acquire_timeout = acquire_timeout
        self._rate_limit_cooldown = rate_limit_cooldown
        self._transient_cooldown = transient_cooldown
        self._exclude_keys: set[RuntimeKey] = set()
        self._lease: RuntimeLease[ClientT] | None = None
        self._lease_pool: RuntimePool[ClientT] | None = None
        self._lock = asyncio.Lock()
        self._closing = False
        self._released = False
        self._release_task: asyncio.Task[None] | None = None

    @property
    def exclude_keys(self) -> frozenset[RuntimeKey]:
        """Immutable view of runtimes rejected during this request."""

        return frozenset(self._exclude_keys)

    @property
    def current_key(self) -> RuntimeKey | None:
        lease = self._lease
        return None if lease is None or lease.released else lease.key

    @property
    def has_lease(self) -> bool:
        return self.current_key is not None

    @property
    def closed(self) -> bool:
        return self._closing or self._released

    @property
    def current_client(self) -> ClientT:
        """Return the already-leased client without performing async I/O."""

        lease = self._lease
        if lease is None or lease.released:
            raise RequestRuntimeNotAcquired(
                "the current request has not acquired a runtime"
            )
        return lease.client

    async def lease(self) -> RuntimeLease[ClientT]:
        """Lazily acquire and memoize this request's exclusive lease."""

        lease = self._lease
        if lease is not None and not lease.released:
            return lease

        async with self._lock:
            self._ensure_open()
            lease = self._lease
            if lease is not None and not lease.released:
                return lease

            pool = self._pool_provider()
            if pool is None:
                raise RequestRuntimePoolUnavailable(
                    "the runtime pool is not initialized"
                )
            lease = await pool.acquire(
                timeout=self._acquire_timeout,
                exclude_keys=self._exclude_keys,
            )
            self._lease = lease
            self._lease_pool = pool
            _record_usage("request", lease.key)
            return lease

    async def acquire(self) -> RuntimeLease[ClientT]:
        """Alias useful to dependency code that wants to pre-acquire a slot."""

        return await self.lease()

    async def client(self) -> ClientT:
        """Return the request's client, acquiring its lease on first use."""

        return (await self.lease()).client

    async def rotate(
        self,
        reason: RuntimeRotationReason | str,
    ) -> None:
        """Reject and safely release the current runtime for a later retry.

        The replacement remains lazy: the next proxy call acquires it.  This
        avoids occupying another expensive browser when a caller decides not
        to retry after all (for example, after an SSE chunk was already sent).
        """

        try:
            normalized_reason = RuntimeRotationReason(reason)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RuntimeRotationReason)
            raise ValueError(f"unknown rotation reason; expected one of: {valid}") from exc

        task = asyncio.create_task(self._rotate_once(normalized_reason))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # The caller keeps its cancellation, but the slot transition and
            # release must finish or one disconnected request can strand it.
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def record_success(self) -> None:
        """Recover the currently leased runtime after a successful request.

        Success reporting is intentionally harmless when a route did not need
        a runtime, or when response teardown already closed the binding.  This
        lets protocol services call it uniformly from their success paths.
        """

        async with self._lock:
            if self._closing or self._released:
                return
            lease = self._lease
            pool = self._lease_pool
            if lease is None or lease.released or pool is None:
                return
            await pool.recover(*lease.key)
            _record_usage("success", lease.key)

    async def _rotate_once(self, reason: RuntimeRotationReason) -> None:
        async with self._lock:
            self._ensure_open()
            lease = self._lease
            pool = self._lease_pool
            if lease is None or lease.released or pool is None:
                raise RequestRuntimeNotAcquired(
                    "cannot rotate before this request acquires a runtime"
                )

            key = lease.key
            # Exclude before the scheduling transition.  Even if the pool is
            # concurrently shutting down or rejects the transition, this
            # request must never reacquire the runtime it just rejected.
            self._exclude_keys.add(key)
            # Outcome counters are recorded by the protocol handlers, which see
            # every success and failure. Recording here too would double count
            # the rate-limited rotations, which are the only ones they trigger.
            try:
                if reason is RuntimeRotationReason.AUTH:
                    await pool.mark_failed(*key)
                elif reason is RuntimeRotationReason.RATE_LIMITED:
                    await pool.cooldown(*key, self._rate_limit_cooldown)
                else:
                    await pool.cooldown(*key, self._transient_cooldown)
            finally:
                self._lease = None
                self._lease_pool = None
                await lease.release()

    async def release(self) -> None:
        """Close the binding and release its slot exactly once.

        Cleanup runs in its own shielded task.  Cancellation is re-raised only
        after that task has completed, matching the pool's no-stranded-lease
        invariant.
        """

        if self._released:
            return
        if self._release_task is None:
            # Set this synchronously before yielding so no sibling coroutine
            # can start a fresh lazy acquisition behind request teardown.
            self._closing = True
            self._release_task = asyncio.create_task(self._release_once())

        try:
            await asyncio.shield(self._release_task)
        except asyncio.CancelledError:
            await asyncio.gather(self._release_task, return_exceptions=True)
            raise

    async def _release_once(self) -> None:
        try:
            async with self._lock:
                lease = self._lease
                self._lease = None
                self._lease_pool = None
                if lease is not None:
                    await lease.release()
        finally:
            self._released = True

    def _ensure_open(self) -> None:
        if self._closing or self._released:
            raise RequestRuntimeClosed("the HTTP request runtime is closed")


def get_current_request_binding() -> RequestRuntimeBinding[Any]:
    """Return the binding installed for the current HTTP request."""

    binding = _current_request_binding.get()
    if binding is None:
        raise RequestRuntimeContextMissing(
            "no request runtime binding exists in this async context"
        )
    return binding


class RuntimeClientProxy(Generic[ClientT]):
    """Resolve all client calls against the current request lease.

    A proxy with no explicit binding is safe to keep as a singleton: every
    invocation resolves the ContextVar of the calling task.  An explicit
    binding is convenient for an async FastAPI dependency that pre-acquires a
    slot and then returns ``RuntimeClientProxy(binding)``.
    """

    def __init__(self, binding: RequestRuntimeBinding[ClientT] | None = None) -> None:
        self._explicit_binding = binding

    @property
    def binding(self) -> RequestRuntimeBinding[ClientT]:
        if self._explicit_binding is not None:
            return self._explicit_binding
        return cast(RequestRuntimeBinding[ClientT], get_current_request_binding())

    async def generate_content(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("generate_content", *args, **kwargs)

    async def generate_image(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("generate_image", *args, **kwargs)

    async def warmup(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("warmup", *args, **kwargs)

    async def stream_generate_content(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[Any]:
        async for event in self._stream(
            "stream_generate_content", *args, **kwargs
        ):
            yield event

    async def stream_chat(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async for event in self._stream("stream_chat", *args, **kwargs):
            yield event

    def clear_snapshot_cache(self) -> Any:
        """Clear only the client already leased by the current request."""

        client = self.binding.current_client
        clear = getattr(client, "clear_snapshot_cache")
        return clear()

    async def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        client = await self.binding.client()
        target = getattr(client, name)
        result = target(*args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _stream(
        self, name: str, *args: Any, **kwargs: Any
    ) -> AsyncIterator[Any]:
        client = await self.binding.client()
        target = getattr(client, name)
        stream = target(*args, **kwargs)
        if inspect.isawaitable(stream):
            stream = await stream
        if not hasattr(stream, "__aiter__"):
            raise TypeError(f"client method {name!r} did not return an async iterator")

        try:
            async for event in stream:
                yield event
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                result = close()
                if inspect.isawaitable(result):
                    await result

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        if name.startswith("_"):
            raise AttributeError(name)

        async def forwarded(*args: Any, **kwargs: Any) -> Any:
            return await self._call(name, *args, **kwargs)

        return forwarded


def get_request_runtime_client(
    binding: RequestRuntimeBinding[ClientT] | None = None,
) -> RuntimeClientProxy[ClientT]:
    """Create a client facade suitable for ``dependencies.get_client``."""

    return RuntimeClientProxy(binding)


class RequestRuntimeMiddleware(Generic[ClientT]):
    """Install a lazy binding around the complete lifecycle of HTTP requests."""

    def __init__(
        self,
        app: ASGIApp,
        pool: RuntimePool[ClientT] | PoolProvider[ClientT] | None = None,
        *,
        pool_provider: PoolProvider[ClientT] | None = None,
        acquire_timeout: float | None = None,
        rate_limit_cooldown: float = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
        transient_cooldown: float = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    ) -> None:
        if pool is not None and pool_provider is not None:
            raise ValueError("provide pool or pool_provider, not both")
        source = pool_provider if pool_provider is not None else pool
        if source is None:
            raise ValueError("pool or pool_provider is required")

        self.app = app
        self._pool_provider = _as_pool_provider(source)
        self._acquire_timeout = acquire_timeout
        self._rate_limit_cooldown = rate_limit_cooldown
        self._transient_cooldown = transient_cooldown

    async def __call__(
        self,
        scope: ASGIScope,
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        binding = RequestRuntimeBinding(
            self._pool_provider,
            acquire_timeout=self._acquire_timeout,
            rate_limit_cooldown=self._rate_limit_cooldown,
            transient_cooldown=self._transient_cooldown,
        )
        token: Token[RequestRuntimeBinding[Any] | None] = (
            _current_request_binding.set(binding)
        )
        record_token = start_request(
            method=str(scope.get("method") or ""),
            path=str(scope.get("path") or ""),
        )
        started = time.monotonic()
        status_holder: dict[str, int] = {}

        async def send_wrapper(message: ASGIMessage) -> None:
            if message.get("type") == "http.response.start":
                status = message.get("status")
                if isinstance(status, int):
                    status_holder["status"] = status
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            try:
                await binding.release()
            finally:
                _current_request_binding.reset(token)
                try:
                    finish_request(
                        status=status_holder.get("status"),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                finally:
                    reset_request(record_token)


__all__ = [
    "DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS",
    "DEFAULT_TRANSIENT_COOLDOWN_SECONDS",
    "RequestRuntimeBinding",
    "RequestRuntimeClosed",
    "RequestRuntimeContextMissing",
    "RequestRuntimeError",
    "RequestRuntimeMiddleware",
    "RequestRuntimeNotAcquired",
    "RequestRuntimePoolUnavailable",
    "RuntimeClientProxy",
    "RuntimeRotationReason",
    "get_current_request_binding",
    "get_request_runtime_client",
]
