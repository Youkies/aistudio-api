import asyncio
from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from aistudio_api.api.schemas import ChatRequest, Message
from aistudio_api.api.state import runtime_state
from aistudio_api.application import api_service_openai
from aistudio_api.application.chat_service import normalize_chat_request
from aistudio_api.domain.errors import AuthError, RequestError, UsageLimitExceeded


class _Gate(AbstractAsyncContextManager):
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


def _request(*, stream: bool = False) -> ChatRequest:
    return ChatRequest(
        model="gemma-4-31b-it",
        messages=[Message(role="user", content="hello")],
        stream=stream,
    )


def _install_handler_seams(monkeypatch):
    switch = AsyncMock(return_value=True)
    monkeypatch.setattr(api_service_openai, "require_busy_lock", lambda: _Gate())
    monkeypatch.setattr(
        api_service_openai,
        "ensure_active_account",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(api_service_openai, "try_switch_account", switch)
    monkeypatch.setattr(api_service_openai, "record_rotator_event", lambda _event: None)
    runtime_state.model_stats.clear()
    return switch


@pytest.mark.parametrize(
    "failure",
    [
        AuthError("auth"),
        RequestError(503, "upstream"),
        RuntimeError("local"),
    ],
)
def test_non_rate_failures_do_not_switch_accounts(monkeypatch, failure):
    switch = _install_handler_seams(monkeypatch)

    class Client:
        def __init__(self):
            self.calls = 0

        async def generate_content(self, **_kwargs):
            self.calls += 1
            raise failure

    client = Client()
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api_service_openai.handle_chat(_request(), client))

    assert caught.value.status_code == 500
    assert client.calls == 1
    switch.assert_not_awaited()


def test_upstream_bad_request_is_exposed_as_client_bad_request_without_switch(monkeypatch):
    switch = _install_handler_seams(monkeypatch)

    class Client:
        async def generate_content(self, **_kwargs):
            raise RequestError(400, "upstream")

    with pytest.raises(HTTPException) as caught:
        asyncio.run(api_service_openai.handle_chat(_request(), Client()))

    assert caught.value.status_code == 400
    assert caught.value.detail["type"] == "invalid_request_error"
    switch.assert_not_awaited()


def test_only_rate_limit_uses_the_upstream_account_switch_retry(monkeypatch):
    switch = _install_handler_seams(monkeypatch)

    class Client:
        def __init__(self):
            self.calls = 0

        async def generate_content(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise UsageLimitExceeded("rate")
            return SimpleNamespace(
                text="ok",
                thinking=None,
                usage={},
                function_calls=[],
            )

    client = Client()
    response = asyncio.run(api_service_openai.handle_chat(_request(), client))

    assert response.choices[0].message.content == "ok"
    assert client.calls == 2
    switch.assert_awaited_once_with()


def test_stream_auth_retry_stays_on_the_same_client(monkeypatch):
    switch = _install_handler_seams(monkeypatch)
    runtime_state.busy_lock = _Gate()

    class Client:
        def __init__(self):
            self.calls = 0
            self.cache_clears = 0

        async def stream_generate_content(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise AuthError("auth")
            yield "body", "ok"

        def clear_snapshot_cache(self):
            self.cache_clears += 1

    async def consume():
        client = Client()
        response = await api_service_openai.handle_chat(_request(stream=True), client)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        return client, "".join(chunks)

    try:
        client, body = asyncio.run(consume())
    finally:
        runtime_state.busy_lock = None

    assert client.calls == 2
    assert client.cache_clears == 1
    switch.assert_not_awaited()
    assert "data: [DONE]" in body


def test_tool_results_keep_the_upstream_text_marker_wire_shape():
    normalized = normalize_chat_request(
        [
            Message(role="assistant", content=""),
            Message(
                role="tool",
                tool_call_id="call_1",
                name="lookup",
                content='{"value": 1}',
            ),
        ],
        "gemma-4-31b-it",
    )

    part = normalized["contents"][-1].parts[0]
    assert part.function_response is None
    assert part.text == '<tool_result>\n{"value": 1}\n</tool_result>'
