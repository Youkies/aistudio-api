from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import threading
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from aistudio_api.api.dependencies import (
    get_account_store,
    get_enrollment_service,
    get_profile_import_service,
    require_management_key,
)
from aistudio_api.api.routes_management import (
    EnrollmentCredentialsPayload,
    EnrollmentSubmitPayload,
    _receive_encrypted_profile_bundle,
    install_management_validation_handler,
    router,
    submit_profile_bundle,
)
from aistudio_api.application.enrollment_service import (
    EnrollmentConflict,
    EnrollmentErrorCode,
    EnrollmentErrorDetailCode,
    EnrollmentJobState,
    EnrollmentJobView,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.runtime_pool import (
    RuntimePool,
    RuntimeSlot,
    RuntimeState,
)
from aistudio_api.config import settings


MANAGEMENT_KEY = "m" * 40
SECRET = "must-not-appear-in-management-output"


def _job(
    state: EnrollmentJobState = EnrollmentJobState.QUEUED,
    *,
    error_code: EnrollmentErrorCode | None = None,
    error_detail_code: EnrollmentErrorDetailCode | None = None,
) -> EnrollmentJobView:
    return EnrollmentJobView(
        account_id="acc_safe",
        job_id="job_safe",
        state=state,
        created_at="2026-08-10T00:00:00+00:00",
        updated_at="2026-08-10T00:00:00+00:00",
        error_code=error_code,
        error_detail_code=error_detail_code,
    )


def _app(service, *, profile_import_service=None) -> FastAPI:
    app = FastAPI()
    install_management_validation_handler(app)
    app.include_router(router, dependencies=[Depends(require_management_key)])
    app.dependency_overrides[get_enrollment_service] = lambda: service
    if profile_import_service is not None:
        app.dependency_overrides[get_profile_import_service] = (
            lambda: profile_import_service
        )
    return app


def _digest(payload: bytes) -> str:
    encoded = base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii")
    return f"sha-256={encoded}"


class _StreamingRequest:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self.headers = {"content-type": "application/octet-stream"}
        self._chunks = chunks

    async def stream(self):
        for chunk in self._chunks:
            yield chunk


def test_management_key_is_independent_and_checked_before_service(monkeypatch):
    class ForbiddenService:
        @property
        def is_closed(self):
            raise AssertionError("unauthorized request must not resolve service")

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    app = FastAPI()
    app.include_router(router, dependencies=[Depends(require_management_key)])

    def forbidden_provider():
        raise AssertionError("unauthorized request must not resolve service")

    app.dependency_overrides[get_enrollment_service] = forbidden_provider
    with TestClient(app) as client:
        response = client.get("/management/enrollments")

    assert response.status_code == 401
    assert response.json()["detail"]["type"] == "management_authentication_error"


def test_missing_management_key_disables_plane(monkeypatch):
    monkeypatch.setattr(settings, "management_key", None)
    with TestClient(_app(object())) as client:
        response = client.get(
            "/management/enrollments",
            headers={"x-management-key": SECRET},
        )

    assert response.status_code == 503
    assert response.json()["detail"]["type"] == "management_unavailable"
    assert SECRET not in response.text


def test_submit_passes_transient_secrets_and_returns_only_safe_job(monkeypatch):
    class Service:
        is_closed = False

        async def submit(self, request, *, idempotency_key=None):
            assert request.account_id == "acc_safe"
            assert request.credentials.email == SECRET
            assert request.credentials.password == SECRET
            assert request.credentials.totp_secret == SECRET
            assert request.credentials.recovery_email == SECRET
            assert request.proxy_url == f"http://user:{SECRET}@proxy.invalid:8080"
            assert idempotency_key == "idem_safe"
            return _job()

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    with TestClient(_app(Service())) as client:
        response = client.post(
            "/management/enrollments",
            headers={
                "x-management-key": MANAGEMENT_KEY,
                "idempotency-key": "idem_safe",
            },
            json={
                "account_id": "acc_safe",
                "credentials": {
                    "email": SECRET,
                    "password": SECRET,
                    "totp_secret": SECRET,
                    "recovery_email": SECRET,
                },
                "proxy_url": f"http://user:{SECRET}@proxy.invalid:8080",
            },
        )

    assert response.status_code == 202
    assert response.json() == {
        "account_id": "acc_safe",
        "job_id": "job_safe",
        "state": "queued",
        "created_at": "2026-08-10T00:00:00+00:00",
        "updated_at": "2026-08-10T00:00:00+00:00",
        "result": None,
        "error_code": None,
        "error_detail_code": None,
    }
    assert SECRET not in response.text


def test_conflicts_are_static_and_secret_free(monkeypatch):
    class Service:
        is_closed = False

        async def submit(self, request, *, idempotency_key=None):
            raise EnrollmentConflict(SECRET)

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    with TestClient(_app(Service())) as client:
        response = client.post(
            "/management/enrollments",
            headers={"x-management-key": MANAGEMENT_KEY},
            json={
                "account_id": "acc_safe",
                "credentials": {"email": SECRET, "password": SECRET},
            },
        )

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "conflict"
    assert SECRET not in response.text


def test_project_api_key_blocker_is_exposed_as_static_job_code(monkeypatch):
    class Service:
        is_closed = False

        async def get_status(self, job_id):
            assert job_id == "job_safe"
            return _job(
                EnrollmentJobState.FAILED,
                error_code=EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED,
            )

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    with TestClient(_app(Service())) as client:
        response = client.get(
            "/management/enrollments/job_safe",
            headers={"x-management-key": MANAGEMENT_KEY},
        )

    assert response.status_code == 200
    assert response.json()["state"] == "failed"
    assert response.json()["error_code"] == "project_api_key_required"
    assert SECRET not in response.text


def test_retryable_login_is_exposed_as_static_job_code(monkeypatch):
    class Service:
        is_closed = False

        async def get_status(self, job_id):
            assert job_id == "job_safe"
            return _job(
                EnrollmentJobState.FAILED,
                error_code=EnrollmentErrorCode.LOGIN_RETRYABLE,
            )

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    with TestClient(_app(Service())) as client:
        response = client.get(
            "/management/enrollments/job_safe",
            headers={"x-management-key": MANAGEMENT_KEY},
        )

    assert response.status_code == 200
    assert response.json()["state"] == "failed"
    assert response.json()["error_code"] == "login_retryable"
    assert SECRET not in response.text


def test_login_detail_code_is_serialized_without_changing_top_level_code(
    monkeypatch,
):
    class Service:
        is_closed = False

        async def get_status(self, job_id):
            assert job_id == "job_safe"
            return _job(
                EnrollmentJobState.FAILED,
                error_code=EnrollmentErrorCode.MANUAL_ATTENTION,
                error_detail_code=EnrollmentErrorDetailCode.CAPTCHA,
            )

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    with TestClient(_app(Service())) as client:
        response = client.get(
            "/management/enrollments/job_safe",
            headers={"x-management-key": MANAGEMENT_KEY},
        )

    assert response.status_code == 200
    assert response.json()["error_code"] == "manual_attention"
    assert response.json()["error_detail_code"] == "captcha"
    assert SECRET not in response.text


@pytest.mark.parametrize(
    ("error_code", "error_detail_code", "expected_detail"),
    [
        (
            EnrollmentErrorCode.PROBE_FAILED,
            EnrollmentErrorDetailCode.RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
            "restarted_profile_probe_generate_botguard_failed",
        ),
        (
            EnrollmentErrorCode.SOURCE_READINESS_BLOCKED,
            None,
            None,
        ),
    ],
)
def test_profile_import_readiness_codes_are_serialized_as_static_values(
    monkeypatch,
    error_code: EnrollmentErrorCode,
    error_detail_code: EnrollmentErrorDetailCode | None,
    expected_detail: str | None,
):
    class ImportService:
        is_closed = False

        async def get_status(self, job_id):
            assert job_id == "job_safe"
            return _job(
                EnrollmentJobState.FAILED,
                error_code=error_code,
                error_detail_code=error_detail_code,
            )

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    with TestClient(
        _app(object(), profile_import_service=ImportService())
    ) as client:
        response = client.get(
            "/management/profile-bundles/job_safe",
            headers={"x-management-key": MANAGEMENT_KEY},
        )

    assert response.status_code == 200
    assert response.json()["error_code"] == error_code.value
    assert response.json()["error_detail_code"] == expected_detail
    assert SECRET not in response.text


def test_encrypted_profile_bundle_upload_is_streamed_and_owned_by_service(
    monkeypatch,
    tmp_path,
):
    account_id = "acc_" + "1" * 64
    payload = b"encrypted-profile-bundle-test-payload"

    class ImportService:
        is_closed = False

        async def submit(self, submitted_account, bundle_path, *, idempotency_key=None):
            assert submitted_account == account_id
            assert idempotency_key == "idem_bundle"
            assert bundle_path.read_bytes() == payload
            assert os.stat(bundle_path).st_mode & 0o777 == 0o600
            bundle_path.unlink()
            return EnrollmentJobView(
                account_id=account_id,
                job_id="job_bundle",
                state=EnrollmentJobState.QUEUED,
                created_at="2026-08-10T00:00:00+00:00",
                updated_at="2026-08-10T00:00:00+00:00",
            )

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 1024)
    app = _app(object(), profile_import_service=ImportService())
    with TestClient(app) as client:
        response = client.put(
            f"/management/profile-bundles/{account_id}",
            headers={
                "x-management-key": MANAGEMENT_KEY,
                "idempotency-key": "idem_bundle",
                "digest": _digest(payload),
                "content-type": "application/octet-stream",
            },
            content=payload,
        )

    assert response.status_code == 202
    assert response.json()["job_id"] == "job_bundle"
    assert response.json()["error_detail_code"] is None
    assert payload.decode("ascii") not in response.text
    upload_dir = tmp_path / "aistudio-profile-imports"
    assert list(upload_dir.iterdir()) == []


def test_profile_bundle_stream_overflow_is_rejected_and_deleted(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    request = _StreamingRequest((b"a" * 8, b"b" * 8))

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            _receive_encrypted_profile_bundle(
                request,  # type: ignore[arg-type]
                expected_digest=hashlib.sha256(b"a" * 8 + b"b" * 8).digest(),
                maximum_bytes=10,
            )
        )

    assert error.value.status_code == 413
    assert error.value.detail["type"] == "payload_too_large"
    assert list((tmp_path / "aistudio-profile-imports").iterdir()) == []


def test_profile_bundle_file_setup_failure_closes_fd_and_deletes_temp(
    monkeypatch,
    tmp_path,
):
    from aistudio_api.api import routes_management as routes_module

    captured: dict[str, object] = {}
    original_mkstemp = routes_module.tempfile.mkstemp

    def recording_mkstemp(*args, **kwargs):
        descriptor, raw_path = original_mkstemp(*args, **kwargs)
        captured["descriptor"] = descriptor
        captured["path"] = raw_path
        return descriptor, raw_path

    def failing_fchmod(_descriptor, _mode):
        raise OSError("synthetic permission failure")

    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    monkeypatch.setattr(routes_module.tempfile, "mkstemp", recording_mkstemp)
    monkeypatch.setattr(routes_module.os, "fchmod", failing_fchmod)

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            _receive_encrypted_profile_bundle(
                _StreamingRequest((b"payload",)),  # type: ignore[arg-type]
                expected_digest=hashlib.sha256(b"payload").digest(),
                maximum_bytes=1024,
            )
        )

    assert error.value.status_code == 503
    with pytest.raises(OSError):
        os.fstat(captured["descriptor"])  # type: ignore[arg-type]
    assert not os.path.exists(captured["path"])


def test_profile_bundle_upload_cancellation_joins_write_before_cleanup(
    monkeypatch,
    tmp_path,
):
    from aistudio_api.api import routes_management as routes_module

    payload = b"encrypted-profile-bundle-cancel-payload"
    started = threading.Event()
    release = threading.Event()
    original_write_all = routes_module._write_all

    def slow_write(descriptor, chunk):
        started.set()
        release.wait(timeout=1)
        original_write_all(descriptor, chunk)

    async def scenario() -> None:
        request = _StreamingRequest((payload,))
        receive_task = asyncio.create_task(
            _receive_encrypted_profile_bundle(
                request,  # type: ignore[arg-type]
                expected_digest=hashlib.sha256(payload).digest(),
                maximum_bytes=1024,
            )
        )
        assert await asyncio.to_thread(started.wait, 1)
        receive_task.cancel()
        await asyncio.sleep(0)
        assert not receive_task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await receive_task

    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    monkeypatch.setattr(routes_module, "_write_all", slow_write)
    asyncio.run(scenario())

    assert list((tmp_path / "aistudio-profile-imports").iterdir()) == []


def test_profile_bundle_submit_cancellation_resolves_ownership_handoff(
    monkeypatch,
    tmp_path,
):
    account_id = "acc_" + "3" * 64
    payload = b"encrypted-profile-bundle-admission-cancel"

    class ImportService:
        is_closed = False

        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def submit(self, submitted_account, bundle_path, *, idempotency_key=None):
            assert submitted_account == account_id
            assert idempotency_key == "idem_cancel"
            self.entered.set()
            await self.release.wait()
            bundle_path.unlink()
            return EnrollmentJobView(
                account_id=account_id,
                job_id="job_bundle_cancel",
                state=EnrollmentJobState.QUEUED,
                created_at="2026-08-10T00:00:00+00:00",
                updated_at="2026-08-10T00:00:00+00:00",
            )

    async def scenario() -> None:
        service = ImportService()
        request = _StreamingRequest((payload,))
        submit_task = asyncio.create_task(
            submit_profile_bundle(
                account_id=account_id,
                request=request,  # type: ignore[arg-type]
                idempotency_key="idem_cancel",
                digest=_digest(payload),
                service=service,  # type: ignore[arg-type]
            )
        )
        await service.entered.wait()
        submit_task.cancel()
        await asyncio.sleep(0)
        assert not submit_task.done()
        service.release.set()
        with pytest.raises(asyncio.CancelledError):
            await submit_task

    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 1024)
    asyncio.run(scenario())

    assert list((tmp_path / "aistudio-profile-imports").iterdir()) == []


def test_profile_bundle_submit_failure_deletes_upload_and_redacts_error(
    monkeypatch,
    tmp_path,
):
    account_id = "acc_" + "4" * 64
    payload = b"encrypted-profile-bundle-submit-failure"

    class ImportService:
        is_closed = False

        async def submit(self, *_args, **_kwargs):
            raise RuntimeError(SECRET)

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 1024)
    with TestClient(_app(object(), profile_import_service=ImportService())) as client:
        response = client.put(
            f"/management/profile-bundles/{account_id}",
            headers={
                "x-management-key": MANAGEMENT_KEY,
                "idempotency-key": "idem_failure",
                "digest": _digest(payload),
                "content-type": "application/octet-stream",
            },
            content=payload,
        )

    assert response.status_code == 500
    assert response.json()["detail"]["type"] == "internal_error"
    assert SECRET not in response.text
    assert list((tmp_path / "aistudio-profile-imports").iterdir()) == []


def test_profile_bundle_rejects_unsafe_idempotency_before_upload(
    monkeypatch,
    tmp_path,
):
    account_id = "acc_" + "5" * 64
    payload = b"encrypted-profile-bundle-unsafe-idempotency"

    class ImportService:
        is_closed = False

        async def submit(self, *_args, **_kwargs):
            raise AssertionError("unsafe idempotency must fail before upload")

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    with TestClient(_app(object(), profile_import_service=ImportService())) as client:
        response = client.put(
            f"/management/profile-bundles/{account_id}",
            headers={
                "x-management-key": MANAGEMENT_KEY,
                "idempotency-key": f"unsafe:{SECRET}",
                "digest": _digest(payload),
                "content-type": "application/octet-stream",
            },
            content=payload,
        )

    assert response.status_code == 400
    assert response.json()["detail"]["type"] == "invalid_request"
    assert SECRET not in response.text
    assert not (tmp_path / "aistudio-profile-imports").exists()


def test_disabled_profile_bundle_service_rejects_before_upload(
    monkeypatch,
    tmp_path,
):
    account_id = "acc_" + "6" * 64
    payload = b"encrypted-profile-bundle-disabled"
    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    runtime_state.profile_import_service = None

    with TestClient(_app(object())) as client:
        response = client.put(
            f"/management/profile-bundles/{account_id}",
            headers={
                "x-management-key": MANAGEMENT_KEY,
                "idempotency-key": "idem_disabled",
                "digest": _digest(payload),
                "content-type": "application/octet-stream",
            },
            content=payload,
        )

    assert response.status_code == 503
    assert response.json()["detail"]["type"] == "management_unavailable"
    assert not (tmp_path / "aistudio-profile-imports").exists()


def test_profile_bundle_digest_mismatch_is_rejected_and_deleted(
    monkeypatch,
    tmp_path,
):
    account_id = "acc_" + "2" * 64
    payload = b"encrypted-profile-bundle-test-payload"

    class ImportService:
        is_closed = False

        async def submit(self, *_args, **_kwargs):
            raise AssertionError("digest mismatch must fail before admission")

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "tmp_dir", str(tmp_path))
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 1024)
    app = _app(object(), profile_import_service=ImportService())
    with TestClient(app) as client:
        response = client.put(
            f"/management/profile-bundles/{account_id}",
            headers={
                "x-management-key": MANAGEMENT_KEY,
                "idempotency-key": "idem_bundle_bad",
                "digest": _digest(b"different"),
                "content-type": "application/octet-stream",
            },
            content=payload,
        )

    assert response.status_code == 400
    assert response.json()["detail"]["type"] == "invalid_request"
    upload_dir = tmp_path / "aistudio-profile-imports"
    assert list(upload_dir.iterdir()) == []


def test_profile_bundle_capabilities_are_non_secret(monkeypatch):
    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "profile_bundle_key", b"k" * 32)
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 123456)
    monkeypatch.setattr(settings, "browser_engine", "chromium")
    monkeypatch.setattr(
        "aistudio_api.api.routes_management._profile_bundle_runtime_fields",
        lambda: ("linux-amd64", "146.0.7680.177.5", "0.5.6"),
    )
    runtime_state.profile_import_service = SimpleNamespace(is_closed=False)
    try:
        with TestClient(_app(object())) as client:
            response = client.get(
                "/management/profile-bundles/capabilities",
                headers={"x-management-key": MANAGEMENT_KEY},
            )
    finally:
        runtime_state.profile_import_service = None

    assert response.status_code == 200
    assert response.json() == {
        "enabled": True,
        "schema": 2,
        "max_bundle_bytes": 123456,
        "browser_engine": "cloakbrowser-chromium",
        "browser_platform": "linux-amd64",
        "browser_version": "146.0.7680.177.5",
        "wrapper_version": "0.5.6",
    }
    assert SECRET not in response.text


def test_profile_bundle_capabilities_disable_non_chromium_without_probe(
    monkeypatch,
):
    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "profile_bundle_key", b"k" * 32)
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 123456)
    monkeypatch.setattr(settings, "browser_engine", "camoufox")
    monkeypatch.setattr(
        "aistudio_api.api.routes_management._profile_bundle_runtime_fields",
        lambda: (_ for _ in ()).throw(
            AssertionError("unsupported engine must not inspect CloakBrowser")
        ),
    )
    runtime_state.profile_import_service = SimpleNamespace(is_closed=False)
    try:
        with TestClient(_app(object())) as client:
            response = client.get(
                "/management/profile-bundles/capabilities",
                headers={"x-management-key": MANAGEMENT_KEY},
            )
    finally:
        runtime_state.profile_import_service = None

    assert response.status_code == 200
    assert response.json() == {
        "enabled": False,
        "schema": 2,
        "max_bundle_bytes": 123456,
        "browser_engine": "cloakbrowser-chromium",
        "browser_platform": None,
        "browser_version": None,
        "wrapper_version": None,
    }


def test_profile_bundle_capabilities_disable_missing_key_without_probe(
    monkeypatch,
):
    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    monkeypatch.setattr(settings, "profile_bundle_key", None)
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 123456)
    monkeypatch.setattr(settings, "browser_engine", "chromium")
    monkeypatch.setattr(
        "aistudio_api.api.routes_management._profile_bundle_runtime_fields",
        lambda: (_ for _ in ()).throw(
            AssertionError("missing key must not inspect CloakBrowser")
        ),
    )
    runtime_state.profile_import_service = SimpleNamespace(is_closed=False)
    try:
        with TestClient(_app(object())) as client:
            response = client.get(
                "/management/profile-bundles/capabilities",
                headers={"x-management-key": MANAGEMENT_KEY},
            )
    finally:
        runtime_state.profile_import_service = None

    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert response.json()["schema"] == 2
    assert response.json()["browser_platform"] is None


def test_payload_repr_redacts_every_secret_field():
    payload = EnrollmentSubmitPayload(
        account_id="acc_safe",
        credentials=EnrollmentCredentialsPayload(
            email=SECRET,
            password=SECRET,
            totp_secret=SECRET,
            recovery_email=SECRET,
        ),
        proxy_url=f"http://user:{SECRET}@proxy.invalid:8080",
    )

    assert SECRET not in repr(payload)


def test_malformed_secret_input_is_not_echoed_by_validation(monkeypatch):
    class Service:
        is_closed = False

    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    with TestClient(_app(Service())) as client:
        response = client.post(
            "/management/enrollments",
            headers={"x-management-key": MANAGEMENT_KEY},
            json={
                "account_id": "acc_safe",
                "credentials": {
                    "email": SECRET,
                    "password": {"malformed_secret": SECRET},
                    "totp_secret": {"malformed_secret": SECRET},
                },
                "proxy_url": {"malformed_secret": SECRET},
            },
        )

    assert response.status_code == 422
    assert response.json() == {
        "detail": {
            "message": "Invalid management request",
            "type": "invalid_request",
        }
    }
    assert SECRET not in response.text


def test_managed_account_inventory_is_opaque_and_reports_runtime_state(monkeypatch):
    class Store:
        def list_accounts(self):
            return [SimpleNamespace(id="acc_safe", email=SECRET, name=SECRET)]

        def get_generation_state(self, account_id):
            assert account_id == "acc_safe"
            return SimpleNamespace(
                active_generation_id="gen_safe",
                candidate_generation_id=None,
                activation_revision=3,
            )

    pool = RuntimePool([RuntimeSlot("acc_safe", "gen_safe", object())])
    runtime_state.runtime_manager = SimpleNamespace(is_closed=False, pool=pool)
    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    app = _app(object())
    app.dependency_overrides[get_account_store] = Store
    try:
        with TestClient(app) as client:
            response = client.get(
                "/management/accounts",
                headers={"x-management-key": MANAGEMENT_KEY},
            )
    finally:
        runtime_state.runtime_manager = None

    assert response.status_code == 200
    assert response.json() == [
        {
            "account_id": "acc_safe",
            "active_generation_id": "gen_safe",
            "candidate_generation_id": None,
            "revision": 3,
            "runtime_status": "ready",
        }
    ]
    assert SECRET not in response.text


def test_inventory_distinguishes_cold_unavailable_and_live_failed(monkeypatch):
    account_ids = ("acc_cold", "acc_unavailable", "acc_failed")

    class Store:
        def list_accounts(self):
            return [SimpleNamespace(id=account_id) for account_id in account_ids]

        def get_generation_state(self, account_id):
            assert account_id in account_ids
            return SimpleNamespace(
                active_generation_id=f"gen_{account_id}",
                candidate_generation_id=None,
                activation_revision=1,
            )

    failed_slot = RuntimeSlot(
        "acc_failed",
        "gen_acc_failed",
        object(),
        state=RuntimeState.FAILED,
    )
    pool = RuntimePool([failed_slot])

    def is_unavailable(account_id, generation):
        assert generation == f"gen_{account_id}"
        return account_id in {"acc_unavailable", "acc_failed"}

    runtime_state.runtime_manager = SimpleNamespace(
        is_closed=False,
        pool=pool,
        is_generation_unavailable=is_unavailable,
    )
    monkeypatch.setattr(settings, "management_key", MANAGEMENT_KEY)
    app = _app(object())
    app.dependency_overrides[get_account_store] = Store
    try:
        with TestClient(app) as client:
            response = client.get(
                "/management/accounts",
                headers={"x-management-key": MANAGEMENT_KEY},
            )
    finally:
        runtime_state.runtime_manager = None

    assert response.status_code == 200
    statuses = {
        item["account_id"]: item["runtime_status"]
        for item in response.json()
    }
    assert statuses == {
        "acc_cold": "cold",
        "acc_unavailable": "unavailable",
        "acc_failed": "failed",
    }
