from __future__ import annotations

import time
from types import SimpleNamespace

import pyotp
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from aistudio_api.api.dependencies import get_account_store, require_console_key
from aistudio_api.api.routes_admin_accounts import router
from aistudio_api.api.routes_management import install_management_validation_handler
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_usage import account_usage
from aistudio_api.application.enrollment_service import (
    EnrollmentConflict,
    EnrollmentJobState,
    EnrollmentJobView,
)
from aistudio_api.application.runtime_pool import RuntimePool, RuntimeSlot, RuntimeState
from aistudio_api.config import settings
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.credential_store import CredentialStore
from aistudio_api.infrastructure.account.identity import derive_managed_account_id

IDENTITY_KEY = b"k" * 32
MANAGEMENT_KEY = "m" * 40
API_KEY = "console-api-key"
TOTP_SECRET = "JBSWY3DPEHPK3PXP"
DUMP = f"user@gmail.com----Passw0rd!----backup@outlook.com----{TOTP_SECRET}"


@pytest.fixture
def store(tmp_path) -> AccountStore:
    return AccountStore(tmp_path / "accounts")


@pytest.fixture
def client(store, monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "identity_key", IDENTITY_KEY)
    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "api_keys", frozenset({API_KEY}))
    monkeypatch.setattr(runtime_state, "enrollment_service", None)
    account_usage.reset()

    app = FastAPI()
    install_management_validation_handler(app)
    app.include_router(router, dependencies=[Depends(require_console_key)])
    app.dependency_overrides[get_account_store] = lambda: store
    with TestClient(app) as test_client:
        test_client.headers.update({"x-management-key": MANAGEMENT_KEY})
        yield test_client


def _account_id(email: str = "user@gmail.com") -> str:
    return derive_managed_account_id(email, IDENTITY_KEY)


def test_console_rejects_requests_without_any_key(client):
    response = client.get("/admin/accounts", headers={"x-management-key": ""})

    assert response.status_code == 401
    assert response.json()["detail"]["type"] == "authentication_error"


def test_console_also_accepts_the_inference_api_key(client):
    response = client.get(
        "/admin/accounts",
        headers={"x-management-key": "", "authorization": f"Bearer {API_KEY}"},
    )

    assert response.status_code == 200


def test_parse_preview_returns_plaintext_without_persisting(client, store):
    response = client.post("/admin/accounts/parse", json={"text": DUMP})

    body = response.json()
    assert body["accounts"] == [
        {
            "line_number": 1,
            "email": "user@gmail.com",
            "password": "Passw0rd!",
            "recovery_email": "backup@outlook.com",
            "totp_secret": TOTP_SECRET,
            "proxy_url": None,
        }
    ]
    assert store.list_accounts() == []


def test_parse_applies_default_proxy_to_rows_without_one(client):
    response = client.post(
        "/admin/accounts/parse",
        json={"text": DUMP, "default_proxy_url": "proxy.example.com:8080:u:p"},
    )

    assert (
        response.json()["accounts"][0]["proxy_url"]
        == "http://u:p@proxy.example.com:8080"
    )


def test_import_registers_accounts_and_stores_credentials(client, store):
    response = client.post("/admin/accounts/import", json={"text": DUMP})

    body = response.json()
    assert body["created"] == 1
    assert body["failed"] == 0
    account_id = _account_id()
    assert body["results"][0]["account_id"] == account_id

    meta = store.get_account(account_id)
    assert meta is not None
    assert meta.email == "user@gmail.com"
    record = CredentialStore(store.accounts_dir).get(account_id)
    assert record.password == "Passw0rd!"
    assert record.totp_secret == TOTP_SECRET


def test_reimport_updates_the_same_managed_account(client, store):
    client.post("/admin/accounts/import", json={"text": DUMP})

    response = client.post(
        "/admin/accounts/import",
        json={"text": "US.ER+tag@gmail.com----Rotated!"},
    )

    body = response.json()
    assert body["created"] == 0
    assert body["updated"] == 1
    assert len(store.list_accounts()) == 1
    assert CredentialStore(store.accounts_dir).get(_account_id()).password == "Rotated!"


def test_import_requires_the_identity_key(client, monkeypatch):
    monkeypatch.setattr(settings, "identity_key", None)

    response = client.post("/admin/accounts/import", json={"text": DUMP})

    assert response.status_code == 503
    assert response.json()["detail"]["type"] == "identity_key_missing"


def test_cards_expose_credentials_live_totp_and_usage(client, store):
    client.post("/admin/accounts/import", json={"text": DUMP})
    account_id = _account_id()
    account_usage.record_request(account_id)
    account_usage.record_success(account_id)
    account_usage.record_rate_limited(account_id)

    body = client.get("/admin/accounts").json()

    (card,) = body["accounts"]
    assert card["email"] == "user@gmail.com"
    assert card["password"] == "Passw0rd!"
    assert card["recovery_email"] == "backup@outlook.com"
    assert card["totp_secret"] == TOTP_SECRET
    assert card["totp_code"] == pyotp.TOTP(TOTP_SECRET).now()
    assert 0 < card["totp_expires_in"] <= 30
    assert card["lifecycle"] == "unprovisioned"
    assert card["runtime_status"] == "not_provisioned"
    assert card["usage"]["requests"] == 1
    assert card["usage"]["success"] == 1
    assert body["summary"]["rate_limited"] == 1
    assert body["summary"]["with_credentials"] == 1
    assert body["identity_ready"] is True


def test_cards_report_active_generation_and_ready_runtime(client, store, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP})
    account_id = _account_id()
    generation = store.create_generation(account_id)
    state = store.get_generation_state(account_id)
    store.activate_generation(
        account_id,
        generation.generation_id,
        expected_revision=state.activation_revision,
    )

    pool = RuntimePool(
        [
            RuntimeSlot(
                account_id=account_id,
                generation=generation.generation_id,
                client=object(),
                state=RuntimeState.HEALTHY,
            )
        ]
    )
    monkeypatch.setattr(
        runtime_state,
        "runtime_manager",
        SimpleNamespace(is_closed=False, pool=pool),
    )

    (card,) = client.get("/admin/accounts").json()["accounts"]

    assert card["lifecycle"] == "active"
    assert card["runtime_status"] == "ready"
    assert card["active_generation_id"] == generation.generation_id


def test_cooling_runtime_is_reported_as_cooldown(client, store, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP})
    account_id = _account_id()
    generation = store.create_generation(account_id)
    state = store.get_generation_state(account_id)
    store.activate_generation(
        account_id,
        generation.generation_id,
        expected_revision=state.activation_revision,
    )

    pool = RuntimePool(
        [
            RuntimeSlot(
                account_id=account_id,
                generation=generation.generation_id,
                client=object(),
                state=RuntimeState.HEALTHY,
                available_at=time.monotonic() + 120,
            )
        ]
    )
    monkeypatch.setattr(
        runtime_state,
        "runtime_manager",
        SimpleNamespace(is_closed=False, pool=pool),
    )

    (card,) = client.get("/admin/accounts").json()["accounts"]

    assert card["runtime_status"] == "cooldown"


def test_patch_updates_credentials_and_normalizes_input(client, store):
    client.post("/admin/accounts/import", json={"text": DUMP})

    response = client.patch(
        f"/admin/accounts/{_account_id()}",
        json={
            "password": "NewPass",
            "totp_secret": "jbsw y3dp ehpk 3pxp",
            "proxy_url": "proxy.example.com:1080:u:p",
            "note": "备用",
        },
    )

    card = response.json()
    assert card["password"] == "NewPass"
    assert card["totp_secret"] == TOTP_SECRET
    assert card["proxy_url"] == "http://u:p@proxy.example.com:1080"
    assert card["note"] == "备用"


def test_patch_refuses_an_email_that_would_change_the_account_id(client):
    client.post("/admin/accounts/import", json={"text": DUMP})

    response = client.patch(
        f"/admin/accounts/{_account_id()}",
        json={"email": "someone-else@gmail.com"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "identity_conflict"


def test_patch_rejects_a_non_base32_totp_secret(client):
    client.post("/admin/accounts/import", json={"text": DUMP})

    response = client.patch(
        f"/admin/accounts/{_account_id()}",
        json={"totp_secret": "not-base32!"},
    )

    assert response.status_code == 400


def test_delete_removes_credentials_and_optionally_the_account(client, store):
    client.post("/admin/accounts/import", json={"text": DUMP})
    account_id = _account_id()

    body = client.delete(f"/admin/accounts/{account_id}?purge=true").json()

    assert body["credentials_removed"] is True
    assert body["account_removed"] is True
    assert store.get_account(account_id) is None


def test_delete_refuses_while_a_generation_is_active(client, store):
    client.post("/admin/accounts/import", json={"text": DUMP})
    account_id = _account_id()
    generation = store.create_generation(account_id)
    state = store.get_generation_state(account_id)
    store.activate_generation(
        account_id,
        generation.generation_id,
        expected_revision=state.activation_revision,
    )

    response = client.delete(f"/admin/accounts/{account_id}?purge=true")

    assert response.status_code == 409
    assert CredentialStore(store.accounts_dir).get(account_id) is not None


def test_login_submits_stored_credentials_to_enrollment(client, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP})
    submitted = []

    class Service:
        is_closed = False

        async def submit(self, request, *, idempotency_key=None):
            submitted.append(request)
            return EnrollmentJobView(
                account_id=request.account_id,
                job_id="job_1",
                state=EnrollmentJobState.QUEUED,
                created_at="2026-08-12T00:00:00+00:00",
                updated_at="2026-08-12T00:00:00+00:00",
            )

    monkeypatch.setattr(runtime_state, "enrollment_service", Service())

    response = client.post(f"/admin/accounts/{_account_id()}/login")

    assert response.status_code == 200
    assert response.json()["job_id"] == "job_1"
    (request,) = submitted
    assert request.account_id == _account_id()
    assert request.credentials.email == "user@gmail.com"
    assert request.credentials.password == "Passw0rd!"
    assert request.credentials.totp_secret == TOTP_SECRET
    assert request.credentials.recovery_email == "backup@outlook.com"


def test_login_maps_an_active_job_to_conflict(client, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP})

    class Service:
        is_closed = False

        async def submit(self, request, *, idempotency_key=None):
            raise EnrollmentConflict("already running")

    monkeypatch.setattr(runtime_state, "enrollment_service", Service())

    response = client.post(f"/admin/accounts/{_account_id()}/login")

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "conflict"


def test_login_requires_stored_credentials(client):
    response = client.post(f"/admin/accounts/{_account_id()}/login")

    assert response.status_code == 404


def test_login_refuses_a_disabled_account(client, store, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP})
    CredentialStore(store.accounts_dir).update(_account_id(), enabled=False)

    class Service:
        is_closed = False

        async def submit(self, request, *, idempotency_key=None):
            raise AssertionError("a disabled account must not be enrolled")

    monkeypatch.setattr(runtime_state, "enrollment_service", Service())

    response = client.post(f"/admin/accounts/{_account_id()}/login")

    assert response.status_code == 409


def test_cards_include_the_latest_enrollment_job_state(client, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP})
    account_id = _account_id()

    class Service:
        is_closed = False

        async def list_jobs(self):
            return (
                EnrollmentJobView(
                    account_id=account_id,
                    job_id="job_old",
                    state=EnrollmentJobState.QUEUED,
                    created_at="2026-08-11T00:00:00+00:00",
                    updated_at="2026-08-11T00:00:00+00:00",
                ),
                EnrollmentJobView(
                    account_id=account_id,
                    job_id="job_new",
                    state=EnrollmentJobState.RUNNING,
                    created_at="2026-08-12T00:00:00+00:00",
                    updated_at="2026-08-12T00:00:00+00:00",
                ),
            )

    monkeypatch.setattr(runtime_state, "enrollment_service", Service())

    (card,) = client.get("/admin/accounts").json()["accounts"]

    assert card["job_state"] == "running"


class _RecordingService:
    """Enrollment stub that records submissions and can fail specific accounts."""

    is_closed = False

    def __init__(self, failures: dict[str, Exception] | None = None) -> None:
        self.submitted: list[str] = []
        self._failures = failures or {}

    async def submit(self, request, *, idempotency_key=None):
        failure = self._failures.get(request.account_id)
        if failure is not None:
            raise failure
        self.submitted.append(request.account_id)
        return EnrollmentJobView(
            account_id=request.account_id,
            job_id=f"job_{len(self.submitted)}",
            state=EnrollmentJobState.QUEUED,
            created_at="2026-08-12T00:00:00+00:00",
            updated_at="2026-08-12T00:00:00+00:00",
        )

    async def list_jobs(self):
        return ()


def _activate(store: AccountStore, account_id: str) -> str:
    generation = store.create_generation(account_id)
    state = store.get_generation_state(account_id)
    store.activate_generation(
        account_id,
        generation.generation_id,
        expected_revision=state.activation_revision,
    )
    return generation.generation_id


def test_import_queues_a_login_for_every_row_by_default(client, monkeypatch):
    service = _RecordingService()
    monkeypatch.setattr(runtime_state, "enrollment_service", service)

    body = client.post("/admin/accounts/import", json={"text": DUMP}).json()

    assert body["queued"] == 1
    assert body["results"][0]["login"] == "queued"
    assert body["results"][0]["job_id"] == "job_1"
    assert service.submitted == [_account_id()]


def test_import_can_opt_out_of_auto_login(client, monkeypatch):
    service = _RecordingService()
    monkeypatch.setattr(runtime_state, "enrollment_service", service)

    body = client.post(
        "/admin/accounts/import",
        json={"text": DUMP, "auto_login": False},
    ).json()

    assert body["queued"] == 0
    assert body["results"][0]["login"] is None
    assert service.submitted == []


def test_import_still_succeeds_when_enrollment_is_unavailable(client, store):
    body = client.post("/admin/accounts/import", json={"text": DUMP}).json()

    assert body["created"] == 1
    assert body["queued"] == 0
    assert body["results"][0]["login"] == "unavailable"
    assert CredentialStore(store.accounts_dir).get(_account_id()) is not None


def test_batch_login_skips_accounts_that_already_have_a_profile(
    client,
    store,
    monkeypatch,
):
    client.post(
        "/admin/accounts/import",
        json={"text": f"{DUMP}\nsecond@gmail.com----Pass2", "auto_login": False},
    )
    _activate(store, _account_id())
    service = _RecordingService()
    monkeypatch.setattr(runtime_state, "enrollment_service", service)

    body = client.post("/admin/accounts/login-batch", json={}).json()

    assert service.submitted == [_account_id("second@gmail.com")]
    assert body["queued"] == 1
    assert body["skipped"] == 1
    statuses = {row["account_id"]: row["status"] for row in body["results"]}
    assert statuses[_account_id()] == "already_active"


def test_batch_login_can_include_active_accounts(client, store, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP, "auto_login": False})
    _activate(store, _account_id())
    service = _RecordingService()
    monkeypatch.setattr(runtime_state, "enrollment_service", service)

    body = client.post(
        "/admin/accounts/login-batch",
        json={"include_active": True},
    ).json()

    assert body["queued"] == 1
    assert service.submitted == [_account_id()]


def test_batch_login_reports_each_failure_without_aborting(client, monkeypatch):
    client.post(
        "/admin/accounts/import",
        json={"text": f"{DUMP}\nsecond@gmail.com----Pass2", "auto_login": False},
    )
    service = _RecordingService(
        failures={_account_id(): EnrollmentConflict("already running")}
    )
    monkeypatch.setattr(runtime_state, "enrollment_service", service)

    body = client.post("/admin/accounts/login-batch", json={}).json()

    assert service.submitted == [_account_id("second@gmail.com")]
    assert body["queued"] == 1
    assert body["skipped"] == 1
    statuses = {row["account_id"]: row["status"] for row in body["results"]}
    assert statuses[_account_id()] == "already_running"


def test_batch_login_skips_disabled_accounts(client, store, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP, "auto_login": False})
    CredentialStore(store.accounts_dir).update(_account_id(), enabled=False)
    service = _RecordingService()
    monkeypatch.setattr(runtime_state, "enrollment_service", service)

    body = client.post("/admin/accounts/login-batch", json={}).json()

    assert service.submitted == []
    assert body["results"][0]["status"] == "disabled"


def test_batch_login_honors_an_explicit_selection(client, monkeypatch):
    client.post(
        "/admin/accounts/import",
        json={"text": f"{DUMP}\nsecond@gmail.com----Pass2", "auto_login": False},
    )
    service = _RecordingService()
    monkeypatch.setattr(runtime_state, "enrollment_service", service)

    body = client.post(
        "/admin/accounts/login-batch",
        json={"account_ids": [_account_id("second@gmail.com"), "acc_unknown"]},
    ).json()

    assert service.submitted == [_account_id("second@gmail.com")]
    assert body["queued"] == 1
    assert len(body["results"]) == 1


def test_batch_login_requires_the_enrollment_service(client):
    client.post("/admin/accounts/import", json={"text": DUMP, "auto_login": False})

    response = client.post("/admin/accounts/login-batch", json={})

    assert response.status_code == 503
    assert response.json()["detail"]["type"] == "management_unavailable"


def test_list_reports_hot_pool_capacity_separately_from_activation(
    client,
    store,
    monkeypatch,
):
    client.post("/admin/accounts/import", json={"text": DUMP, "auto_login": False})
    account_id = _account_id()
    generation = _activate(store, account_id)
    pool = RuntimePool(
        [
            RuntimeSlot(
                account_id=account_id,
                generation=generation,
                client=object(),
                state=RuntimeState.HEALTHY,
            )
        ]
    )
    monkeypatch.setattr(
        runtime_state,
        "runtime_manager",
        SimpleNamespace(is_closed=False, pool=pool),
    )
    monkeypatch.setattr(runtime_state, "runtime_target", 10)
    monkeypatch.setattr(settings, "enrollment_concurrency", 3)

    body = client.get("/admin/accounts").json()

    assert body["runtime_target"] == 10
    assert body["runtime_ready"] == 1
    assert body["enrollment_concurrency"] == 3
    assert body["summary"]["active"] == 1
    assert body["summary"]["jobs_pending"] == 0


def test_summary_counts_accounts_waiting_in_the_login_queue(client, monkeypatch):
    client.post("/admin/accounts/import", json={"text": DUMP, "auto_login": False})
    account_id = _account_id()

    class Service:
        is_closed = False

        async def list_jobs(self):
            return (
                EnrollmentJobView(
                    account_id=account_id,
                    job_id="job_1",
                    state=EnrollmentJobState.QUEUED,
                    created_at="2026-08-12T00:00:00+00:00",
                    updated_at="2026-08-12T00:00:00+00:00",
                ),
            )

    monkeypatch.setattr(runtime_state, "enrollment_service", Service())

    body = client.get("/admin/accounts").json()

    assert body["summary"]["jobs_pending"] == 1
    assert body["enrollment_ready"] is True


def test_validation_errors_never_echo_a_pasted_secret(client):
    response = client.post("/admin/accounts/import", json={"text": 12345})

    assert response.status_code == 422
    assert "12345" not in response.text
