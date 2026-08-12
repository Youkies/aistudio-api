from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aistudio_api.api.dependencies import get_account_service
from aistudio_api.api.routes_accounts import router
from aistudio_api.api.routes_system import protected_router


TOMBSTONE = {
    "detail": {
        "message": (
            "This legacy singleton account endpoint has been removed; "
            "use the generation-based runtime management API."
        ),
        "type": "legacy_account_api_gone",
    }
}
SECRET_MARKER = "must-not-echo-cookie-or-account-secret"


def _app_with_account_service(provider) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_account_service] = provider
    return app


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/accounts/login/start"),
        ("GET", f"/accounts/login/status/{SECRET_MARKER}"),
        ("GET", "/accounts/active"),
        ("POST", f"/accounts/{SECRET_MARKER}/activate"),
        ("DELETE", f"/accounts/{SECRET_MARKER}"),
        ("PUT", f"/accounts/{SECRET_MARKER}"),
        ("POST", "/accounts/import-cookies"),
    ],
)
def test_legacy_singleton_account_endpoints_are_fixed_secret_free_tombstones(
    method: str,
    path: str,
):
    dependency_calls = 0

    def forbidden_legacy_service():
        nonlocal dependency_calls
        dependency_calls += 1
        raise AssertionError("a tombstone must not resolve the legacy account service")

    app = _app_with_account_service(forbidden_legacy_service)
    with TestClient(app) as client:
        response = client.request(
            method,
            path,
            content=f'{{"cookies":"{SECRET_MARKER}"}}',
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 410
    assert response.json() == TOMBSTONE
    assert SECRET_MARKER not in response.text
    assert dependency_calls == 0


def test_list_accounts_remains_a_read_only_metadata_endpoint():
    class ReadOnlyAccountService:
        def __init__(self) -> None:
            self.list_calls = 0

        def list_accounts(self):
            self.list_calls += 1
            return [
                SimpleNamespace(
                    id="anonymous-account-id",
                    name="canary",
                    email=None,
                    created_at="2026-08-10T00:00:00Z",
                    last_used=None,
                )
            ]

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected legacy mutation: {name}")

    service = ReadOnlyAccountService()
    app = _app_with_account_service(lambda: service)

    with TestClient(app) as client:
        response = client.get("/accounts")

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "anonymous-account-id",
            "name": "canary",
            "email": None,
            "created_at": "2026-08-10T00:00:00Z",
            "last_used": None,
        }
    ]
    assert service.list_calls == 1


def test_tombstone_routes_are_deprecated_and_accept_no_credential_payload_schema():
    app = _app_with_account_service(lambda: None)
    schema = app.openapi()

    tombstone_operations = [
        schema["paths"]["/accounts/login/start"]["post"],
        schema["paths"]["/accounts/login/status/{session_id}"]["get"],
        schema["paths"]["/accounts/active"]["get"],
        schema["paths"]["/accounts/{account_id}/activate"]["post"],
        schema["paths"]["/accounts/{account_id}"]["delete"],
        schema["paths"]["/accounts/{account_id}"]["put"],
        schema["paths"]["/accounts/import-cookies"]["post"],
    ]

    assert all(operation["deprecated"] is True for operation in tombstone_operations)
    assert all("requestBody" not in operation for operation in tombstone_operations)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/rotation"),
        ("POST", "/rotation/mode"),
        ("GET", "/rotation/accounts"),
        ("POST", "/rotation/next"),
    ],
)
def test_legacy_rotation_endpoints_are_fixed_tombstones(method: str, path: str):
    app = FastAPI()
    app.include_router(protected_router)

    with TestClient(app) as client:
        response = client.request(
            method,
            path,
            content=f'{{"mode":"{SECRET_MARKER}"}}',
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 410
    assert response.json() == {
        "detail": {
            "message": (
                "This legacy singleton rotation endpoint has been removed; "
                "runtime selection is request-scoped."
            ),
            "type": "legacy_rotation_api_gone",
        }
    }
    assert SECRET_MARKER not in response.text


def test_rotation_tombstones_are_deprecated_and_have_no_request_schema():
    app = FastAPI()
    app.include_router(protected_router)
    schema = app.openapi()

    operations = [
        schema["paths"]["/rotation"]["get"],
        schema["paths"]["/rotation/mode"]["post"],
        schema["paths"]["/rotation/accounts"]["get"],
        schema["paths"]["/rotation/next"]["post"],
    ]

    assert all(operation["deprecated"] is True for operation in operations)
    assert all("requestBody" not in operation for operation in operations)
