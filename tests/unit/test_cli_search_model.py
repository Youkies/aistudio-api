import asyncio
from types import SimpleNamespace

import pytest

from aistudio_api.infrastructure.gateway.cli import _resolve_cli_model, _run_cli


def test_cli_search_flag_maps_text_and_image_models_to_public_aliases():
    assert _resolve_cli_model("gemma-4-31b-it", search=True) == "gemma-4-31b-it-search"
    assert _resolve_cli_model("gemini-3-pro-image", search=True) == "gemini-3-pro-image-search"


def test_cli_without_search_keeps_the_selected_model():
    assert _resolve_cli_model("gemini-3.5-flash", search=False) == "gemini-3.5-flash"


def test_cli_rejects_duplicate_search_selection():
    with pytest.raises(ValueError, match="already ends in -search"):
        _resolve_cli_model("gemini-3.5-flash-search", search=True)


def test_cli_rejects_search_for_a_model_without_public_variant():
    with pytest.raises(ValueError, match="does not support"):
        _resolve_cli_model("gemini-3.1-flash-live-preview", search=True)


def test_cli_run_maps_search_flag_without_forwarding_legacy_search_boolean(monkeypatch):
    from aistudio_api.infrastructure.gateway import client as client_module

    calls = []

    class Client:
        def __init__(self, *, port):
            calls.append(("init", port))

        async def chat(self, prompt, **kwargs):
            calls.append(("chat", prompt, kwargs))
            return SimpleNamespace(text="ok")

    monkeypatch.setattr(client_module, "AIStudioClient", Client)
    args = SimpleNamespace(
        prompt="weather",
        model="gemini-3.5-flash",
        system=None,
        search=True,
        code=False,
        image=False,
        save=None,
        attach=None,
        port=9222,
    )

    asyncio.run(_run_cli(args))

    assert calls[1][2]["model"] == "gemini-3.5-flash-search"
    assert "google_search" not in calls[1][2]
