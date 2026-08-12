from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aistudio_api.api.app import _RedactQueryKeyFilter
from aistudio_api.api.routes_gemini import router
from aistudio_api.api.routes_openai import MODELS


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_native_listing_exposes_every_public_model():
    body = _client().get("/v1beta/models").json()

    names = [model["name"] for model in body["models"]]
    assert names == [f"models/{model.id}" for model in MODELS]
    assert "models/gemini-3.6-flash" in names
    assert "models/gemini-3.6-flash-search" in names


def test_native_listing_only_advertises_served_methods():
    (first, *_) = _client().get("/v1beta/models").json()["models"]

    assert first["supportedGenerationMethods"] == [
        "generateContent",
        "streamGenerateContent",
    ]
    assert first["baseModelId"] == first["name"].removeprefix("models/")
    assert first["inputTokenLimit"] > 0
    assert first["outputTokenLimit"] > 0


def test_single_model_lookup_accepts_the_models_prefix_form():
    response = _client().get("/v1beta/models/gemini-3.6-flash-search")

    assert response.status_code == 200
    assert response.json()["name"] == "models/gemini-3.6-flash-search"


def test_unknown_model_lookup_is_not_invented():
    response = _client().get("/v1beta/models/gemini-9.9-flash")

    assert response.status_code == 404
    assert response.json()["detail"]["type"] == "not_found"


def test_access_log_redacts_a_query_string_api_key():
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/1.1" %d',
        args=("127.0.0.1:1", "GET", "/v1beta/models?key=super-secret&pageSize=50", 200),
        exc_info=None,
    )

    assert _RedactQueryKeyFilter().filter(record) is True
    assert "super-secret" not in record.getMessage()
    assert "key=[redacted]" in record.getMessage()
    assert "pageSize=50" in record.getMessage()
