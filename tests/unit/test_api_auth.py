from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from aistudio_api.api.dependencies import require_api_key
from aistudio_api.config import settings


def _build_client() -> TestClient:
    app = FastAPI()

    @app.get("/protected", dependencies=[Depends(require_api_key)])
    async def protected():
        return {"ok": True}

    return TestClient(app)


def test_auth_is_disabled_when_no_api_key_is_configured(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset())
    client = _build_client()

    response = client.get("/protected")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_bearer_token_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    client = _build_client()

    response = client.get("/protected", headers={"Authorization": "Bearer secret-token"})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_x_api_key_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    client = _build_client()

    response = client.get("/protected", headers={"X-API-Key": "secret-token"})

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_gemini_goog_api_key_header_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    client = _build_client()

    response = client.get("/protected", headers={"x-goog-api-key": "secret-token"})

    assert response.status_code == 200


def test_gemini_key_query_parameter_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    client = _build_client()

    response = client.get("/protected?key=secret-token")

    assert response.status_code == 200


def test_a_wrong_key_query_parameter_still_fails(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    client = _build_client()

    response = client.get("/protected?key=nope")

    assert response.status_code == 401


def test_a_bearer_header_is_not_rescued_by_the_query_parameter(monkeypatch):
    """An explicit wrong Authorization header must not silently fall back."""

    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    client = _build_client()

    response = client.get(
        "/protected?key=secret-token",
        headers={"Authorization": "Bearer wrong"},
    )

    assert response.status_code == 401


def test_missing_or_invalid_api_key_returns_401(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset({"secret-token"}))
    client = _build_client()

    response = client.get("/protected")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["detail"]["type"] == "authentication_error"
