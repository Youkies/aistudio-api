import asyncio

import pytest
from fastapi import HTTPException

from aistudio_api.api.routes_anthropic import count_tokens
from aistudio_api.api.schemas import AnthropicCountTokensRequest


def test_count_tokens_accepts_allowlisted_search_alias_without_network():
    response = asyncio.run(
        count_tokens(
            AnthropicCountTokensRequest.model_validate(
                {
                    "model": "gemini-3.5-flash-search",
                    "messages": [{"role": "user", "content": "hello"}],
                }
            )
        )
    )

    assert response.input_tokens >= 1


def test_count_tokens_rejects_unknown_search_alias():
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            count_tokens(
                AnthropicCountTokensRequest.model_validate(
                    {
                        "model": "unknown-search",
                        "messages": [{"role": "user", "content": "hello"}],
                    }
                )
            )
        )

    assert caught.value.status_code == 400
