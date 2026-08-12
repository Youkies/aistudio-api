import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.image_capabilities import (
    IMAGE_MODEL_CAPABILITIES,
    get_image_capabilities,
    normalize_gemini_image_options,
    normalize_image_config,
    resolve_openai_image_size,
)
from aistudio_api.infrastructure.gateway.request_rewriter import TOOLS_TEMPLATES


FLASH_MODEL = "gemini-3.1-flash-image"
PRO_MODEL = "gemini-3-pro-image"


def test_flash_capability_matrix_is_complete_and_exact():
    capabilities = IMAGE_MODEL_CAPABILITIES[FLASH_MODEL]

    assert capabilities.aspect_ratios == {
        "1:1",
        "1:4",
        "1:8",
        "2:3",
        "3:2",
        "3:4",
        "4:1",
        "4:3",
        "4:5",
        "5:4",
        "8:1",
        "9:16",
        "16:9",
        "21:9",
    }
    assert capabilities.resolution_tiers == {"512", "1K", "2K", "4K"}
    assert len(capabilities.pixels) == 14 * 4
    assert capabilities.pixels[("1:8", "512")] == "192x1536"
    assert capabilities.pixels[("21:9", "512")] == "784x336"
    assert capabilities.pixels[("8:1", "4K")] == "12288x1536"
    assert capabilities.pixels[("21:9", "2K")] == "3168x1344"
    assert capabilities.supports_google_search is True
    assert capabilities.supports_image_search is True


def test_pro_capability_matrix_is_complete_and_exact():
    capabilities = IMAGE_MODEL_CAPABILITIES[PRO_MODEL]

    assert capabilities.aspect_ratios == {
        "1:1",
        "2:3",
        "3:2",
        "3:4",
        "4:3",
        "4:5",
        "5:4",
        "9:16",
        "16:9",
        "21:9",
    }
    assert capabilities.resolution_tiers == {"1K", "2K", "4K"}
    assert len(capabilities.pixels) == 10 * 3
    assert capabilities.pixels[("2:3", "1K")] == "848x1264"
    assert capabilities.pixels[("16:9", "4K")] == "5504x3072"
    assert capabilities.supports_google_search is True
    assert capabilities.supports_image_search is False


@pytest.mark.parametrize("model", [FLASH_MODEL, PRO_MODEL])
def test_every_published_pixel_size_round_trips_to_its_exact_wire_pair(model):
    capabilities = IMAGE_MODEL_CAPABILITIES[model]

    for resolution, pixels in capabilities.pixels.items():
        assert resolve_openai_image_size(model, pixels) == list(resolution)


@pytest.mark.parametrize(
    ("model", "pixels", "expected"),
    [
        (FLASH_MODEL, "256x1024", ["1:4", "512"]),
        (FLASH_MODEL, "768x6144", ["1:8", "2K"]),
        (FLASH_MODEL, "6336x2688", ["21:9", "4K"]),
        (PRO_MODEL, "848x1264", ["2:3", "1K"]),
        (PRO_MODEL, "2752x1536", ["16:9", "2K"]),
        ("models/gemini-3-pro-image", "4096x4096", ["1:1", "4K"]),
    ],
)
def test_openai_official_pixel_sizes_map_exactly(model, pixels, expected):
    assert resolve_openai_image_size(model, pixels) == expected


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ("1792x1024", ["16:9", "1K"]),
        ("1024x1792", ["9:16", "1K"]),
        ("1365x1024", ["4:3", "1K"]),
        ("1024x1365", ["3:4", "1K"]),
        ("1536x1024", ["3:2", "1K"]),
        ("1024x1536", ["2:3", "1K"]),
    ],
)
def test_openai_legacy_sizes_remain_explicit_aliases(size, expected):
    assert resolve_openai_image_size(FLASH_MODEL, size) == expected
    assert resolve_openai_image_size(PRO_MODEL, size) == expected


def test_flash_documented_21_9_512_spelling_maps_to_runtime_selector():
    assert resolve_openai_image_size(FLASH_MODEL, "792x168") == ["21:9", "512"]
    assert resolve_openai_image_size(FLASH_MODEL, "784x336") == ["21:9", "512"]
    assert resolve_openai_image_size(PRO_MODEL, "792x168") is None


def test_openai_size_resolution_never_uses_nearest_match():
    assert resolve_openai_image_size(FLASH_MODEL, "1375x768") is None
    assert resolve_openai_image_size(PRO_MODEL, "1375x768") is None
    assert resolve_openai_image_size(PRO_MODEL, "512x512") is None
    assert resolve_openai_image_size("unknown-image-model", "1024x1024") is None


def test_client_size_resolution_is_model_aware():
    assert AIStudioClient.resolve_image_size("512x512", model=FLASH_MODEL) == ["1:1", "512"]
    assert AIStudioClient.resolve_image_size("512x512", model=PRO_MODEL) is None


def test_client_rejects_pro_image_search_before_capture():
    client = AIStudioClient.__new__(AIStudioClient)

    with pytest.raises(ValueError, match="Image Search"):
        asyncio.run(
            client.generate_image(
                "hello",
                model=PRO_MODEL,
                size="1376x768",
                image_search=True,
            )
        )


def test_get_capabilities_accepts_models_prefix_but_not_unknown_model():
    assert get_image_capabilities("models/gemini-3-pro-image") is IMAGE_MODEL_CAPABILITIES[PRO_MODEL]
    assert get_image_capabilities(f"models/{PRO_MODEL}-search") is IMAGE_MODEL_CAPABILITIES[PRO_MODEL]
    assert get_image_capabilities("gemini-3-pro-image-preview") is None


def test_search_alias_size_resolution_uses_upstream_capabilities():
    assert resolve_openai_image_size(f"{FLASH_MODEL}-search", "512x512") == ["1:1", "512"]
    assert resolve_openai_image_size(f"{PRO_MODEL}-search", "512x512") is None


@pytest.mark.parametrize("tier", ["1k", "1K", " 1k "])
def test_gemini_image_config_normalizes_resolution_tier_case(tier):
    assert normalize_image_config(
        PRO_MODEL,
        {"aspectRatio": "16:9", "imageSize": tier},
    ) == ["16:9", "1K"]


def test_gemini_image_config_accepts_partial_valid_options():
    assert normalize_image_config(PRO_MODEL, {"aspectRatio": "4:3"}) == ["4:3", None]
    assert normalize_image_config(PRO_MODEL, {"imageSize": "2K"}) == [None, "2K"]
    assert normalize_image_config(PRO_MODEL, {}) is None


@pytest.mark.parametrize(
    ("model", "config", "message"),
    [
        (PRO_MODEL, {"aspectRatio": "1:4", "imageSize": "1K"}, "aspect ratio"),
        (PRO_MODEL, {"aspectRatio": "1:1", "imageSize": "512"}, "resolution"),
        (FLASH_MODEL, {"aspectRatio": "1:1", "imageSize": "8K"}, "imageSize"),
        ("unknown-image-model", {"aspectRatio": "1:1"}, "image model"),
    ],
)
def test_gemini_image_config_rejects_unsupported_model_ratio_or_tier(model, config, message):
    with pytest.raises(ValueError, match=message):
        normalize_image_config(model, config)


def test_gemini_response_format_accepts_exact_image_object():
    assert normalize_gemini_image_options(
        PRO_MODEL,
        response_format={"image": {"aspectRatio": "21:9", "imageSize": "4k"}},
    ) == ["21:9", "4K"]


def test_gemini_response_format_flows_from_public_schema_to_wire_override():
    request = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "generationConfig": {
                "responseFormat": {
                    "image": {"aspectRatio": "16:9", "imageSize": "2k"},
                }
            },
        }
    )

    normalized = normalize_gemini_request(request, f"models/{PRO_MODEL}")

    assert normalized["generation_config_overrides"]["output_resolution"] == ["16:9", "2K"]


def test_gemini_image_config_and_response_format_can_agree():
    assert normalize_gemini_image_options(
        PRO_MODEL,
        image_config={"aspectRatio": "1:1", "imageSize": "2K"},
        response_format={"image": {"aspectRatio": "1:1", "imageSize": "2k"}},
    ) == ["1:1", "2K"]


def test_gemini_image_config_and_response_format_cannot_conflict():
    with pytest.raises(ValueError, match="conflict"):
        normalize_gemini_image_options(
            PRO_MODEL,
            image_config={"aspectRatio": "1:1", "imageSize": "1K"},
            response_format={"image": {"aspectRatio": "16:9", "imageSize": "1K"}},
        )


@pytest.mark.parametrize(
    "response_format",
    [
        [],
        {},
        {"text": {}},
        {"image": {}, "text": {}},
        {"image": []},
        {"image": {"aspect_ratio": "1:1"}},
        {"image": {"aspectRatio": "1:1", "unknown": True}},
    ],
)
def test_gemini_response_format_rejects_unknown_shapes_and_fields(response_format):
    with pytest.raises(ValueError, match="responseFormat"):
        normalize_gemini_image_options(PRO_MODEL, response_format=response_format)


def _direct_client(monkeypatch, *, image: bool):
    from aistudio_api.infrastructure.gateway import client as client_module

    client = AIStudioClient.__new__(AIStudioClient)
    client.capture_request = AsyncMock(return_value=SimpleNamespace(body="captured"))
    client._replay_service = SimpleNamespace(replay=AsyncMock(return_value=(200, b"{}")))
    client._dump_raw_exchange = Mock()
    rewrite = Mock(return_value="modified")
    monkeypatch.setattr(client_module, "modify_body", rewrite)
    output = SimpleNamespace(images=[], model=None) if image else SimpleNamespace(model=None)
    parser_name = "parse_image_output" if image else "parse_text_output"
    monkeypatch.setattr(client_module, parser_name, Mock(return_value=output))
    return client, rewrite, output


@pytest.mark.parametrize(
    ("base_model", "size"),
    [(FLASH_MODEL, "512x512"), (PRO_MODEL, "1376x768")],
)
def test_direct_generate_image_search_alias_captures_and_rewrites_upstream_only(
    monkeypatch,
    base_model,
    size,
):
    client, rewrite, output = _direct_client(monkeypatch, image=True)

    asyncio.run(
        client.generate_image(
            "hello",
            model=f"{base_model}-search",
            size=size,
        )
    )

    assert client.capture_request.await_args.kwargs["model"] == base_model
    assert rewrite.call_args.kwargs["model"] == f"{base_model}-search"
    assert rewrite.call_args.kwargs["tools"] == [TOOLS_TEMPLATES["google_search"]]
    assert output.model == f"{base_model}-search"


def test_direct_generate_image_base_does_not_inherit_search_defaults(monkeypatch):
    client, rewrite, output = _direct_client(monkeypatch, image=True)

    asyncio.run(
        client.generate_image(
            "hello",
            model=FLASH_MODEL,
            size="512x512",
        )
    )

    assert client.capture_request.await_args.kwargs["model"] == FLASH_MODEL
    assert rewrite.call_args.kwargs["model"] == FLASH_MODEL
    assert rewrite.call_args.kwargs["tools"] is None
    assert output.model == FLASH_MODEL


def test_direct_generate_image_base_rejects_explicit_search_before_capture(monkeypatch):
    client, _rewrite, _output = _direct_client(monkeypatch, image=True)

    with pytest.raises(ValueError, match="-search"):
        asyncio.run(
            client.generate_image(
                "hello",
                model=FLASH_MODEL,
                google_search=True,
            )
        )

    client.capture_request.assert_not_awaited()


def test_direct_generate_content_search_alias_merges_and_deduplicates_tools(monkeypatch):
    client, rewrite, output = _direct_client(monkeypatch, image=False)

    asyncio.run(
        client.generate_content(
            model="gemini-2.5-pro-search",
            capture_prompt="hello",
            tools=[TOOLS_TEMPLATES["code_execution"], TOOLS_TEMPLATES["google_search"]],
        )
    )

    assert client.capture_request.await_args.kwargs["model"] == "gemini-2.5-pro"
    assert rewrite.call_args.kwargs["model"] == "gemini-2.5-pro-search"
    assert rewrite.call_args.kwargs["tools"] == [
        TOOLS_TEMPLATES["code_execution"],
        TOOLS_TEMPLATES["google_search"],
    ]
    assert output.model == "gemini-2.5-pro-search"


def test_direct_generate_content_search_alias_final_wire_uses_upstream_model(monkeypatch):
    from aistudio_api.infrastructure.gateway import client as client_module

    client = AIStudioClient.__new__(AIStudioClient)
    client.capture_request = AsyncMock(
        return_value=SimpleNamespace(
            body='["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
        )
    )
    client._replay_service = SimpleNamespace(
        replay=AsyncMock(return_value=(200, b"{}"))
    )
    client._dump_raw_exchange = Mock()
    monkeypatch.setattr(
        client_module,
        "parse_text_output",
        Mock(return_value=SimpleNamespace(model=None)),
    )

    asyncio.run(
        client.generate_content(
            model="gemini-2.5-pro-search",
            capture_prompt="hello",
        )
    )

    final_body = client._replay_service.replay.await_args.kwargs["body"]
    decoded = __import__("json").loads(final_body)
    assert decoded[0] == "models/gemini-2.5-pro"
    assert decoded[6] == [TOOLS_TEMPLATES["google_search"]]
    assert "-search" not in final_body


def test_direct_generate_content_base_rejects_search_wire_before_capture(monkeypatch):
    client, _rewrite, _output = _direct_client(monkeypatch, image=False)

    with pytest.raises(ValueError, match="base model"):
        asyncio.run(
            client.generate_content(
                model="gemini-2.5-pro",
                capture_prompt="hello",
                tools=[TOOLS_TEMPLATES["google_search"]],
            )
        )

    client.capture_request.assert_not_awaited()


@pytest.mark.parametrize("network_tool", [TOOLS_TEMPLATES["google_maps"], TOOLS_TEMPLATES["url_context"]])
def test_direct_generate_content_base_rejects_all_network_wires_before_capture(monkeypatch, network_tool):
    client, _rewrite, _output = _direct_client(monkeypatch, image=False)

    with pytest.raises(ValueError, match="Network tools"):
        asyncio.run(
            client.generate_content(
                model="gemini-2.5-pro",
                capture_prompt="hello",
                tools=[network_tool],
            )
        )

    client.capture_request.assert_not_awaited()


@pytest.mark.parametrize("network_tool", [TOOLS_TEMPLATES["google_maps"], TOOLS_TEMPLATES["url_context"]])
def test_direct_generate_content_search_alias_rejects_non_search_network_wires(monkeypatch, network_tool):
    client, _rewrite, _output = _direct_client(monkeypatch, image=False)

    with pytest.raises(ValueError, match="Conflicting network tools"):
        asyncio.run(
            client.generate_content(
                model="gemini-2.5-pro-search",
                capture_prompt="hello",
                tools=[network_tool],
            )
        )

    client.capture_request.assert_not_awaited()


def test_direct_image_search_alias_rejects_non_network_tools(monkeypatch):
    client, _rewrite, _output = _direct_client(monkeypatch, image=False)

    with pytest.raises(ValueError, match="not supported for image model"):
        asyncio.run(
            client.generate_content(
                model=f"{PRO_MODEL}-search",
                capture_prompt="hello",
                tools=[TOOLS_TEMPLATES["code_execution"]],
            )
        )

    client.capture_request.assert_not_awaited()


def test_direct_chat_search_alias_rejects_duplicate_legacy_flag():
    client = AIStudioClient.__new__(AIStudioClient)

    with pytest.raises(ValueError, match="do not also pass google_search"):
        asyncio.run(
            client.chat(
                "hello",
                model="gemini-2.5-pro-search",
                google_search=True,
            )
        )


def test_direct_chat_search_alias_rejects_explicit_false_legacy_flag():
    client = AIStudioClient.__new__(AIStudioClient)

    with pytest.raises(ValueError, match="do not also pass google_search"):
        asyncio.run(
            client.chat(
                "hello",
                model="gemini-2.5-pro-search",
                google_search=False,
            )
        )


def test_direct_generate_image_search_alias_rejects_duplicate_legacy_flag(monkeypatch):
    client, _rewrite, _output = _direct_client(monkeypatch, image=True)

    with pytest.raises(ValueError, match="legacy search flags"):
        asyncio.run(
            client.generate_image(
                "hello",
                model=f"{FLASH_MODEL}-search",
                google_search=True,
            )
        )

    client.capture_request.assert_not_awaited()


def test_direct_generate_image_search_alias_rejects_explicit_false_legacy_flag(monkeypatch):
    client, _rewrite, _output = _direct_client(monkeypatch, image=True)

    with pytest.raises(ValueError, match="legacy search flags"):
        asyncio.run(
            client.generate_image(
                "hello",
                model=f"{FLASH_MODEL}-search",
                google_search=False,
            )
        )

    client.capture_request.assert_not_awaited()


def test_direct_generate_image_search_alias_rejects_disabled_default_tools(monkeypatch):
    client, _rewrite, _output = _direct_client(monkeypatch, image=True)

    with pytest.raises(ValueError, match="use_default_tools=False"):
        asyncio.run(
            client.generate_image(
                "hello",
                model=f"{FLASH_MODEL}-search",
                use_default_tools=False,
            )
        )

    client.capture_request.assert_not_awaited()


@pytest.mark.parametrize("method", ["generate_content", "stream_generate_content"])
def test_direct_search_alias_rejects_explicit_empty_tools(monkeypatch, method):
    client, _rewrite, _output = _direct_client(monkeypatch, image=False)

    kwargs = {
        "model": "gemini-2.5-pro-search",
        "capture_prompt": "hello",
        "tools": [],
    }

    async def invoke():
        result = getattr(client, method)(**kwargs)
        if method == "stream_generate_content":
            return [event async for event in result]
        return await result

    with pytest.raises(ValueError, match="Explicit empty tools"):
        asyncio.run(invoke())

    client.capture_request.assert_not_awaited()


@pytest.mark.parametrize("method", ["chat", "stream_chat"])
def test_direct_search_alias_wrappers_preserve_explicit_empty_tools(monkeypatch, method):
    client, _rewrite, _output = _direct_client(monkeypatch, image=False)

    async def invoke():
        if method == "stream_chat":
            result = client.stream_chat(
                prompt="hello",
                model="gemini-2.5-pro-search",
                tools=[],
            )
            return [event async for event in result]
        return await client.chat(
            "hello",
            model="gemini-2.5-pro-search",
            tools=[],
        )

    with pytest.raises(ValueError, match="Explicit empty tools"):
        asyncio.run(invoke())

    client.capture_request.assert_not_awaited()


def test_direct_stream_search_alias_captures_and_streams_upstream_only(monkeypatch):
    client, _rewrite, _output = _direct_client(monkeypatch, image=False)
    stream_calls = []

    class _StreamingGateway:
        async def stream_chat(self, **kwargs):
            stream_calls.append(kwargs)
            yield "done", None

    client._streaming_gateway = _StreamingGateway()

    async def consume():
        return [
            event
            async for event in client.stream_generate_content(
                model="gemini-2.5-pro-search",
                capture_prompt="hello",
            )
        ]

    assert asyncio.run(consume()) == [("done", None)]
    assert client.capture_request.await_args.kwargs["model"] == "gemini-2.5-pro"
    assert stream_calls[0]["model"] == "gemini-2.5-pro-search"
    assert stream_calls[0]["tools"] == [TOOLS_TEMPLATES["google_search"]]
