import asyncio
from typing import Any

import pytest

from aistudio_api.api.request_runtime import (
    RequestRuntimeBinding,
    RequestRuntimeClosed,
    RequestRuntimeContextMissing,
    RequestRuntimeMiddleware,
    RequestRuntimeNotAcquired,
    RequestRuntimePoolUnavailable,
    RuntimeClientProxy,
    RuntimeRotationReason,
    get_current_request_binding,
    get_request_runtime_client,
)
from aistudio_api.application.runtime_pool import (
    RuntimePool,
    RuntimeSlot,
    RuntimeState,
)


class CallBarrier:
    def __init__(self, target: int) -> None:
        self.target = target
        self.entered = 0
        self.all_entered = asyncio.Event()
        self.release = asyncio.Event()
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            self.entered += 1
            if self.entered == self.target:
                self.all_entered.set()
        await self.release.wait()


class FakeClient:
    def __init__(self, name: str) -> None:
        self.name = name
        self.cache_clear_calls = 0
        self.stream_entered = asyncio.Event()
        self.stream_continue = asyncio.Event()
        self.stream_finalized = asyncio.Event()

    async def warmup(self) -> str:
        return self.name

    async def generate_content(
        self,
        value: str = "",
        *,
        barrier: CallBarrier | None = None,
    ) -> str:
        if barrier is not None:
            await barrier.wait()
        return f"{self.name}:{value}"

    async def generate_image(self, value: str) -> str:
        return f"image:{self.name}:{value}"

    async def custom_awaitable(self) -> str:
        return f"custom:{self.name}"

    def clear_snapshot_cache(self) -> None:
        self.cache_clear_calls += 1

    async def stream_generate_content(self):
        self.stream_entered.set()
        try:
            yield ("body", self.name)
            await self.stream_continue.wait()
            yield ("body", "done")
        finally:
            self.stream_finalized.set()

    async def stream_chat(self):
        try:
            yield self.name
        finally:
            self.stream_finalized.set()


def _pool(size: int) -> tuple[RuntimePool[FakeClient], list[RuntimeSlot[FakeClient]]]:
    slots = [
        RuntimeSlot(
            account_id=f"account-{index}",
            generation=f"generation-{index}",
            client=FakeClient(f"client-{index}"),
        )
        for index in range(size)
    ]
    return RuntimePool(slots), slots


async def _empty_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def _scope(path: str = "/v1/chat/completions", scope_type: str = "http"):
    return {
        "type": scope_type,
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


def test_two_concurrent_http_requests_get_different_context_local_slots():
    async def scenario() -> None:
        pool, _ = _pool(2)
        barrier = CallBarrier(2)
        observed: dict[str, tuple[str, tuple[str, str], int]] = {}

        async def app(scope, receive, send) -> None:
            binding = get_current_request_binding()
            proxy = get_request_runtime_client()
            result = await proxy.generate_content(scope["path"], barrier=barrier)
            assert binding.current_key is not None
            observed[scope["path"]] = (result, binding.current_key, id(binding))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = RequestRuntimeMiddleware(app, pool, acquire_timeout=1)

        async def invoke(path: str) -> None:
            async def send(message) -> None:
                return None

            await middleware(_scope(path), _empty_receive, send)

        tasks = [
            asyncio.create_task(invoke("/request-a")),
            asyncio.create_task(invoke("/request-b")),
        ]
        await asyncio.wait_for(barrier.all_entered.wait(), timeout=1)
        assert pool.in_flight == 2
        barrier.release.set()
        await asyncio.gather(*tasks)

        assert pool.in_flight == 0
        assert observed["/request-a"][1] != observed["/request-b"][1]
        assert observed["/request-a"][2] != observed["/request-b"][2]
        with pytest.raises(RequestRuntimeContextMissing):
            get_current_request_binding()
        await pool.shutdown()

    asyncio.run(scenario())


def test_binding_is_lazy_and_pool_provider_is_resolved_on_first_client_use():
    async def scenario() -> None:
        holder: dict[str, RuntimePool[FakeClient] | None] = {"pool": None}
        provider_calls = 0

        def provider() -> RuntimePool[FakeClient] | None:
            nonlocal provider_calls
            provider_calls += 1
            return holder["pool"]

        async def management_app(scope, receive, send) -> None:
            assert not get_current_request_binding().has_lease
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"healthy"})

        middleware = RequestRuntimeMiddleware(
            management_app,
            pool_provider=provider,
        )

        async def send(message) -> None:
            return None

        await middleware(_scope("/health"), _empty_receive, send)
        assert provider_calls == 0

        binding = RequestRuntimeBinding(provider, acquire_timeout=0)
        with pytest.raises(RequestRuntimePoolUnavailable):
            await binding.client()
        await binding.release()

        pool, _ = _pool(1)
        holder["pool"] = pool
        second = RequestRuntimeBinding(provider, acquire_timeout=0)
        assert (await second.client()).name == "client-0"
        await second.release()
        assert pool.in_flight == 0
        await pool.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("reason", "expected_state"),
    [
        (RuntimeRotationReason.RATE_LIMITED, RuntimeState.HEALTHY),
        (RuntimeRotationReason.AUTH, RuntimeState.FAILED),
        (RuntimeRotationReason.TRANSIENT, RuntimeState.HEALTHY),
    ],
)
def test_rotate_excludes_old_slot_and_applies_reason_state(reason, expected_state):
    async def scenario() -> None:
        pool, slots = _pool(2)
        binding = RequestRuntimeBinding(
            pool,
            acquire_timeout=0,
            rate_limit_cooldown=1,
            transient_cooldown=1,
        )
        proxy = RuntimeClientProxy(binding)

        first_result = await proxy.generate_content("first")
        first_key = binding.current_key
        assert first_key == slots[0].key
        assert first_result == "client-0:first"
        proxy.clear_snapshot_cache()
        assert slots[0].client.cache_clear_calls == 1
        assert slots[1].client.cache_clear_calls == 0

        await binding.rotate(reason)
        assert binding.current_key is None
        assert first_key in binding.exclude_keys
        assert slots[0].state is expected_state
        if reason is not RuntimeRotationReason.AUTH:
            assert slots[0].consecutive_failures == 1
            assert slots[0].available_at > 0

        second_result = await proxy.generate_content("second")
        assert second_result == "client-1:second"
        assert binding.current_key == slots[1].key
        assert await proxy.generate_image("prompt") == "image:client-1:prompt"
        assert await proxy.custom_awaitable() == "custom:client-1"
        proxy.clear_snapshot_cache()
        assert slots[1].client.cache_clear_calls == 1

        await binding.release()
        assert pool.in_flight == 0
        with pytest.raises(RequestRuntimeClosed):
            await proxy.warmup()
        await pool.shutdown()

    asyncio.run(scenario())


def test_clear_snapshot_cache_requires_and_targets_current_client():
    async def scenario() -> None:
        pool, slots = _pool(1)
        binding = RequestRuntimeBinding(pool, acquire_timeout=0)
        proxy = RuntimeClientProxy(binding)

        with pytest.raises(RequestRuntimeNotAcquired):
            proxy.clear_snapshot_cache()
        await proxy.warmup()
        proxy.clear_snapshot_cache()
        assert slots[0].client.cache_clear_calls == 1

        await binding.release()
        await pool.shutdown()

    asyncio.run(scenario())


def test_record_success_recovers_current_slot_and_is_safe_without_a_lease():
    async def scenario() -> None:
        pool, slots = _pool(1)
        binding = RequestRuntimeBinding(pool, acquire_timeout=0)

        # A management/no-client success path is deliberately a no-op.
        await binding.record_success()
        assert pool.in_flight == 0

        await binding.client()
        await pool.cooldown(*slots[0].key, 60)
        assert slots[0].consecutive_failures == 1
        assert slots[0].available_at > 0

        await binding.record_success()
        assert slots[0].state is RuntimeState.HEALTHY
        assert slots[0].consecutive_failures == 0
        assert slots[0].available_at == 0

        await binding.release()
        await binding.record_success()
        assert pool.in_flight == 0
        await pool.shutdown()

    asyncio.run(scenario())


def test_streaming_lease_lives_through_final_send_then_releases():
    async def scenario() -> None:
        pool, slots = _pool(1)
        client = slots[0].client
        client.stream_continue.set()
        in_flight_during_send: list[int] = []
        bodies: list[bytes] = []

        async def app(scope, receive, send) -> None:
            proxy = get_request_runtime_client()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            async for _, text in proxy.stream_generate_content():
                await send(
                    {
                        "type": "http.response.body",
                        "body": text.encode(),
                        "more_body": True,
                    }
                )
            await send(
                {"type": "http.response.body", "body": b"", "more_body": False}
            )

        async def send(message) -> None:
            if message["type"] == "http.response.body":
                in_flight_during_send.append(pool.in_flight)
                bodies.append(message["body"])

        middleware = RequestRuntimeMiddleware(app, pool, acquire_timeout=0)
        await middleware(_scope(), _empty_receive, send)

        assert bodies == [b"client-0", b"done", b""]
        assert in_flight_during_send == [1, 1, 1]
        assert client.stream_finalized.is_set()
        assert pool.in_flight == 0
        await pool.shutdown()

    asyncio.run(scenario())


def test_cancelled_stream_closes_generator_and_cannot_strand_lease():
    async def scenario() -> None:
        pool, slots = _pool(1)
        client = slots[0].client
        first_body_sent = asyncio.Event()

        async def app(scope, receive, send) -> None:
            proxy = get_request_runtime_client()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            async for _, text in proxy.stream_generate_content():
                await send(
                    {
                        "type": "http.response.body",
                        "body": text.encode(),
                        "more_body": True,
                    }
                )

        async def send(message) -> None:
            if message["type"] == "http.response.body":
                first_body_sent.set()

        middleware = RequestRuntimeMiddleware(app, pool, acquire_timeout=0)
        task = asyncio.create_task(middleware(_scope(), _empty_receive, send))
        await asyncio.wait_for(client.stream_entered.wait(), timeout=1)
        await asyncio.wait_for(first_body_sent.wait(), timeout=1)
        assert pool.in_flight == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert client.stream_finalized.is_set()
        assert pool.in_flight == 0
        replacement = await pool.acquire(timeout=0)
        await replacement.release()
        await pool.shutdown()

    asyncio.run(scenario())


def test_exception_and_nested_middleware_restore_context_without_leaks():
    async def scenario() -> None:
        outer_pool, outer_slots = _pool(1)
        inner_pool, inner_slots = _pool(1)
        seen: dict[str, Any] = {}

        async def terminal(scope, receive, send) -> None:
            inner_binding = get_current_request_binding()
            seen["inner_binding"] = inner_binding
            seen["inner_client"] = await get_request_runtime_client().warmup()
            raise LookupError("stream failed")

        inner = RequestRuntimeMiddleware(terminal, inner_pool, acquire_timeout=0)

        async def outer_app(scope, receive, send) -> None:
            outer_binding = get_current_request_binding()
            seen["outer_binding"] = outer_binding
            seen["outer_client"] = await get_request_runtime_client().warmup()
            try:
                await inner(scope, receive, send)
            finally:
                seen["outer_restored"] = (
                    get_current_request_binding() is outer_binding
                )

        outer = RequestRuntimeMiddleware(outer_app, outer_pool, acquire_timeout=0)

        async def send(message) -> None:
            return None

        with pytest.raises(LookupError, match="stream failed"):
            await outer(_scope(), _empty_receive, send)

        assert seen["outer_binding"] is not seen["inner_binding"]
        assert seen["outer_client"] == outer_slots[0].client.name
        assert seen["inner_client"] == inner_slots[0].client.name
        assert seen["outer_restored"] is True
        assert outer_pool.in_flight == 0
        assert inner_pool.in_flight == 0
        with pytest.raises(RequestRuntimeContextMissing):
            get_current_request_binding()

        await outer_pool.shutdown()
        await inner_pool.shutdown()

    asyncio.run(scenario())


def test_non_http_scope_is_never_bound():
    async def scenario() -> None:
        pool, _ = _pool(1)
        observed = False

        async def app(scope, receive, send) -> None:
            nonlocal observed
            with pytest.raises(RequestRuntimeContextMissing):
                get_current_request_binding()
            observed = True

        middleware = RequestRuntimeMiddleware(app, pool)

        async def receive() -> dict[str, Any]:
            return {"type": "websocket.disconnect"}

        async def send(message) -> None:
            return None

        await middleware(_scope("/ws", "websocket"), receive, send)
        assert observed
        assert pool.in_flight == 0
        await pool.shutdown()

    asyncio.run(scenario())
