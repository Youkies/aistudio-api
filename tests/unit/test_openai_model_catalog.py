from pathlib import Path

from aistudio_api.api.routes_openai import MODEL_IDS
from aistudio_api.infrastructure.gateway.model_routing import (
    SEARCH_CAPABLE_MODEL_IDS,
    search_model_id,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_openai_model_catalog_lists_stable_image_models_and_gemini_2_5_pro():
    assert "gemini-3.1-flash-image" in MODEL_IDS
    assert "gemini-3-pro-image" in MODEL_IDS
    assert "gemini-2.5-pro" in MODEL_IDS


def test_openai_model_catalog_omits_retired_image_previews():
    assert "gemini-3.1-flash-image-preview" not in MODEL_IDS
    assert "gemini-3-pro-image-preview" not in MODEL_IDS


def test_openai_model_catalog_pairs_every_search_capable_base_with_its_alias():
    for base_model in SEARCH_CAPABLE_MODEL_IDS:
        assert base_model in MODEL_IDS
        assert search_model_id(base_model) in MODEL_IDS

    assert {model_id for model_id in MODEL_IDS if model_id.endswith("-search")} == {
        search_model_id(base_model) for base_model in SEARCH_CAPABLE_MODEL_IDS
    }


def test_openai_model_catalog_does_not_offer_live_or_tts_search_aliases():
    assert "gemini-3.1-flash-live-preview-search" not in MODEL_IDS
    assert "gemini-3.1-flash-tts-preview-search" not in MODEL_IDS


def test_static_playground_defaults_thinking_to_on():
    app_source = (PROJECT_ROOT / "src/aistudio_api/static/app.js").read_text()

    assert "cfg: { thinking: 'high'," in app_source


def test_static_playground_uses_model_suffix_instead_of_search_switch():
    app_source = (PROJECT_ROOT / "src/aistudio_api/static/app.js").read_text()
    html_source = (PROJECT_ROOT / "src/aistudio_api/static/index.html").read_text()

    assert "body.google_search" not in app_source
    assert "cfg.search" not in app_source
    assert "openSelect==='search'" not in html_source
    assert "谷歌搜索 (Search)" not in html_source
