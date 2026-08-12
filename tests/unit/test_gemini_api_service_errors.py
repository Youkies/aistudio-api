import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from aistudio_api.api.schemas import (
    GeminiContent,
    GeminiGenerateContentRequest,
    GeminiPart,
)
from aistudio_api.application import api_service_gemini
from aistudio_api.domain.errors import RequestError


def _request() -> GeminiGenerateContentRequest:
    return GeminiGenerateContentRequest(
        contents=[GeminiContent(role="user", parts=[GeminiPart(text="hello")])]
    )


def _install_handler_seams(monkeypatch) -> AsyncMock:
    switch = AsyncMock(return_value=True)
    monkeypatch.setattr(
        api_service_gemini,
        "require_busy_lock",
        lambda: asyncio.Semaphore(1),
    )
    monkeypatch.setattr(
        api_service_gemini,
        "ensure_active_account",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(api_service_gemini, "try_switch_account", switch)
    monkeypatch.setattr(
        api_service_gemini,
        "record_rotator_event",
        lambda _event: None,
    )
    return switch


@pytest.mark.parametrize(
    ("upstream_status", "expected_status", "expected_type"),
    [
        (400, 400, "bad_request"),
        (503, 500, "server_error"),
    ],
)
def test_gemini_request_error_status_mapping(
    monkeypatch,
    upstream_status: int,
    expected_status: int,
    expected_type: str,
):
    switch = _install_handler_seams(monkeypatch)

    class Client:
        async def generate_content(self, **_kwargs):
            raise RequestError(upstream_status, "upstream")

    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            api_service_gemini.handle_gemini_generate_content(
                "models/gemini-3.5-flash",
                _request(),
                Client(),
                stream=False,
            )
        )

    assert caught.value.status_code == expected_status
    assert caught.value.detail["type"] == expected_type
    switch.assert_not_awaited()
