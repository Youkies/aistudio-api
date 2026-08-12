"""Secret-free management endpoints for persistent-profile enrollment."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from aistudio_api.api.account_status import (
    current_runtime_context,
    resolve_runtime_status,
)
from aistudio_api.api.dependencies import (
    get_account_store,
    get_enrollment_service,
    get_profile_import_service,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.enrollment_service import (
    EnrollmentConflict,
    EnrollmentErrorDetailCode,
    EnrollmentJobNotFound,
    EnrollmentJobView,
    EnrollmentRequest,
    EnrollmentService,
    EnrollmentServiceClosed,
    InvalidEnrollmentRequest,
)
from aistudio_api.application.profile_import_service import ProfileImportService
from aistudio_api.config import settings
from aistudio_api.infrastructure.account.profile_bundle import (
    PROFILE_BUNDLE_SCHEMA,
    current_cloak_runtime_descriptor,
)
from aistudio_api.infrastructure.account.persistent_login import LoginCredentials
from aistudio_api.infrastructure.account.account_store import AccountStore


router = APIRouter(prefix="/management", tags=["management"])


async def _management_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
):
    """Remove Pydantic's echoed ``input`` from management-plane errors.

    FastAPI's default 422 body includes the rejected input value.  On an
    enrollment endpoint that value can be a malformed password, TOTP secret,
    recovery address, or proxy URL.  Return a deliberately static response for
    management and console routes and retain FastAPI's normal diagnostics
    elsewhere.
    """

    if request.url.path.startswith(("/management/", "/admin/")):
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": {
                    "message": "Invalid management request",
                    "type": "invalid_request",
                }
            },
        )
    return await request_validation_exception_handler(request, exc)


def install_management_validation_handler(app: FastAPI) -> None:
    """Install the secret-scrubbing 422 handler on an application."""

    app.add_exception_handler(
        RequestValidationError,
        _management_validation_exception_handler,
    )


class EnrollmentCredentialsPayload(BaseModel):
    email: SecretStr = Field(repr=False)
    password: SecretStr = Field(repr=False)
    totp_secret: SecretStr | None = Field(default=None, repr=False)
    recovery_email: SecretStr | None = Field(default=None, repr=False)
    ui_locale: str | None = None


class EnrollmentSubmitPayload(BaseModel):
    account_id: str
    credentials: EnrollmentCredentialsPayload = Field(repr=False)
    proxy_url: SecretStr | None = Field(default=None, repr=False)


class EnrollmentResultResponse(BaseModel):
    generation_id: str
    revision: int


class EnrollmentJobResponse(BaseModel):
    account_id: str
    job_id: str
    state: str
    created_at: str
    updated_at: str
    result: EnrollmentResultResponse | None = None
    error_code: str | None = None
    error_detail_code: str | None = None


class ManagedAccountResponse(BaseModel):
    account_id: str
    active_generation_id: str | None
    candidate_generation_id: str | None
    revision: int
    runtime_status: str


class ProfileBundleCapabilitiesResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    enabled: bool
    bundle_schema: int = Field(serialization_alias="schema")
    max_bundle_bytes: int
    browser_engine: str
    browser_platform: str | None
    browser_version: str | None
    wrapper_version: str | None


_MANAGED_ACCOUNT_ID_RE = re.compile(r"^acc_[0-9a-f]{64}$")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DIGEST_RE = re.compile(r"^sha-256=([A-Za-z0-9+/]{43}=)$")


def _profile_bundle_runtime_fields() -> tuple[str | None, str | None, str | None]:
    """Return only the non-secret installed runtime contract."""

    try:
        runtime = current_cloak_runtime_descriptor()
        return runtime.platform, runtime.browser_version, runtime.wrapper_version
    except Exception:
        return None, None, None


def _parse_profile_bundle_digest(value: str | None) -> bytes:
    if not isinstance(value, str):
        raise HTTPException(
            400,
            detail={"message": "A SHA-256 bundle digest is required", "type": "invalid_request"},
        )
    match = _DIGEST_RE.fullmatch(value.strip())
    if match is None:
        raise HTTPException(
            400,
            detail={"message": "The bundle digest is invalid", "type": "invalid_request"},
        )
    try:
        decoded = base64.b64decode(match.group(1), validate=True)
    except (TypeError, ValueError):
        decoded = b""
    if len(decoded) != hashlib.sha256().digest_size:
        raise HTTPException(
            400,
            detail={"message": "The bundle digest is invalid", "type": "invalid_request"},
        )
    return decoded


def _write_all(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


async def _run_fd_operation_cancellation_safe(operation, *args) -> None:
    """Finish an in-flight thread operation before its descriptor is closed."""

    operation_task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        await asyncio.shield(operation_task)
    except asyncio.CancelledError:
        # ``to_thread`` cannot stop a running filesystem call.  Closing the
        # descriptor while that thread is still writing risks a write through a
        # subsequently-reused descriptor number, so join it before cleanup.
        await asyncio.gather(operation_task, return_exceptions=True)
        raise


def _discard_profile_bundle_upload(
    descriptor: int | None,
    path: Path | None,
) -> None:
    if descriptor is not None:
        try:
            os.close(descriptor)
        except OSError:
            pass
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


async def _receive_encrypted_profile_bundle(
    request: Request,
    *,
    expected_digest: bytes,
    maximum_bytes: int,
) -> Path:
    content_type = (request.headers.get("content-type") or "").partition(";")[0].strip().lower()
    if content_type != "application/octet-stream":
        raise HTTPException(
            415,
            detail={"message": "Profile bundles require application/octet-stream", "type": "unsupported_media_type"},
        )
    content_encoding = (request.headers.get("content-encoding") or "identity").strip().lower()
    if content_encoding not in {"", "identity"}:
        raise HTTPException(
            415,
            detail={"message": "Encoded profile uploads are not supported", "type": "unsupported_media_type"},
        )
    raw_length = request.headers.get("content-length")
    if raw_length is not None:
        try:
            declared_length = int(raw_length)
        except ValueError:
            declared_length = -1
        if declared_length <= 0 or declared_length > maximum_bytes:
            raise HTTPException(
                413,
                detail={"message": "Profile bundle size is invalid", "type": "payload_too_large"},
            )

    descriptor: int | None = None
    path: Path | None = None
    try:
        upload_dir = Path(settings.tmp_dir).resolve() / "aistudio-profile-imports"
        upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if upload_dir.is_symlink() or not upload_dir.is_dir():
            raise OSError
        os.chmod(upload_dir, 0o700)
        descriptor, raw_path = tempfile.mkstemp(
            prefix="bundle-",
            suffix=".enc",
            dir=upload_dir,
        )
        path = Path(raw_path)
        os.fchmod(descriptor, 0o600)
    except (OSError, RuntimeError, ValueError):
        _discard_profile_bundle_upload(descriptor, path)
        raise HTTPException(
            503,
            detail={"message": "Profile bundle storage is unavailable", "type": "management_unavailable"},
        ) from None

    assert descriptor is not None
    assert path is not None
    size = 0
    digest = hashlib.sha256()
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            size += len(chunk)
            if size > maximum_bytes:
                raise HTTPException(
                    413,
                    detail={"message": "Profile bundle is too large", "type": "payload_too_large"},
                )
            digest.update(chunk)
            await _run_fd_operation_cancellation_safe(
                _write_all,
                descriptor,
                chunk,
            )
        if size == 0:
            raise HTTPException(
                400,
                detail={"message": "Profile bundle is empty", "type": "invalid_request"},
            )
        await _run_fd_operation_cancellation_safe(os.fsync, descriptor)
    except BaseException:
        _discard_profile_bundle_upload(descriptor, path)
        raise
    else:
        try:
            os.close(descriptor)
        except OSError:
            _discard_profile_bundle_upload(None, path)
            raise HTTPException(
                503,
                detail={"message": "Profile bundle storage is unavailable", "type": "management_unavailable"},
            ) from None

    if not hmac.compare_digest(digest.digest(), expected_digest):
        _discard_profile_bundle_upload(None, path)
        raise HTTPException(
            400,
            detail={"message": "Profile bundle digest does not match", "type": "invalid_request"},
        )
    return path


def _secret_value(value: SecretStr | None) -> str | None:
    if value is None:
        return None
    revealed = value.get_secret_value()
    return revealed or None


def _to_response(job: EnrollmentJobView) -> EnrollmentJobResponse:
    result = None
    if job.result is not None:
        result = EnrollmentResultResponse(
            generation_id=job.result.generation_id,
            revision=job.result.revision,
        )
    try:
        error_detail = job.error_detail_code
    except Exception:
        error_detail = None
    return EnrollmentJobResponse(
        account_id=job.account_id,
        job_id=job.job_id,
        state=job.state.value,
        created_at=job.created_at,
        updated_at=job.updated_at,
        result=result,
        error_code=None if job.error_code is None else job.error_code.value,
        error_detail_code=(
            error_detail.value
            if type(error_detail) is EnrollmentErrorDetailCode
            else None
        ),
    )


def _management_error(exc: Exception) -> HTTPException:
    if isinstance(exc, InvalidEnrollmentRequest):
        return HTTPException(
            400,
            detail={"message": "Invalid enrollment request", "type": "invalid_request"},
        )
    if isinstance(exc, EnrollmentConflict):
        return HTTPException(
            409,
            detail={"message": "Enrollment conflicts with active work", "type": "conflict"},
        )
    if isinstance(exc, EnrollmentJobNotFound):
        return HTTPException(
            404,
            detail={"message": "Enrollment job was not found", "type": "not_found"},
        )
    if isinstance(exc, EnrollmentServiceClosed):
        return HTTPException(
            503,
            detail={"message": "Enrollment service is unavailable", "type": "management_unavailable"},
        )
    return HTTPException(
        500,
        detail={"message": "Enrollment operation failed", "type": "internal_error"},
    )


@router.post(
    "/enrollments",
    response_model=EnrollmentJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_enrollment(
    payload: EnrollmentSubmitPayload,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    service: EnrollmentService = Depends(get_enrollment_service),
) -> EnrollmentJobResponse:
    """Queue credentials transiently; no credential field is persisted by the job service."""

    email = _secret_value(payload.credentials.email)
    password = _secret_value(payload.credentials.password)
    if email is None or password is None:
        raise HTTPException(
            400,
            detail={"message": "Email and password are required", "type": "invalid_request"},
        )
    credentials = LoginCredentials(
        email=email,
        password=password,
        totp_secret=_secret_value(payload.credentials.totp_secret),
        recovery_email=_secret_value(payload.credentials.recovery_email),
        ui_locale=payload.credentials.ui_locale,
    )
    try:
        job = await service.submit(
            EnrollmentRequest(
                account_id=payload.account_id,
                credentials=credentials,
                proxy_url=_secret_value(payload.proxy_url),
            ),
            idempotency_key=idempotency_key,
        )
    except Exception as exc:
        raise _management_error(exc) from None
    return _to_response(job)


@router.get("/accounts", response_model=list[ManagedAccountResponse])
async def list_managed_accounts(
    store: AccountStore = Depends(get_account_store),
) -> list[ManagedAccountResponse]:
    """Return opaque generation/runtime state without identity metadata."""

    manager, pool = current_runtime_context()

    output: list[ManagedAccountResponse] = []
    try:
        accounts = store.list_accounts()
    except Exception:
        raise HTTPException(
            500,
            detail={"message": "Account inventory failed", "type": "internal_error"},
        ) from None
    for account in accounts:
        try:
            generation = store.get_generation_state(account.id)
            if generation is None:
                raise ValueError("missing generation state")
            active_id = generation.active_generation_id
            runtime_status = resolve_runtime_status(
                account.id,
                active_id,
                manager=manager,
                pool=pool,
            )
            output.append(
                ManagedAccountResponse(
                    account_id=account.id,
                    active_generation_id=active_id,
                    candidate_generation_id=generation.candidate_generation_id,
                    revision=generation.activation_revision,
                    runtime_status=runtime_status,
                )
            )
        except Exception:
            output.append(
                ManagedAccountResponse(
                    account_id=account.id,
                    active_generation_id=None,
                    candidate_generation_id=None,
                    revision=0,
                    runtime_status="invalid",
                )
            )
    return output


@router.get(
    "/profile-bundles/capabilities",
    response_model=ProfileBundleCapabilitiesResponse,
)
async def profile_bundle_capabilities() -> ProfileBundleCapabilitiesResponse:
    platform = browser_version = wrapper_version = None
    if (
        settings.profile_bundle_key is not None
        and settings.browser_engine == "chromium"
    ):
        platform, browser_version, wrapper_version = (
            _profile_bundle_runtime_fields()
        )
    service = runtime_state.profile_import_service
    enabled = bool(
        settings.profile_bundle_key is not None
        and settings.browser_engine == "chromium"
        and service is not None
        and not getattr(service, "is_closed", False)
        and platform is not None
        and browser_version is not None
        and wrapper_version is not None
    )
    return ProfileBundleCapabilitiesResponse(
        enabled=enabled,
        bundle_schema=PROFILE_BUNDLE_SCHEMA,
        max_bundle_bytes=settings.profile_bundle_max_bytes,
        browser_engine="cloakbrowser-chromium",
        browser_platform=platform,
        browser_version=browser_version,
        wrapper_version=wrapper_version,
    )


@router.put(
    "/profile-bundles/{account_id}",
    response_model=EnrollmentJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_profile_bundle(
    account_id: str,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    digest: str | None = Header(default=None, alias="Digest"),
    service: ProfileImportService = Depends(get_profile_import_service),
) -> EnrollmentJobResponse:
    """Stream one already-encrypted bundle into an isolated import job."""

    if _MANAGED_ACCOUNT_ID_RE.fullmatch(account_id) is None:
        raise HTTPException(
            400,
            detail={"message": "Invalid managed account ID", "type": "invalid_request"},
        )
    if (
        not isinstance(idempotency_key, str)
        or _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key.strip()) is None
    ):
        raise HTTPException(
            400,
            detail={"message": "Idempotency-Key is invalid", "type": "invalid_request"},
        )
    expected_digest = _parse_profile_bundle_digest(digest)
    bundle_path = await _receive_encrypted_profile_bundle(
        request,
        expected_digest=expected_digest,
        maximum_bytes=settings.profile_bundle_max_bytes,
    )
    try:
        submission_task = asyncio.create_task(
            service.submit(
                account_id,
                bundle_path,
                idempotency_key=idempotency_key.strip(),
            )
        )
    except Exception as exc:
        _discard_profile_bundle_upload(None, bundle_path)
        raise _management_error(exc) from None
    try:
        job = await asyncio.shield(submission_task)
    except asyncio.CancelledError:
        # Admission is an ownership handoff.  Resolve the shielded operation so
        # cancellation cannot leave an unowned encrypted file, while never
        # deleting a file after the service has accepted it.
        await asyncio.gather(submission_task, return_exceptions=True)
        if submission_task.cancelled() or submission_task.exception() is not None:
            _discard_profile_bundle_upload(None, bundle_path)
        raise
    except Exception as exc:
        _discard_profile_bundle_upload(None, bundle_path)
        raise _management_error(exc) from None
    return _to_response(job)


@router.get(
    "/profile-bundles",
    response_model=list[EnrollmentJobResponse],
)
async def list_profile_bundle_jobs(
    service: ProfileImportService = Depends(get_profile_import_service),
) -> list[EnrollmentJobResponse]:
    try:
        jobs = await service.list_jobs()
    except Exception as exc:
        raise _management_error(exc) from None
    return [_to_response(job) for job in jobs]


@router.get(
    "/profile-bundles/{job_id}",
    response_model=EnrollmentJobResponse,
)
async def get_profile_bundle_job(
    job_id: str,
    service: ProfileImportService = Depends(get_profile_import_service),
) -> EnrollmentJobResponse:
    try:
        job = await service.get_status(job_id)
    except Exception as exc:
        raise _management_error(exc) from None
    return _to_response(job)


@router.post(
    "/profile-bundles/{job_id}/cancel",
    response_model=EnrollmentJobResponse,
)
async def cancel_profile_bundle_job(
    job_id: str,
    service: ProfileImportService = Depends(get_profile_import_service),
) -> EnrollmentJobResponse:
    try:
        job = await service.cancel(job_id)
    except Exception as exc:
        raise _management_error(exc) from None
    return _to_response(job)


@router.get("/enrollments", response_model=list[EnrollmentJobResponse])
async def list_enrollments(
    service: EnrollmentService = Depends(get_enrollment_service),
) -> list[EnrollmentJobResponse]:
    try:
        jobs = await service.list_jobs()
    except Exception as exc:
        raise _management_error(exc) from None
    return [_to_response(job) for job in jobs]


@router.get("/enrollments/{job_id}", response_model=EnrollmentJobResponse)
async def get_enrollment(
    job_id: str,
    service: EnrollmentService = Depends(get_enrollment_service),
) -> EnrollmentJobResponse:
    try:
        job = await service.get_status(job_id)
    except Exception as exc:
        raise _management_error(exc) from None
    return _to_response(job)


@router.post(
    "/enrollments/{job_id}/cancel",
    response_model=EnrollmentJobResponse,
)
async def cancel_enrollment(
    job_id: str,
    service: EnrollmentService = Depends(get_enrollment_service),
) -> EnrollmentJobResponse:
    try:
        job = await service.cancel(job_id)
    except Exception as exc:
        raise _management_error(exc) from None
    return _to_response(job)


__all__ = ["install_management_validation_handler", "router"]
