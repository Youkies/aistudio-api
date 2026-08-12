import asyncio
from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from aistudio_api.api.schemas import (
    AnthropicMessageRequest,
    ChatRequest,
    GeminiGenerateContentRequest,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application import api_service_anthropic, api_service_gemini, api_service_openai
from aistudio_api.application.chat_service import (
    normalize_anthropic_request,
    normalize_gemini_request,
    normalize_openai_tools,
)
from aistudio_api.infrastructure.gateway.model_routing import resolve_model_route
from aistudio_api.infrastructure.gateway.wire_codec import TOOLS_TEMPLATES


BASE = "gemini-3.5-flash"
SEARCH = f"{BASE}-search"


class _Gate(AbstractAsyncContextManager):
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


def _message_request(model: str, **overrides) -> ChatRequest:
    return ChatRequest.model_validate(
        {"model": model, "messages": [{"role": "user", "content": "hello"}], **overrides}
    )


def _gemini_request(**overrides) -> GeminiGenerateContentRequest:
    return GeminiGenerateContentRequest.model_validate(
        {"contents": [{"role": "user", "parts": [{"text": "hello"}]}], **overrides}
    )


def _anthropic_request(model: str, **overrides) -> AnthropicMessageRequest:
    return AnthropicMessageRequest.model_validate(
        {
            "model": model,
            "messages": [{"role": "user", "content": "hello"}],
            **overrides,
        }
    )


def test_openai_search_alias_injects_search_and_merges_function_tool():
    req = _message_request(
        SEARCH,
        tools=[
            {
                "type": "function",
                "function": {"name": "lookup", "parameters": {"type": "object"}},
            }
        ],
    )

    wire = normalize_openai_tools(req.tools, req.tool_choice, route=resolve_model_route(req.model))

    assert wire[0][1][0][0] == "lookup"
    assert wire[1] == TOOLS_TEMPLATES["google_search"]


def test_openai_search_alias_merges_code_execution_tool():
    req = _message_request(SEARCH, tools=[{"type": "code_execution"}])

    wire = normalize_openai_tools(req.tools, route=resolve_model_route(req.model))

    assert wire == [TOOLS_TEMPLATES["google_search"], TOOLS_TEMPLATES["code_execution"]]


@pytest.mark.parametrize(
    ("model", "overrides"),
    [
        (BASE, {"google_search": True}),
        (BASE, {"image_search": True}),
        (SEARCH, {"google_search": False}),
        (SEARCH, {"image_search": False}),
        (BASE, {"tools": [{"type": "web_search_preview"}]}),
        (SEARCH, {"tools": [{"type": "web_search_preview"}]}),
        (SEARCH, {"tools": []}),
        (SEARCH, {"tool_choice": "none"}),
        (BASE, {"tools": [{"type": "url_context"}]}),
    ],
)
def test_openai_network_and_search_conflicts_fail_closed(model, overrides):
    req = _message_request(model, **overrides)

    if {"google_search", "image_search"} & req.model_fields_set:
        with pytest.raises(HTTPException) as caught:
            asyncio.run(api_service_openai.handle_chat(req, object()))
        assert caught.value.status_code == 400
    else:
        with pytest.raises(ValueError):
            normalize_openai_tools(req.tools, req.tool_choice, route=resolve_model_route(req.model))


def test_gemini_search_alias_routes_upstream_and_merges_code_and_function_tools():
    req = _gemini_request(
        tools=[
            {"codeExecution": {}},
            {"functionDeclarations": [{"name": "lookup", "parameters": {"type": "object"}}]},
        ]
    )

    normalized = normalize_gemini_request(req, f"models/{SEARCH}")

    assert normalized["model"] == f"models/{BASE}"
    assert normalized["client_model"] == SEARCH
    assert normalized["public_model"] == SEARCH
    assert TOOLS_TEMPLATES["code_execution"] in normalized["tools"]
    assert TOOLS_TEMPLATES["google_search"] in normalized["tools"]
    assert any(tool and len(tool) > 1 and tool[1] for tool in normalized["tools"])


@pytest.mark.parametrize(
    ("model", "tools"),
    [
        (BASE, [{"googleSearch": {}}]),
        (SEARCH, [{"googleSearch": {}}]),
        (SEARCH, []),
        (BASE, [{"googleMaps": {}}]),
        (BASE, [{"urlContext": {}}]),
    ],
)
def test_gemini_network_and_search_conflicts_fail_closed(model, tools):
    with pytest.raises(ValueError):
        normalize_gemini_request(_gemini_request(tools=tools), model)


def test_anthropic_search_alias_routes_upstream_and_merges_function_tool():
    normalized = normalize_anthropic_request(
        _anthropic_request(
            SEARCH,
            tools=[{"name": "lookup", "input_schema": {"type": "object"}}],
        )
    )

    assert normalized["model"] == BASE
    assert normalized["client_model"] == SEARCH
    assert normalized["public_model"] == SEARCH
    assert normalized["tools"][0][1][0][0] == "lookup"
    assert normalized["tools"][1] == TOOLS_TEMPLATES["google_search"]


@pytest.mark.parametrize(
    ("model", "overrides"),
    [
        (BASE, {"tools": [{"type": "web_search_20250305", "name": "web_search"}]}),
        (SEARCH, {"tools": [{"type": "web_search_20250305", "name": "web_search"}]}),
        (SEARCH, {"tools": []}),
        (SEARCH, {"tool_choice": {"type": "none"}}),
        (BASE, {"tools": [{"type": "url_context", "name": "url_context"}]}),
    ],
)
def test_anthropic_network_and_search_conflicts_fail_closed(model, overrides):
    with pytest.raises(ValueError):
        normalize_anthropic_request(_anthropic_request(model, **overrides))


def test_openai_image_search_model_rejects_function_tools():
    req = _message_request(
        "gemini-3-pro-image-search",
        tools=[
            {
                "type": "function",
                "function": {"name": "lookup", "parameters": {"type": "object"}},
            }
        ],
    )

    with pytest.raises(ValueError, match="not supported for image model"):
        normalize_openai_tools(req.tools, route=resolve_model_route(req.model))


def test_gemini_image_search_model_rejects_code_execution():
    with pytest.raises(ValueError, match="not supported for image model"):
        normalize_gemini_request(
            _gemini_request(tools=[{"codeExecution": {}}]),
            "gemini-3-pro-image-search",
        )


def test_gemini_image_tool_conflict_is_http_400_before_runtime(monkeypatch):
    monkeypatch.setattr(
        api_service_gemini,
        "require_busy_lock",
        lambda: pytest.fail("runtime must not be acquired for an invalid request"),
    )

    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            api_service_gemini.handle_gemini_generate_content(
                "gemini-3-pro-image-search",
                _gemini_request(tools=[{"codeExecution": {}}]),
                object(),
                stream=True,
            )
        )

    assert caught.value.status_code == 400


def test_anthropic_image_search_model_rejects_function_tools():
    with pytest.raises(ValueError, match="not supported for image model"):
        normalize_anthropic_request(
            _anthropic_request(
                "gemini-3-pro-image-search",
                tools=[{"name": "lookup", "input_schema": {"type": "object"}}],
            )
        )


def test_openai_stream_conflict_is_http_400_before_runtime_or_streaming(monkeypatch):
    monkeypatch.setattr(
        api_service_openai,
        "require_busy_lock",
        lambda: pytest.fail("runtime must not be acquired for an invalid request"),
    )

    with pytest.raises(HTTPException) as caught:
        asyncio.run(api_service_openai.handle_chat(_message_request(SEARCH, stream=True, tools=[]), object()))

    assert caught.value.status_code == 400


def test_gemini_stream_conflict_is_http_400_before_runtime_or_streaming(monkeypatch):
    monkeypatch.setattr(
        api_service_gemini,
        "require_busy_lock",
        lambda: pytest.fail("runtime must not be acquired for an invalid request"),
    )

    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            api_service_gemini.handle_gemini_generate_content(
                SEARCH,
                _gemini_request(tools=[]),
                object(),
                stream=True,
            )
        )

    assert caught.value.status_code == 400


@pytest.mark.parametrize("flag", ["google_search", "image_search"])
def test_image_search_alias_rejects_even_explicit_false_flag_before_runtime(monkeypatch, flag):
    monkeypatch.setattr(
        api_service_openai,
        "require_busy_lock",
        lambda: pytest.fail("runtime must not be acquired for an invalid request"),
    )
    req = api_service_openai.ImageRequest.model_validate(
        {
            "model": "gemini-3.1-flash-image-search",
            "prompt": "hello",
            flag: False,
        }
    )

    with pytest.raises(HTTPException) as caught:
        asyncio.run(api_service_openai.handle_image_generation(req, object()))

    assert caught.value.status_code == 400


def test_openai_client_receives_public_alias_and_response_keeps_public_model(monkeypatch):
    monkeypatch.setattr(api_service_openai, "require_busy_lock", lambda: _Gate())

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(api_service_openai, "ensure_active_account", _noop)
    monkeypatch.setattr(api_service_openai, "record_rotator_event", lambda _event: None)
    runtime_state.model_stats.clear()

    class Client:
        calls = []

        async def generate_content(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(text="ok", thinking="", usage={}, function_calls=[])

    client = Client()
    response = asyncio.run(api_service_openai.handle_chat(_message_request(SEARCH), client))

    assert client.calls[0]["model"] == SEARCH
    assert response.model == SEARCH
    assert SEARCH in runtime_state.model_stats


def test_openai_image_fallback_keeps_effective_public_and_client_model(tmp_path):
    from aistudio_api.api.schemas import Message, MessageContent
    from aistudio_api.application.chat_service import normalize_chat_request

    request = [
        Message(
            role="user",
            content=[
                MessageContent(type="text", text="describe"),
                MessageContent(
                    type="image_url",
                    image_url={"url": f"data:image/png;base64,bm90LWEtcmVhbC1pbWFnZQ=="},
                ),
            ],
        )
    ]

    normalized = normalize_chat_request(request, "gpt-4o", tmp_dir=str(tmp_path))

    assert normalized["model"] == "gemini-3.1-flash-image"
    assert normalized["public_model"] == "gemini-3.1-flash-image"
    assert normalized["client_model"] == "gemini-3.1-flash-image"


def test_gemini_client_receives_public_alias_and_stats_keep_public_model(monkeypatch):
    monkeypatch.setattr(api_service_gemini, "require_busy_lock", lambda: _Gate())

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(api_service_gemini, "ensure_active_account", _noop)
    monkeypatch.setattr(api_service_gemini, "record_rotator_event", lambda _event: None)
    runtime_state.model_stats.clear()

    class Client:
        calls = []

        async def generate_content(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                text="ok",
                thinking="",
                usage={},
                function_calls=[],
                function_responses=[],
                images=[],
                reasoning_images=[],
            )

    client = Client()
    asyncio.run(
        api_service_gemini.handle_gemini_generate_content(
            SEARCH,
            _gemini_request(),
            client,
            stream=False,
        )
    )

    assert client.calls[0]["model"] == SEARCH
    assert SEARCH in runtime_state.model_stats


def test_anthropic_client_response_and_stats_keep_public_alias(monkeypatch):
    monkeypatch.setattr(api_service_anthropic, "require_busy_lock", lambda: _Gate())

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(api_service_anthropic, "ensure_active_account", _noop)
    monkeypatch.setattr(api_service_anthropic, "record_rotator_event", lambda _event: None)
    runtime_state.model_stats.clear()

    class Client:
        calls = []

        async def generate_content(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                text="ok",
                thinking="",
                usage={},
                function_calls=[],
                candidates=[],
            )

    client = Client()
    response = asyncio.run(
        api_service_anthropic.handle_anthropic_messages(
            _anthropic_request(SEARCH),
            client,
        )
    )

    assert client.calls[0]["model"] == SEARCH
    assert response.model == SEARCH
    assert SEARCH in runtime_state.model_stats
