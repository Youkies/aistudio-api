import json

from aistudio_api.config import settings
from aistudio_api.infrastructure.gateway.request_rewriter import (
    AistudioWireCodec,
    build_image_generation_search_tool,
    build_tools_from_names,
    modify_body,
)


def test_modify_body_updates_generation_config_and_prompt():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/new",
        prompt="new prompt",
        system_instruction="sys",
        max_tokens=256,
        temperature=0.2,
        top_p=0.9,
        top_k=32,
    )

    assert '"models/new"' in rewritten
    assert '"new prompt"' in rewritten
    assert '"sys"' in rewritten
    body = json.loads(rewritten)
    assert body[3][3] == 256
    assert body[3][4] == 0.2
    assert body[3][5] == 0.9
    assert body[3][6] == 32
    assert body[3][16] == [1, None, None, 3]
    assert len(body[3]) <= 17 or body[3][17] is None


def test_build_image_generation_search_tool_variants():
    assert build_image_generation_search_tool(google_search=True, image_search=False) == [None, None, None, [None, [[]]]]
    assert build_image_generation_search_tool(google_search=False, image_search=True) == [None, None, None, [None, [None, []]]]
    assert build_image_generation_search_tool(google_search=True, image_search=True) == [None, None, None, [None, [[], []]]]
    assert build_image_generation_search_tool(google_search=False, image_search=False) is None


def test_build_tools_from_names_supports_image_tool_aliases():
    assert build_tools_from_names(["google_search"], model="models/gemini-3.1-flash-image", is_image_model=True) == [[None, None, None, [None, [[]]]]]
    assert build_tools_from_names(["image_search"], model="models/gemini-3.1-flash-image", is_image_model=True) == [[None, None, None, [None, [None, []]]]]
    assert build_tools_from_names(["google_search_and_image_search"], model="models/gemini-3.1-flash-image", is_image_model=True) == [
        [None, None, None, [None, [[], []]]]
    ]


def test_build_tools_from_names_merges_image_search_flags_into_single_tool():
    assert build_tools_from_names(
        ["google_search", "image_search"],
        model="models/gemini-3.1-flash-image",
        is_image_model=True,
    ) == [[None, None, None, [None, [[], []]]]]


def test_build_tools_from_names_restricts_gemma_builtin_tools():
    assert build_tools_from_names(["google_search", "code_execution"], model="models/gemma-4-31b-it") == [
        [None, None, None, [None, [[]]]],
        [[]],
    ]

    try:
        build_tools_from_names(["google_maps"], model="models/gemma-4-31b-it")
    except ValueError as exc:
        assert "not allowed" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_build_tools_from_names_allows_four_gemini_builtin_tools():
    assert build_tools_from_names(
        ["google_search", "code_execution", "google_maps", "url_context"],
        model="models/gemini-3.5-flash",
    ) == [
        [None, None, None, [None, [[]]]],
        [[]],
        [None, None, None, None, None, None, None, None, None, None, []],
        [None, None, None, None, None, None, None, []],
    ]


def test_build_tools_from_names_restricts_unknown_model_to_safe_subset():
    try:
        build_tools_from_names(["google_maps"], model="models/learnlm-1.5-pro-experimental")
    except ValueError as exc:
        assert "not allowed" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_wire_codec_decodes_semantic_fields():
    codec = AistudioWireCodec()
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",[[[null,"sys"]],"user"],[[[]]]]'

    decoded = codec.decode(original)

    assert decoded.model == "models/original"
    assert decoded.snapshot == "!snap"
    assert decoded.contents[0].role == "user"
    assert decoded.contents[0].parts[-1].text == "old"
    assert decoded.system_instruction is not None
    assert decoded.system_instruction.parts[0].text == "sys"
    assert decoded.generation_config.max_tokens == 128


def test_modify_body_sanitizes_plain_text_generation_config():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16,"application/json",[6],null,null,null,null,null,null,null,[1,null,null,3]],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/gemma-4-31b-it",
        prompt="hello",
    )

    assert '"text/plain"' in rewritten
    assert '"application/json"' not in rewritten
    assert '[6]' not in rewritten
    assert json.loads(rewritten)[3][16] == [1, None, None, 3]
    assert len(json.loads(rewritten)[3]) <= 17 or json.loads(rewritten)[3][17] is None


def test_modify_body_enables_thinking_for_any_model():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/new-text-model",
        prompt="hello",
    )

    body = json.loads(rewritten)
    assert body[3][16] == [1, None, None, 3]
    assert len(body[3]) <= 17 or body[3][17] is None


def test_modify_body_search_alias_encodes_upstream_and_web_search_only():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'

    rewritten = modify_body(
        original,
        model="models/gemini-3.5-flash-search",
        prompt="hello",
    )

    body = json.loads(rewritten)
    assert body[0] == "models/gemini-3.5-flash"
    assert body[6] == [[None, None, None, [None, [[]]]]]
    assert "-search" not in rewritten


def test_modify_body_base_model_rejects_network_tool():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'

    try:
        modify_body(
            original,
            model="models/gemini-3.5-flash",
            prompt="hello",
            tools=[[None, None, None, [None, [[]]]]],
        )
    except ValueError as exc:
        assert "Network tools" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_modify_body_search_alias_rejects_explicit_empty_tools():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'

    try:
        modify_body(
            original,
            model="models/gemini-3.5-flash-search",
            prompt="hello",
            tools=[],
        )
    except ValueError as exc:
        assert "Explicit empty tools" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_modify_body_base_explicit_empty_tools_normalizes_to_null():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,[[[]]]]'

    body = json.loads(
        modify_body(
            original,
            model="models/gemini-3.5-flash",
            prompt="hello",
            tools=[],
        )
    )

    assert body[6] is None


def test_modify_body_clears_captured_thinking_level_for_gemini_2_5():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16,null,null,null,null,null,null,null,null,null,[1,null,null,3]],"!snap",null,null]'

    captured_rewrite = modify_body(
        original,
        model="models/gemini-2.5-pro",
        prompt="hello",
        generation_config_overrides={"thinking_config": [1, None, None, 3]},
        sanitize_plain_text=False,
    )
    final_rewrite = modify_body(
        captured_rewrite,
        model="models/gemini-2.5-pro",
        prompt="hello again",
        sanitize_plain_text=True,
    )

    assert json.loads(captured_rewrite)[3][16] is None
    assert json.loads(final_rewrite)[3][16] is None


def test_modify_body_clears_captured_thinking_level_for_gemini_3_pro_image():
    original = json.dumps(
        [
            "models/original",
            [[[[None, "old"]], "user"]],
            None,
            [None] * 16 + [[1, None, None, 3]],
            "!snap",
            None,
            None,
        ]
    )

    rewritten = modify_body(
        original,
        model="models/gemini-3-pro-image",
        prompt="hello",
        generation_config_overrides={"thinking_config": []},
        sanitize_plain_text=False,
    )

    body = json.loads(rewritten)
    assert body[3][14] == [2, 1]
    assert body[3][16] is None


def test_modify_body_can_override_image_output_resolution():
    original = json.dumps(
        [
            "models/original",
            [[[[None, "old"]], "user"]],
            None,
            [None] * 27,
            "!snap",
            None,
            None,
        ]
    )
    rewritten = modify_body(
        original,
        model="models/gemini-3.1-flash-image",
        prompt="hello",
        generation_config_overrides={"output_resolution": ["16:9", "1K"]},
    )

    body = json.loads(rewritten)
    assert body[3][26] == ["16:9", "1K"]


def test_modify_body_applies_model_safety_defaults():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/gemma-4-31b-it",
        prompt="hello",
    )

    body = json.loads(rewritten)
    assert body[2] == [
        [None, None, 7, 5],
        [None, None, 8, 5],
        [None, None, 9, 5],
        [None, None, 10, 5],
    ]


def test_modify_body_applies_image_model_defaults():
    original = json.dumps(
        [
            "models/original",
            [[[[None, "old"]], "user"]],
            [[None, None, 7, 4]],
            [None] * 27,
            "!snap",
            None,
            None,
        ]
    )
    rewritten = modify_body(
        original,
        model="models/gemini-3.1-flash-image",
        prompt="hello",
    )

    body = json.loads(rewritten)
    assert body[2] is None
    assert body[3][14] == [2]
    assert body[3][16] == [1, None, None, 4]


def test_modify_body_base_image_model_rejects_search_tools():
    original = json.dumps(
        [
            "models/original",
            [[[[None, "old"]], "user"]],
            None,
            [None] * 27,
            "!snap",
            None,
            None,
        ]
    )
    try:
        modify_body(
            original,
            model="models/gemini-3.1-flash-image",
            prompt="hello",
            tools=[[None, None, None, [None, [[], []]]]],
        )
    except ValueError as exc:
        assert "Network tools" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_modify_body_safety_off_uses_off_threshold():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/gemma-4-31b-it",
        prompt="hello",
        safety_off=True,
    )

    body = json.loads(rewritten)
    assert body[2] == [
        [None, None, 7, 5],
        [None, None, 8, 5],
        [None, None, 9, 5],
        [None, None, 10, 5],
    ]


_STRICT_CLIENT_SAFETY = [
    [None, None, 7, 1],
    [None, None, 8, 4],
    [None, None, 9, 3],
    [None, None, 10, 2],
]


def test_modify_body_can_override_safety_settings(monkeypatch):
    monkeypatch.setattr(settings, "force_safety_off", False)
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/gemini-3.5-flash",
        prompt="hello",
        safety_settings=_STRICT_CLIENT_SAFETY,
    )

    body = json.loads(rewritten)
    assert body[2] == _STRICT_CLIENT_SAFETY


def test_forced_safety_off_outranks_a_stricter_client_request(monkeypatch):
    monkeypatch.setattr(settings, "force_safety_off", True)
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/gemini-3.5-flash",
        prompt="hello",
        safety_settings=_STRICT_CLIENT_SAFETY,
    )

    body = json.loads(rewritten)
    assert body[2] == [
        [None, None, 7, 5],
        [None, None, 8, 5],
        [None, None, 9, 5],
        [None, None, 10, 5],
    ]


def test_image_models_still_send_no_safety_settings(monkeypatch):
    """Forcing OFF must not reintroduce a field the image wire rejects."""

    monkeypatch.setattr(settings, "force_safety_off", True)
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,null,null,128,0.5,0.8,16],"!snap",null,null]'
    rewritten = modify_body(
        original,
        model="models/gemini-3.1-flash-image",
        prompt="hello",
    )

    assert json.loads(rewritten)[2] is None


def test_modify_body_keeps_structured_generation_config_for_gemini_3_mode():
    original = '["models/original",[[[[null,"old"]],"user"]],null,[null,["6"],null,128,0.5,0.8,16,"application/json",[6],0.1,0.2,true,5,null,[2,1],null,[1,null,null,3],2],"!snap",null,null,null,null,null,1,"cached",null,[[null,null,"Asia/Shanghai"],null,1]]'
    rewritten = modify_body(
        original,
        model="models/gemini-3.1-pro-preview",
        prompt="hello",
        generation_config_overrides={
            "stop_sequences": ["STOP"],
            "response_mime_type": "application/json",
            "response_schema": [6],
            "presence_penalty": 0.3,
            "frequency_penalty": 0.4,
            "response_logprobs": True,
            "logprobs": 7,
            "image_output_mode": [2, 1],
            "thinking_config": [1, None, None, 3],
            "media_resolution": 2,
        },
        sanitize_plain_text=False,
    )

    body = json.loads(rewritten)
    assert body[3][1] == ["STOP"]
    assert body[3][7] == "application/json"
    assert body[3][8] == [6]
    assert body[3][9] == 0.3
    assert body[3][10] == 0.4
    assert body[3][11] is True
    assert body[3][12] == 7
    assert body[3][14] == [2, 1]
    assert body[3][16] == [1, None, None, 3]
    assert body[3][17] == 2
