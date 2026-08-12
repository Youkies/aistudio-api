import asyncio

import pytest
from fastapi import HTTPException

from aistudio_api.api.schemas import ImageRequest
from aistudio_api.application.api_service import handle_image_edit, handle_image_generation
from aistudio_api.domain.errors import RequestError


FLASH_MODEL = "gemini-3.1-flash-image"
PRO_MODEL = "gemini-3-pro-image"


class _UnusedClient:
    async def generate_image(self, *args, **kwargs):
        raise AssertionError("generate_image should not be called for invalid requests")


def test_handle_image_generation_rejects_unsupported_n():
    req = ImageRequest(prompt="hello", model=FLASH_MODEL, n=2)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(handle_image_generation(req, _UnusedClient()))

    assert exc.value.status_code == 400
    assert exc.value.detail["type"] == "invalid_request_error"
    assert exc.value.detail["message"] == "Only n=1 is currently supported"


def test_handle_image_edit_rejects_unsupported_size():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            handle_image_edit(
                prompt="hello",
                image_files=[],
                mask_file=None,
                model=FLASH_MODEL,
                n=1,
                size="800x600",
                client=_UnusedClient(),
            )
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["type"] == "invalid_request_error"
    assert exc.value.detail["message"] == (
        "Unsupported image size '800x600' for model 'gemini-3.1-flash-image'"
    )


def test_handle_image_generation_rejects_pro_512_locally():
    req = ImageRequest(prompt="hello", model=PRO_MODEL, size="512x512")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(handle_image_generation(req, _UnusedClient()))

    assert exc.value.status_code == 400
    assert exc.value.detail == {
        "message": "Unsupported image size '512x512' for model 'gemini-3-pro-image'",
        "type": "invalid_request_error",
    }


def test_handle_image_generation_rejects_legacy_image_search_on_base_model():
    req = ImageRequest(
        prompt="hello",
        model=PRO_MODEL,
        size="1376x768",
        image_search=True,
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(handle_image_generation(req, _UnusedClient()))

    assert exc.value.status_code == 400
    assert exc.value.detail["type"] == "invalid_request_error"
    assert exc.value.detail["message"] == (
        "Image Search is not supported for model 'gemini-3-pro-image'"
    )


class _CaptureImageClient:
    def __init__(self):
        self.calls = []

    async def generate_image(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})

        class _Output:
            images = []
            text = ""
            usage = None

        return _Output()


def _install_handler_seams(monkeypatch):
    from aistudio_api.application import api_service_openai

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(api_service_openai, "require_busy_lock", lambda: asyncio.Semaphore(1))
    monkeypatch.setattr(api_service_openai, "ensure_active_account", _noop)
    monkeypatch.setattr(api_service_openai, "record_rotator_event", lambda *args, **kwargs: None)


def test_handle_image_generation_rejects_legacy_search_flags_on_base_model(monkeypatch):
    client = _UnusedClient()
    req = ImageRequest(
        prompt="hello",
        model=FLASH_MODEL,
        google_search=True,
        image_search=True,
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(handle_image_generation(req, client))

    assert exc.value.status_code == 400
    assert "-search" in exc.value.detail["message"]


def test_handle_image_generation_routes_search_alias_without_legacy_flags(monkeypatch):
    _install_handler_seams(monkeypatch)

    client = _CaptureImageClient()
    req = ImageRequest(prompt="hello", model=f"{FLASH_MODEL}-search")

    asyncio.run(handle_image_generation(req, client))

    assert len(client.calls) == 1
    assert client.calls[0]["kwargs"]["model"] == f"{FLASH_MODEL}-search"
    assert not client.calls[0]["kwargs"]["google_search"]
    assert not client.calls[0]["kwargs"]["image_search"]
    assert client.calls[0]["kwargs"]["use_default_tools"] is True


class _RequestErrorClient:
    async def generate_image(self, *args, **kwargs):
        raise RequestError(400, "upstream rejected image parameters")


def test_handle_image_generation_preserves_upstream_bad_request_status(monkeypatch):
    _install_handler_seams(monkeypatch)
    req = ImageRequest(prompt="hello", model=PRO_MODEL, size="1376x768")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(handle_image_generation(req, _RequestErrorClient()))

    assert exc.value.status_code == 400
    assert exc.value.detail["type"] == "invalid_request_error"


def test_handle_image_edit_preserves_upstream_bad_request_status(monkeypatch):
    _install_handler_seams(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            handle_image_edit(
                prompt="hello",
                image_files=[],
                mask_file=None,
                model=PRO_MODEL,
                n=1,
                size="1376x768",
                client=_RequestErrorClient(),
            )
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["type"] == "invalid_request_error"
