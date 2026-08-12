import pytest

from aistudio_api.infrastructure.gateway.model_routing import (
    SEARCH_CAPABLE_MODEL_IDS,
    SEARCH_MODEL_IDS,
    resolve_model_route,
    search_model_id,
)


@pytest.mark.parametrize("base_id", SEARCH_CAPABLE_MODEL_IDS)
def test_search_aliases_resolve_exactly_to_their_upstream_model(base_id):
    route = resolve_model_route(f"models/{base_id}-search")

    assert route.public_id == f"{base_id}-search"
    assert route.upstream_id == base_id
    assert route.public_wire_id == f"models/{base_id}-search"
    assert route.upstream_wire_id == f"models/{base_id}"
    assert route.search_enabled is True
    assert route.search_tools == ("google_search",)


@pytest.mark.parametrize("base_id", SEARCH_CAPABLE_MODEL_IDS)
def test_base_models_never_gain_search_from_routing(base_id):
    route = resolve_model_route(base_id)

    assert route.public_id == base_id
    assert route.upstream_id == base_id
    assert route.search_enabled is False
    assert route.search_tools == ()
    assert search_model_id(base_id) == f"{base_id}-search"


def test_unknown_search_suffix_is_not_guessed():
    with pytest.raises(ValueError, match="Unsupported search model"):
        resolve_model_route("models/unknown-experimental-search")

    with pytest.raises(ValueError, match="Unsupported search model"):
        resolve_model_route("gemini-3-flash-preview-search-search")


def test_live_and_tts_models_do_not_have_search_aliases():
    for model in (
        "gemini-3.1-flash-live-preview",
        "gemini-3.1-flash-tts-preview",
    ):
        assert model not in SEARCH_CAPABLE_MODEL_IDS
        assert f"{model}-search" not in SEARCH_MODEL_IDS
        with pytest.raises(ValueError, match="does not support"):
            search_model_id(model)


def test_search_model_id_is_idempotent_for_a_valid_alias():
    assert (
        search_model_id("gemini-3-pro-image-search")
        == "gemini-3-pro-image-search"
    )
