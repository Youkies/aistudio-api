"""In-memory coordination for safe persistent-profile enrollment.

The coordinator intentionally persists no job document and no credential
envelope.  Login credentials and plaintext proxy URLs exist only in the
coroutine created for a submitted job.  A producer that needs restart recovery
must keep a durable outbox outside this service and resubmit after restart.

At most ``max_concurrency`` jobs may enter ``ProfileProvisioner.provision`` at
once.  Registration and encrypted proxy preparation happen before that gate,
so a large producer batch can remain queued without launching a browser per
account.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import inspect
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol, TypeAlias
from urllib.parse import urlsplit

from aistudio_api.application.profile_provisioner import (
    InvalidProvisionRequest,
    ProfileActivationConflict,
    ProfileLoginFailed,
    ProfileLoginErrorDetailCode,
    ProfileLoginManualAttention,
    ProfileLoginRetryableFailed,
    ProfileProjectAuthorizationRequired,
    ProfileProbeFailed,
    ProfileProvisionError,
    ProfileProvisionResult,
    ProfileProvisioner,
)
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.identity import (
    InvalidAccountIdentity,
    derive_managed_account_id,
)
from aistudio_api.infrastructure.account.persistent_login import LoginCredentials
from aistudio_api.infrastructure.account.proxy_vault import ProxyVault
from aistudio_api.infrastructure.browser.proxy_forwarder import (
    AuthenticatedProxyForwarder,
)


RESTART_RECOVERY_POLICY = "durable_producer_must_resubmit"
DEFAULT_MAX_CONCURRENCY = 1
MAX_ENROLLMENT_CONCURRENCY = 5
DEFAULT_MAX_HISTORY = 4096

_OPAQUE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class EnrollmentServiceError(RuntimeError):
    """Base class for sanitized enrollment coordination errors."""


class InvalidEnrollmentRequest(EnrollmentServiceError, ValueError):
    """A public request invariant was invalid."""


class EnrollmentConflict(EnrollmentServiceError):
    """An account or idempotency key already belongs to another job."""


class EnrollmentJobNotFound(EnrollmentServiceError, LookupError):
    """No in-memory job exists for the requested opaque job ID."""


class EnrollmentServiceClosed(EnrollmentServiceError):
    """New work was submitted after coordinator shutdown began."""


class EnrollmentJobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TERMINAL_STATES: frozenset[EnrollmentJobState] = frozenset(
    {
        EnrollmentJobState.SUCCEEDED,
        EnrollmentJobState.FAILED,
        EnrollmentJobState.CANCELLED,
    }
)


class EnrollmentErrorCode(str, Enum):
    """Static failure categories safe to expose through a management API."""

    ACCOUNT_REGISTRATION_FAILED = "account_registration_failed"
    PROXY_VAULT_UNAVAILABLE = "proxy_vault_unavailable"
    PROXY_STORAGE_FAILED = "proxy_storage_failed"
    PROXY_FORWARDER_SETUP_FAILED = "proxy_forwarder_setup_failed"
    PROXY_FORWARDER_CLOSE_FAILED = "proxy_forwarder_close_failed"
    LOGIN_FAILED = "login_failed"
    LOGIN_RETRYABLE = "login_retryable"
    MANUAL_ATTENTION = "manual_attention"
    PROJECT_API_KEY_REQUIRED = "project_api_key_required"
    PROBE_FAILED = "probe_failed"
    SOURCE_READINESS_BLOCKED = "source_readiness_blocked"
    ACTIVATION_CONFLICT = "activation_conflict"
    INVALID_PROVISION_REQUEST = "invalid_provision_request"
    PROVISION_FAILED = "provision_failed"
    INTERNAL_ERROR = "internal_error"


_ENROLLMENT_LOGIN_STEP_KINDS = (
    "choose_account",
    "selection",
    "manual",
    "phone",
    "email",
    "password",
    "recovery_email",
    "otp",
    "unknown",
)
_ENROLLMENT_LOGIN_RETRYABLE_STAGE_PREFIXES = (
    "browser_launch",
    "auth_seed",
    "auth_seed_identity_probe",
    "auth_seed_cleanup",
    "google_login",
    "aistudio_entry",
    "identity_probe",
    "storage_export",
    "login_navigation",
    "login_step_detection",
    "login_blocker_detection",
    *(f"login_{kind}_submission" for kind in _ENROLLMENT_LOGIN_STEP_KINDS),
    "login_step_transition",
    "aistudio_navigation",
)
_ENROLLMENT_LOGIN_MANUAL_DETAIL_VALUES = frozenset(
    {
        "account_chooser_unavailable",
        "verification_method_unavailable",
        "manual_challenge",
        "phone_verification",
        "recovery_email_required",
        "one_time_code_required",
        "totp_required",
        "unsupported_login_step",
        "captcha",
        "terms_confirmation_required",
        "project_api_key_required",
    }
)
_ENROLLMENT_LOGIN_FAILED_DETAIL_VALUES = frozenset(
    {
        "credentials_invalid",
        "account_not_found",
        "credentials_rejected",
        "signin_failed",
        "unsupported_region",
        "identity_mismatch",
    }
)
_ENROLLMENT_LOGIN_RETRYABLE_DETAIL_VALUES = frozenset(
    {
        "auth_seed_cleanup_failed",
        "profile_cleanup_failed",
        "login_failed",
        "login_timeout",
        "session_not_authenticated",
        "identity_unverified",
        "login_password_successor_visible",
        "login_email_value_missing",
        "login_email_next_disabled",
        "login_email_stalled",
    }
    | {
        f"{stage}_{suffix}"
        for stage in _ENROLLMENT_LOGIN_RETRYABLE_STAGE_PREFIXES
        for suffix in ("failed", "timeout")
    }
    | {
        f"login_{kind}_{suffix}"
        for kind in _ENROLLMENT_LOGIN_STEP_KINDS
        for suffix in ("stalled", "form_unavailable")
    }
)
_ENROLLMENT_LOGIN_ERROR_DETAIL_VALUES = frozenset(
    _ENROLLMENT_LOGIN_MANUAL_DETAIL_VALUES
    | _ENROLLMENT_LOGIN_FAILED_DETAIL_VALUES
    | _ENROLLMENT_LOGIN_RETRYABLE_DETAIL_VALUES
)
_ENROLLMENT_ERROR_DETAIL_VALUES = frozenset(
    _ENROLLMENT_LOGIN_ERROR_DETAIL_VALUES
    | {"restarted_profile_probe_generate_botguard_failed"}
)

EnrollmentErrorDetailCode = Enum(
    "EnrollmentErrorDetailCode",
    {value.upper(): value for value in sorted(_ENROLLMENT_ERROR_DETAIL_VALUES)},
    type=str,
    module=__name__,
)

_PROFILE_TO_ENROLLMENT_ERROR_DETAIL = {
    ProfileLoginErrorDetailCode(value): EnrollmentErrorDetailCode(value)
    for value in _ENROLLMENT_LOGIN_ERROR_DETAIL_VALUES
}
_ENROLLMENT_ERROR_DETAILS_BY_ERROR_CODE = {
    EnrollmentErrorCode.MANUAL_ATTENTION: frozenset(
        EnrollmentErrorDetailCode(value)
        for value in _ENROLLMENT_LOGIN_MANUAL_DETAIL_VALUES
        if value != "project_api_key_required"
    ),
    EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED: frozenset(
        {EnrollmentErrorDetailCode.PROJECT_API_KEY_REQUIRED}
    ),
    EnrollmentErrorCode.LOGIN_RETRYABLE: frozenset(
        EnrollmentErrorDetailCode(value)
        for value in _ENROLLMENT_LOGIN_RETRYABLE_DETAIL_VALUES
    ),
    EnrollmentErrorCode.LOGIN_FAILED: frozenset(
        EnrollmentErrorDetailCode(value)
        for value in _ENROLLMENT_LOGIN_FAILED_DETAIL_VALUES
    ),
    EnrollmentErrorCode.PROBE_FAILED: frozenset(
        {
            EnrollmentErrorDetailCode.RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        }
    ),
}


@dataclass(frozen=True, slots=True)
class EnrollmentRequest:
    """Validated opaque identity plus transient authentication material."""

    account_id: str
    credentials: LoginCredentials = field(repr=False)
    proxy_url: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _validate_opaque_id(self.account_id, kind="account_id")
        if not isinstance(self.credentials, LoginCredentials):
            raise InvalidEnrollmentRequest("LoginCredentials are required")
        if self.proxy_url is not None and not isinstance(self.proxy_url, str):
            raise InvalidEnrollmentRequest("proxy_url must be a string or null")


@dataclass(frozen=True, slots=True)
class EnrollmentResult:
    generation_id: str
    revision: int


@dataclass(frozen=True, slots=True)
class EnrollmentJobView:
    """The complete and deliberately non-secret public job representation."""

    account_id: str
    job_id: str
    state: EnrollmentJobState
    created_at: str
    updated_at: str
    result: EnrollmentResult | None = None
    error_code: EnrollmentErrorCode | None = None
    error_detail_code: EnrollmentErrorDetailCode | None = None

    def __post_init__(self) -> None:
        allowed_details = (
            _ENROLLMENT_ERROR_DETAILS_BY_ERROR_CODE.get(
                self.error_code,
                frozenset(),
            )
            if self.state is EnrollmentJobState.FAILED
            else frozenset()
        )
        if (
            type(self.error_detail_code) is not EnrollmentErrorDetailCode
            or self.error_detail_code not in allowed_details
        ):
            object.__setattr__(self, "error_detail_code", None)


@dataclass(slots=True)
class _JobRecord:
    account_id: str
    job_id: str
    state: EnrollmentJobState
    created_at: str
    updated_at: str
    result: EnrollmentResult | None = None
    error_code: EnrollmentErrorCode | None = None
    error_detail_code: EnrollmentErrorDetailCode | None = None

    def snapshot(self) -> EnrollmentJobView:
        return EnrollmentJobView(
            account_id=self.account_id,
            job_id=self.job_id,
            state=self.state,
            created_at=self.created_at,
            updated_at=self.updated_at,
            result=self.result,
            error_code=self.error_code,
            error_detail_code=self.error_detail_code,
        )


@dataclass(frozen=True, slots=True)
class _IdempotencyRecord:
    account_id: str
    job_id: str


class _JobFailure(RuntimeError):
    """Internal control flow carrying only static public error categories."""

    def __init__(
        self,
        error_code: EnrollmentErrorCode,
        error_detail_code: EnrollmentErrorDetailCode | None = None,
    ) -> None:
        self.error_code = error_code
        allowed_details = _ENROLLMENT_ERROR_DETAILS_BY_ERROR_CODE.get(
            error_code,
            frozenset(),
        )
        self.error_detail_code = (
            error_detail_code
            if type(error_detail_code) is EnrollmentErrorDetailCode
            and error_detail_code in allowed_details
            else None
        )
        super().__init__(error_code.value)


class _Forwarder(Protocol):
    @property
    def browser_proxy_url(self) -> str: ...

    def start(self) -> object: ...

    def close(self) -> object: ...


ForwarderFactoryResult: TypeAlias = _Forwarder | Awaitable[_Forwarder]
ForwarderFactory: TypeAlias = Callable[[str], ForwarderFactoryResult]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_opaque_id(value: object, *, kind: str) -> str:
    if not isinstance(value, str) or not _OPAQUE_ID_PATTERN.fullmatch(value):
        raise InvalidEnrollmentRequest(
            f"{kind} must be a bounded, safe opaque identifier"
        )
    return value


def _fingerprint_key(account_id: str) -> str:
    payload = b"aistudio.enrollment.fingerprint.v1\x00" + account_id.encode(
        "ascii"
    )
    return f"fp_{hashlib.sha256(payload).hexdigest()}"


def _proxy_ref(account_id: str, proxy_url: str) -> str:
    # Include the endpoint digest so changing a proxy cannot silently mutate the
    # meaning of a proxy_ref already recorded by an older active generation.
    payload = (
        b"aistudio.enrollment.proxy.v1\x00"
        + account_id.encode("ascii")
        + b"\x00"
        + proxy_url.encode("utf-8")
    )
    return f"px_{hashlib.sha256(payload).hexdigest()}"


def _requires_proxy_forwarder(proxy_url: str) -> bool:
    """Return whether browser-safe loopback credential adaptation is required."""

    try:
        parsed = urlsplit(proxy_url)
        _ = parsed.port
    except (TypeError, ValueError, UnicodeError):
        raise _JobFailure(
            EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED
        ) from None
    scheme = parsed.scheme.lower()
    has_credentials = parsed.username is not None or parsed.password is not None
    if scheme == "https" and has_credentials:
        # The local adapter intentionally implements HTTP and SOCKS5 upstreams;
        # never downgrade a credentialed TLS proxy endpoint.
        raise _JobFailure(EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED)
    if scheme not in {"http", "https", "socks5"}:
        raise _JobFailure(EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED)
    return has_credentials


def _validate_browser_proxy_url(proxy_url: object) -> None:
    """Fail closed if an injected adapter exposes anything but loopback HTTP."""

    if not isinstance(proxy_url, str):
        raise ValueError("forwarder returned an invalid browser endpoint")
    try:
        parsed = urlsplit(proxy_url)
        port = parsed.port
        host = parsed.hostname
        is_loopback = bool(
            host is not None
            and (
                host.casefold() == "localhost"
                or ipaddress.ip_address(host).is_loopback
            )
        )
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("forwarder returned an invalid browser endpoint") from None
    if (
        parsed.scheme.lower() != "http"
        or parsed.username is not None
        or parsed.password is not None
        or port is None
        or not is_loopback
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("forwarder returned an invalid browser endpoint")


async def _close_forwarder_cancellation_safe(forwarder: _Forwarder) -> None:
    close = getattr(forwarder, "close", None)
    if close is None:
        close = getattr(forwarder, "aclose", None)
    if close is None:
        raise TypeError("forwarder has no close operation")
    result = close()
    if not inspect.isawaitable(result):
        return

    close_task = asyncio.ensure_future(result)
    try:
        await asyncio.shield(close_task)
    except asyncio.CancelledError:
        await asyncio.gather(close_task, return_exceptions=True)
        raise


class EnrollmentService:
    """Coordinate transient enrollment jobs without persisting their secrets."""

    def __init__(
        self,
        store: AccountStore,
        provisioner: ProfileProvisioner,
        *,
        proxy_vault: ProxyVault | None = None,
        forwarder_factory: ForwarderFactory = AuthenticatedProxyForwarder,
        identity_key: bytes | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        max_history: int = DEFAULT_MAX_HISTORY,
        capacity_gate: asyncio.Semaphore | None = None,
    ) -> None:
        if (
            isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or not 1 <= max_concurrency <= MAX_ENROLLMENT_CONCURRENCY
        ):
            raise ValueError(
                "max_concurrency must be an integer between 1 and 5"
            )
        if (
            isinstance(max_history, bool)
            or not isinstance(max_history, int)
            or max_history < 1
        ):
            raise ValueError("max_history must be a positive integer")
        if capacity_gate is not None and not isinstance(
            capacity_gate,
            asyncio.Semaphore,
        ):
            raise TypeError("capacity_gate must be an asyncio.Semaphore or null")
        self._store = store
        self._provisioner = provisioner
        self._proxy_vault = proxy_vault
        if not callable(forwarder_factory):
            raise TypeError("forwarder_factory must be callable")
        self._forwarder_factory = forwarder_factory
        if identity_key is not None and (
            not isinstance(identity_key, bytes) or len(identity_key) != 32
        ):
            raise ValueError("identity_key must contain exactly 32 bytes")
        self._identity_key = identity_key
        self._max_concurrency = max_concurrency
        self._max_history = max_history
        # Credential enrollment and encrypted Profile import share this gate in
        # the application lifespan so two management paths cannot silently use
        # more browser/license seats than AISTUDIO_ENROLLMENT_CONCURRENCY.
        self._semaphore = capacity_gate or asyncio.Semaphore(max_concurrency)
        self._lock = asyncio.Lock()
        self._jobs: dict[str, _JobRecord] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._active_by_account: dict[str, str] = {}
        self._idempotency: dict[str, _IdempotencyRecord] = {}
        self._idempotency_by_job: dict[str, str] = {}
        self._closed = False
        self._shutdown_task: asyncio.Task[None] | None = None

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(max_concurrency={self._max_concurrency}, "
            f"max_history={self._max_history}, jobs={len(self._jobs)}, "
            f"closed={self._closed})"
        )

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def max_history(self) -> int:
        return self._max_history

    async def __aenter__(self) -> "EnrollmentService":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        await self.shutdown()
        return False

    async def submit(
        self,
        request: EnrollmentRequest,
        *,
        idempotency_key: str | None = None,
    ) -> EnrollmentJobView:
        """Queue one job and return immediately without persisting its inputs."""

        if not isinstance(request, EnrollmentRequest):
            raise InvalidEnrollmentRequest("EnrollmentRequest is required")
        if idempotency_key is not None:
            _validate_opaque_id(idempotency_key, kind="idempotency_key")
        self._verify_request_identity(request)

        async with self._lock:
            if self._closed:
                raise EnrollmentServiceClosed("enrollment service is closed")

            if idempotency_key is not None:
                existing_key = self._idempotency.get(idempotency_key)
                if existing_key is not None:
                    if existing_key.account_id != request.account_id:
                        raise EnrollmentConflict(
                            "idempotency key belongs to another enrollment"
                        )
                    return self._jobs[existing_key.job_id].snapshot()

            active_job_id = self._active_by_account.get(request.account_id)
            if active_job_id is not None:
                active_job = self._jobs[active_job_id]
                if active_job.state not in _TERMINAL_STATES:
                    raise EnrollmentConflict(
                        "an enrollment is already active for this account"
                    )
                self._active_by_account.pop(request.account_id, None)

            job_id = self._new_job_id()
            now = _utc_now()
            record = _JobRecord(
                account_id=request.account_id,
                job_id=job_id,
                state=EnrollmentJobState.QUEUED,
                created_at=now,
                updated_at=now,
            )
            self._jobs[job_id] = record
            self._active_by_account[request.account_id] = job_id
            if idempotency_key is not None:
                self._idempotency[idempotency_key] = _IdempotencyRecord(
                    account_id=request.account_id,
                    job_id=job_id,
                )
                self._idempotency_by_job[job_id] = idempotency_key

            try:
                task = asyncio.create_task(
                    self._run_job(
                        job_id=job_id,
                        account_id=request.account_id,
                        credentials=request.credentials,
                        proxy_url=request.proxy_url,
                    ),
                    name=f"enrollment:{job_id}",
                )
            except BaseException:
                self._jobs.pop(job_id, None)
                self._active_by_account.pop(request.account_id, None)
                if idempotency_key is not None:
                    self._idempotency.pop(idempotency_key, None)
                    self._idempotency_by_job.pop(job_id, None)
                raise
            self._tasks[job_id] = task
            task.add_done_callback(
                lambda completed, key=job_id: self._forget_task(key, completed)
            )
            self._prune_history_locked()
            return record.snapshot()

    def _verify_request_identity(self, request: EnrollmentRequest) -> None:
        """Reject producer/server key drift before launching a login browser."""

        if self._identity_key is None:
            return
        try:
            derived = derive_managed_account_id(
                request.credentials.email,
                self._identity_key,
            )
        except InvalidAccountIdentity:
            raise InvalidEnrollmentRequest(
                "account identity does not match enrollment"
            ) from None
        if not hmac.compare_digest(derived, request.account_id):
            raise InvalidEnrollmentRequest(
                "account identity does not match enrollment"
            )

    async def get_status(self, job_id: str) -> EnrollmentJobView:
        _validate_opaque_id(job_id, kind="job_id")
        async with self._lock:
            return self._require_job(job_id).snapshot()

    async def status(self, job_id: str) -> EnrollmentJobView:
        """Alias for callers that prefer a terse management API dependency."""

        return await self.get_status(job_id)

    async def list_jobs(self) -> tuple[EnrollmentJobView, ...]:
        async with self._lock:
            return tuple(record.snapshot() for record in self._jobs.values())

    async def cancel(self, job_id: str) -> EnrollmentJobView:
        _validate_opaque_id(job_id, kind="job_id")
        async with self._lock:
            record = self._require_job(job_id)
            if record.state in _TERMINAL_STATES:
                return record.snapshot()
            task = self._tasks.get(job_id)

        # Request cancellation synchronously before yielding to the cleanup
        # task; otherwise a fast provisioner could finish between these steps.
        if task is not None and not task.done():
            task.cancel()

        cleanup = asyncio.create_task(self._cancel_and_finalize(job_id, task))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await asyncio.gather(cleanup, return_exceptions=True)
            raise
        return await self.get_status(job_id)

    async def shutdown(self) -> None:
        """Cancel queued/running jobs and await their secret-bearing tasks."""

        if self._shutdown_task is None:
            # Close admission synchronously before yielding to the cleanup
            # task, so a concurrent submit cannot slip into a shutdown gap.
            self._closed = True
            self._shutdown_task = asyncio.create_task(self._shutdown_once())
        try:
            await asyncio.shield(self._shutdown_task)
        except asyncio.CancelledError:
            await asyncio.gather(self._shutdown_task, return_exceptions=True)
            raise

    async def _run_job(
        self,
        *,
        job_id: str,
        account_id: str,
        credentials: LoginCredentials,
        proxy_url: str | None,
    ) -> None:
        terminal_state = EnrollmentJobState.FAILED
        terminal_result: EnrollmentResult | None = None
        terminal_error: EnrollmentErrorCode | None = (
            EnrollmentErrorCode.INTERNAL_ERROR
        )
        terminal_error_detail: EnrollmentErrorDetailCode | None = None
        was_cancelled = False
        try:
            self._ensure_anonymous_account(account_id)
            proxy_ref = self._prepare_proxy(account_id, proxy_url)

            async with self._semaphore:
                if not await self._mark_running(job_id):
                    return
                try:
                    provision_result = await self._provision_with_proxy(
                        account_id=account_id,
                        credentials=credentials,
                        stable_fingerprint_key=_fingerprint_key(account_id),
                        proxy_ref=proxy_ref,
                        proxy_url=proxy_url,
                    )
                except asyncio.CancelledError:
                    raise
                except _JobFailure:
                    raise
                except Exception as exc:
                    error_code, error_detail_code = _classify_provision_error(exc)
                    raise _JobFailure(
                        error_code,
                        error_detail_code,
                    ) from None

            terminal_result = _public_result(account_id, provision_result)
            terminal_state = EnrollmentJobState.SUCCEEDED
            terminal_error = None
            terminal_error_detail = None
        except asyncio.CancelledError:
            terminal_state = EnrollmentJobState.CANCELLED
            terminal_result = None
            terminal_error = None
            terminal_error_detail = None
            was_cancelled = True
        except _JobFailure as exc:
            terminal_state = EnrollmentJobState.FAILED
            terminal_result = None
            terminal_error = exc.error_code
            terminal_error_detail = exc.error_detail_code
        except Exception:
            terminal_state = EnrollmentJobState.FAILED
            terminal_result = None
            terminal_error = EnrollmentErrorCode.INTERNAL_ERROR
            terminal_error_detail = None
        finally:
            # Terminal state must never become observable while this task frame
            # still owns plaintext login or proxy material.
            credentials = None  # type: ignore[assignment]
            proxy_url = None

        await self._finish_cancellation_safe(
            job_id,
            state=terminal_state,
            result=terminal_result,
            error_code=terminal_error,
            error_detail_code=terminal_error_detail,
        )
        if was_cancelled:
            raise asyncio.CancelledError

    async def _provision_with_proxy(
        self,
        *,
        account_id: str,
        credentials: LoginCredentials,
        stable_fingerprint_key: str,
        proxy_ref: str | None,
        proxy_url: str | None,
    ) -> ProfileProvisionResult:
        """Keep a credential adapter alive for login and every fresh probe."""

        forwarder: _Forwarder | None = None
        browser_proxy_url = proxy_url
        try:
            if proxy_url is not None and _requires_proxy_forwarder(proxy_url):
                try:
                    created = self._forwarder_factory(proxy_url)
                    if inspect.isawaitable(created):
                        created = await created
                    if created is None:
                        raise TypeError("forwarder factory returned no adapter")
                    forwarder = created
                    started = forwarder.start()
                    if inspect.isawaitable(started):
                        await started
                    browser_proxy_url = forwarder.browser_proxy_url
                    _validate_browser_proxy_url(browser_proxy_url)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise _JobFailure(
                        EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED
                    ) from None

            provision_result = self._provisioner.provision(
                account_id=account_id,
                credentials=credentials,
                stable_fingerprint_key=stable_fingerprint_key,
                proxy_ref=proxy_ref,
                proxy_url=browser_proxy_url,
                headless=True,
            )
            if not inspect.isawaitable(provision_result):
                raise TypeError("provisioner must be asynchronous")
            return await provision_result
        finally:
            # Drop the safe loopback URL together with the forwarder object;
            # the latter retains parsed upstream credentials internally.
            browser_proxy_url = None
            if forwarder is not None:
                try:
                    await _close_forwarder_cancellation_safe(forwarder)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise _JobFailure(
                        EnrollmentErrorCode.PROXY_FORWARDER_CLOSE_FAILED
                    ) from None
                finally:
                    forwarder = None

    def _ensure_anonymous_account(self, account_id: str) -> None:
        try:
            if self._store.get_account(account_id) is not None:
                return
            self._store.save_account(
                name="Managed account",
                email=None,
                storage_state={},
                account_id=account_id,
            )
        except Exception:
            # Another safe writer may have won a registration race.
            try:
                if self._store.get_account(account_id) is not None:
                    return
            except Exception:
                pass
            raise _JobFailure(
                EnrollmentErrorCode.ACCOUNT_REGISTRATION_FAILED
            ) from None

    def _prepare_proxy(
        self,
        account_id: str,
        proxy_url: str | None,
    ) -> str | None:
        if proxy_url is None:
            return None
        if self._proxy_vault is None:
            raise _JobFailure(EnrollmentErrorCode.PROXY_VAULT_UNAVAILABLE)
        try:
            proxy_ref = _proxy_ref(account_id, proxy_url)
            self._proxy_vault.put(proxy_ref, proxy_url)
            return proxy_ref
        except _JobFailure:
            raise
        except Exception:
            raise _JobFailure(EnrollmentErrorCode.PROXY_STORAGE_FAILED) from None

    async def _mark_running(self, job_id: str) -> bool:
        async with self._lock:
            record = self._require_job(job_id)
            if record.state is not EnrollmentJobState.QUEUED:
                return False
            record.state = EnrollmentJobState.RUNNING
            record.updated_at = _utc_now()
            return True

    async def _finish(
        self,
        job_id: str,
        *,
        state: EnrollmentJobState,
        result: EnrollmentResult | None = None,
        error_code: EnrollmentErrorCode | None = None,
        error_detail_code: EnrollmentErrorDetailCode | None = None,
    ) -> None:
        async with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return
            if record.state in _TERMINAL_STATES:
                return
            record.state = state
            record.updated_at = _utc_now()
            record.result = result
            if state is EnrollmentJobState.FAILED:
                record.error_code = error_code
                allowed_details = _ENROLLMENT_ERROR_DETAILS_BY_ERROR_CODE.get(
                    error_code,
                    frozenset(),
                )
                record.error_detail_code = (
                    error_detail_code
                    if type(error_detail_code) is EnrollmentErrorDetailCode
                    and error_detail_code in allowed_details
                    else None
                )
            else:
                record.error_code = None
                record.error_detail_code = None
            if self._active_by_account.get(record.account_id) == job_id:
                self._active_by_account.pop(record.account_id, None)
            self._prune_history_locked()

    async def _finish_cancellation_safe(
        self,
        job_id: str,
        *,
        state: EnrollmentJobState,
        result: EnrollmentResult | None = None,
        error_code: EnrollmentErrorCode | None = None,
        error_detail_code: EnrollmentErrorDetailCode | None = None,
    ) -> None:
        cleanup = asyncio.create_task(
            self._finish(
                job_id,
                state=state,
                result=result,
                error_code=error_code,
                error_detail_code=error_detail_code,
            )
        )
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await asyncio.gather(cleanup, return_exceptions=True)
            raise

    async def _cancel_and_finalize(
        self,
        job_id: str,
        task: asyncio.Task[None] | None,
    ) -> None:
        # ``cancel`` requests cancellation synchronously before scheduling this
        # cleanup.  Do not send a second cancellation while the job is flushing
        # browser/profile resources in its cancellation handler.
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await self._finish(
            job_id,
            state=EnrollmentJobState.CANCELLED,
        )

    async def _shutdown_once(self) -> None:
        async with self._lock:
            self._closed = True
            pending = tuple(
                (job_id, task)
                for job_id, task in self._tasks.items()
                if not task.done()
            )

        for _, task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(
                *(task for _, task in pending),
                return_exceptions=True,
            )
        for job_id, _ in pending:
            await self._finish(
                job_id,
                state=EnrollmentJobState.CANCELLED,
            )
        async with self._lock:
            for job_id, task in pending:
                if task.done() and self._tasks.get(job_id) is task:
                    self._tasks.pop(job_id, None)
            self._prune_history_locked()

    def _forget_task(
        self,
        job_id: str,
        completed: asyncio.Task[None],
    ) -> None:
        if self._tasks.get(job_id) is completed:
            self._tasks.pop(job_id, None)
            self._prune_history_locked()

    def _new_job_id(self) -> str:
        while True:
            job_id = f"job_{secrets.token_hex(16)}"
            if job_id not in self._jobs:
                return job_id

    def _prune_history_locked(self) -> None:
        """Bound retained views without ever evicting an in-flight job."""

        while len(self._jobs) > self._max_history:
            victim_id = next(
                (
                    job_id
                    for job_id, record in self._jobs.items()
                    if record.state in _TERMINAL_STATES
                    and (
                        (task := self._tasks.get(job_id)) is None
                        or task.done()
                    )
                ),
                None,
            )
            if victim_id is None:
                return
            victim = self._jobs.pop(victim_id)
            if self._active_by_account.get(victim.account_id) == victim_id:
                self._active_by_account.pop(victim.account_id, None)
            idempotency_key = self._idempotency_by_job.pop(victim_id, None)
            if idempotency_key is not None:
                mapped = self._idempotency.get(idempotency_key)
                if mapped is not None and mapped.job_id == victim_id:
                    self._idempotency.pop(idempotency_key, None)

    def _require_job(self, job_id: str) -> _JobRecord:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise EnrollmentJobNotFound(
                "enrollment job was not found"
            ) from None


def _enrollment_error_detail_code(
    exc: Exception,
) -> EnrollmentErrorDetailCode | None:
    """Map only an exact Profile detail enum through the second allowlist."""

    try:
        profile_detail = getattr(exc, "error_detail_code")
    except Exception:
        return None
    if type(profile_detail) is not ProfileLoginErrorDetailCode:
        return None
    return _PROFILE_TO_ENROLLMENT_ERROR_DETAIL.get(profile_detail)


def _classify_provision_error(
    exc: Exception,
) -> tuple[EnrollmentErrorCode, EnrollmentErrorDetailCode | None]:
    if isinstance(exc, ProfileProjectAuthorizationRequired):
        return (
            EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED,
            _enrollment_error_detail_code(exc),
        )
    if isinstance(exc, ProfileLoginManualAttention):
        return (
            EnrollmentErrorCode.MANUAL_ATTENTION,
            _enrollment_error_detail_code(exc),
        )
    if isinstance(exc, ProfileLoginRetryableFailed):
        return (
            EnrollmentErrorCode.LOGIN_RETRYABLE,
            _enrollment_error_detail_code(exc),
        )
    if isinstance(exc, ProfileLoginFailed):
        return EnrollmentErrorCode.LOGIN_FAILED, _enrollment_error_detail_code(exc)
    if isinstance(exc, ProfileProbeFailed):
        return EnrollmentErrorCode.PROBE_FAILED, None
    if isinstance(exc, ProfileActivationConflict):
        return EnrollmentErrorCode.ACTIVATION_CONFLICT, None
    if isinstance(exc, InvalidProvisionRequest):
        return EnrollmentErrorCode.INVALID_PROVISION_REQUEST, None
    if isinstance(exc, ProfileProvisionError):
        return EnrollmentErrorCode.PROVISION_FAILED, None
    return EnrollmentErrorCode.PROVISION_FAILED, None


def _public_result(
    account_id: str,
    result: Any,
) -> EnrollmentResult:
    if not isinstance(result, ProfileProvisionResult):
        raise _JobFailure(EnrollmentErrorCode.INTERNAL_ERROR)
    if result.account_id != account_id:
        raise _JobFailure(EnrollmentErrorCode.INTERNAL_ERROR)
    if (
        not isinstance(result.generation_id, str)
        or not _OPAQUE_ID_PATTERN.fullmatch(result.generation_id)
        or isinstance(result.revision, bool)
        or not isinstance(result.revision, int)
        or result.revision < 0
    ):
        raise _JobFailure(EnrollmentErrorCode.INTERNAL_ERROR)
    return EnrollmentResult(
        generation_id=result.generation_id,
        revision=result.revision,
    )


__all__ = [
    "DEFAULT_MAX_HISTORY",
    "DEFAULT_MAX_CONCURRENCY",
    "MAX_ENROLLMENT_CONCURRENCY",
    "RESTART_RECOVERY_POLICY",
    "EnrollmentConflict",
    "EnrollmentErrorCode",
    "EnrollmentErrorDetailCode",
    "EnrollmentJobNotFound",
    "EnrollmentJobState",
    "EnrollmentJobView",
    "EnrollmentRequest",
    "EnrollmentResult",
    "EnrollmentService",
    "EnrollmentServiceClosed",
    "EnrollmentServiceError",
    "InvalidEnrollmentRequest",
]
