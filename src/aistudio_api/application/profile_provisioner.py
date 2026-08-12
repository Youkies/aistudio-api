"""Provision isolated persistent-profile generations without exposing secrets.

The provisioner deliberately knows nothing about where credentials or proxy URLs
come from.  Both are accepted only for the duration of one login attempt.  The
only proxy value persisted by :class:`AccountStore` is an opaque ``proxy_ref``.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, TypeAlias

from aistudio_api.infrastructure.account.account_store import (
    AccountStore,
    GenerationConflictError,
)


_OPAQUE_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_PROFILE_LOGIN_STEP_KINDS = (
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
_PROFILE_LOGIN_RETRYABLE_STAGE_PREFIXES = (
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
    *(f"login_{kind}_submission" for kind in _PROFILE_LOGIN_STEP_KINDS),
    "login_step_transition",
    "aistudio_navigation",
)
_PROFILE_LOGIN_MANUAL_DETAIL_VALUES = frozenset(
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
_PROFILE_LOGIN_FAILED_DETAIL_VALUES = frozenset(
    {
        "credentials_invalid",
        "account_not_found",
        "credentials_rejected",
        "signin_failed",
        "unsupported_region",
        "identity_mismatch",
    }
)
_PROFILE_LOGIN_RETRYABLE_DETAIL_VALUES = frozenset(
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
        for stage in _PROFILE_LOGIN_RETRYABLE_STAGE_PREFIXES
        for suffix in ("failed", "timeout")
    }
    | {
        f"login_{kind}_{suffix}"
        for kind in _PROFILE_LOGIN_STEP_KINDS
        for suffix in ("stalled", "form_unavailable")
    }
)
_PROFILE_LOGIN_ERROR_DETAIL_VALUES = frozenset(
    _PROFILE_LOGIN_MANUAL_DETAIL_VALUES
    | _PROFILE_LOGIN_FAILED_DETAIL_VALUES
    | _PROFILE_LOGIN_RETRYABLE_DETAIL_VALUES
)

# The functional form keeps the finite stage/kind cross-products auditable while
# still giving every accepted value a closed Enum identity.  Unknown strings are
# never turned into ad-hoc enum members.
ProfileLoginErrorDetailCode = Enum(
    "ProfileLoginErrorDetailCode",
    {value.upper(): value for value in sorted(_PROFILE_LOGIN_ERROR_DETAIL_VALUES)},
    type=str,
    module=__name__,
)

_PROFILE_LOGIN_MANUAL_DETAIL_CODES = frozenset(
    ProfileLoginErrorDetailCode(value)
    for value in _PROFILE_LOGIN_MANUAL_DETAIL_VALUES
)
_PROFILE_LOGIN_FAILED_DETAIL_CODES = frozenset(
    ProfileLoginErrorDetailCode(value)
    for value in _PROFILE_LOGIN_FAILED_DETAIL_VALUES
)
_PROFILE_LOGIN_RETRYABLE_DETAIL_CODES = frozenset(
    ProfileLoginErrorDetailCode(value)
    for value in _PROFILE_LOGIN_RETRYABLE_DETAIL_VALUES
)
_PROFILE_LOGIN_DETAIL_VALUES_BY_STATUS = {
    "manual_attention": _PROFILE_LOGIN_MANUAL_DETAIL_VALUES,
    "retryable": _PROFILE_LOGIN_RETRYABLE_DETAIL_VALUES,
    "failed": _PROFILE_LOGIN_FAILED_DETAIL_VALUES,
}


class ProfileProvisionError(RuntimeError):
    """Base class for intentionally sanitized provisioning failures."""


class ProfileLoginFailed(ProfileProvisionError):
    """The persistent login step failed with an optional static detail code."""

    __slots__ = ("error_detail_code",)

    _safe_message = "persistent profile login failed"
    _allowed_error_detail_codes = _PROFILE_LOGIN_FAILED_DETAIL_CODES

    def __init__(
        self,
        _untrusted_message: object = None,
        *,
        error_detail_code: object = None,
    ) -> None:
        # Callers may inject an exception whose positional message contains a
        # browser URL, DOM text, account identity, or credential.  Never retain
        # or stringify that value.  Only an exact member of this class's finite
        # category-specific allowlist may cross the provisioning boundary.
        self.error_detail_code = (
            error_detail_code
            if type(error_detail_code) is ProfileLoginErrorDetailCode
            and error_detail_code in self._allowed_error_detail_codes
            else None
        )
        super().__init__(self._safe_message)


class ProfileLoginRetryableFailed(ProfileLoginFailed):
    """The persistent login step failed for a transient reason."""

    _safe_message = "persistent profile login failed and may be retried"
    _allowed_error_detail_codes = _PROFILE_LOGIN_RETRYABLE_DETAIL_CODES


class ProfileLoginManualAttention(ProfileLoginFailed):
    """Login stopped at a challenge requiring authorized human attention."""

    _safe_message = "persistent profile login requires manual attention"
    _allowed_error_detail_codes = _PROFILE_LOGIN_MANUAL_DETAIL_CODES


class ProfileProjectAuthorizationRequired(ProfileLoginManualAttention):
    """AI Studio requires an authorized Project/API-key selection step."""

    _safe_message = "persistent profile requires project authorization"
    _allowed_error_detail_codes = frozenset(
        {ProfileLoginErrorDetailCode.PROJECT_API_KEY_REQUIRED}
    )


class ProfileProbeFailed(ProfileProvisionError):
    """The closed-and-restarted profile probe did not pass."""


class ProfileActivationConflict(ProfileProvisionError):
    """Another writer changed the generation state before activation."""


class InvalidProvisionRequest(ProfileProvisionError, ValueError):
    """A non-secret provisioning invariant was not satisfied."""


class ProbeStatus(str, Enum):
    """Public readiness status returned after successful activation."""

    PASSED = "passed"


@dataclass(frozen=True, slots=True)
class ProfileProbeContext:
    """Inputs for a fresh-runtime readiness probe.

    The login service must have closed its browser before returning.  A probe
    callback must launch a new runtime from ``profile_dir``, perform the full
    readiness check, and close that runtime before returning.  Sensitive runtime
    inputs are excluded from ``repr`` so test failures and logs cannot expose
    them accidentally.
    """

    account_id: str
    generation_id: str
    profile_dir: Path = field(repr=False)
    auth_file: Path = field(repr=False)
    stable_fingerprint_key: str = field(repr=False)
    proxy_url: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class ProfileProvisionResult:
    """Non-sensitive result of a successfully activated generation."""

    account_id: str
    generation_id: str
    revision: int
    probe_status: ProbeStatus


class LoginResult(Protocol):
    """Minimal result contract supplied by the persistent login service."""

    storage_state: Mapping[str, Any]


class PersistentLogin(Protocol):
    """Structural contract for the injected persistent login implementation."""

    def login(
        self,
        *,
        profile_dir: Path,
        credentials: object,
        stable_fingerprint_key: str,
        proxy_url: str | None,
        headless: bool,
    ) -> LoginResult | Awaitable[LoginResult]: ...


ProbeReturn: TypeAlias = bool | ProbeStatus
ProfileProbe: TypeAlias = Callable[
    [ProfileProbeContext], Awaitable[ProbeReturn]
]

_MISSING_LOGIN_ATTRIBUTE = object()


def _read_login_attribute(
    value: object,
    name: str,
    *,
    missing: object = None,
    failed: object = None,
) -> object:
    """Read one result/exception attribute without invoking hostile fallbacks."""

    try:
        descriptor = inspect.getattr_static(
            value,
            name,
            _MISSING_LOGIN_ATTRIBUTE,
        )
    except Exception:
        return failed
    if descriptor is _MISSING_LOGIN_ATTRIBUTE:
        return missing
    try:
        return getattr(value, name)
    except Exception:
        return failed


def _profile_login_error_detail_code(
    status: object,
    reason: object,
) -> ProfileLoginErrorDetailCode | None:
    """Convert only an exact current PersistentLoginResult pair to an enum."""

    if type(status) is not str or type(reason) is not str:
        return None
    allowed_values = _PROFILE_LOGIN_DETAIL_VALUES_BY_STATUS.get(status)
    if allowed_values is None or reason not in allowed_values:
        return None
    return ProfileLoginErrorDetailCode(reason)


def _exception_login_error_detail_code(
    exc: BaseException,
) -> ProfileLoginErrorDetailCode | None:
    """Read a pre-classified exception detail without trusting its attributes."""

    detail = _read_login_attribute(
        exc,
        "error_detail_code",
        missing=None,
        failed=None,
    )
    return detail if type(detail) is ProfileLoginErrorDetailCode else None


class ProfileProvisioner:
    """Create, verify, and atomically activate profile generations.

    Work for the same account is serialized in-process.  Cross-process writers
    are still protected by AccountStore's revision compare-and-swap.

    Retention is intentionally left to the runtime lifecycle owner via
    ``AccountStore.prune_generations``.  This provisioner cannot prove which
    older generations are still serving or being drained in another process,
    so pruning here would make a successful activation unsafe.
    """

    def __init__(
        self,
        store: AccountStore,
        login_service: PersistentLogin,
        probe: ProfileProbe,
    ) -> None:
        self._store = store
        self._login_service = login_service
        self._probe = probe
        self._account_locks: dict[str, asyncio.Lock] = {}

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def _lock_for(self, account_id: str) -> asyncio.Lock:
        lock = self._account_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._account_locks[account_id] = lock
        return lock

    async def provision(
        self,
        *,
        account_id: str,
        credentials: object,
        stable_fingerprint_key: str,
        proxy_ref: str | None,
        proxy_url: str | None,
        headless: bool = True,
    ) -> ProfileProvisionResult:
        """Provision and activate one candidate after a restart-aware probe.

        ``credentials`` and ``proxy_url`` are forwarded directly to the login
        service and probe and are never persisted or interpolated into errors.
        """

        self._validate_request(
            stable_fingerprint_key=stable_fingerprint_key,
            proxy_ref=proxy_ref,
            proxy_url=proxy_url,
        )
        async with self._lock_for(account_id):
            return await self._provision_locked(
                account_id=account_id,
                credentials=credentials,
                stable_fingerprint_key=stable_fingerprint_key,
                proxy_ref=proxy_ref,
                proxy_url=proxy_url,
                headless=headless,
            )

    @staticmethod
    def _validate_request(
        *,
        stable_fingerprint_key: str,
        proxy_ref: str | None,
        proxy_url: str | None,
    ) -> None:
        if not stable_fingerprint_key or not stable_fingerprint_key.strip():
            raise InvalidProvisionRequest(
                "a stable fingerprint key must be supplied explicitly"
            )
        if proxy_url is not None and proxy_ref is None:
            raise InvalidProvisionRequest(
                "an opaque proxy reference is required when a proxy is used"
            )
        if proxy_ref is not None and not _OPAQUE_REF_PATTERN.fullmatch(proxy_ref):
            raise InvalidProvisionRequest(
                "proxy_ref must be a non-secret opaque identifier"
            )

    async def _provision_locked(
        self,
        *,
        account_id: str,
        credentials: object,
        stable_fingerprint_key: str,
        proxy_ref: str | None,
        proxy_url: str | None,
        headless: bool,
    ) -> ProfileProvisionResult:
        generation = self._store.create_generation(
            account_id,
            fingerprint_key=stable_fingerprint_key,
            proxy_ref=proxy_ref,
            producer="profile-provisioner",
        )
        generation_id = generation.generation_id
        profile_dir = self._store.get_generation_profile_path(
            account_id, generation_id
        )
        auth_file = self._store.get_generation_auth_path(
            account_id, generation_id
        )
        state = self._store.get_generation_state(account_id)
        if profile_dir is None or auth_file is None or state is None:
            raise ProfileProvisionError("candidate generation paths are unavailable")
        if state.candidate_generation_id != generation_id:
            raise ProfileActivationConflict(
                "generation changed before candidate provisioning"
            )
        candidate_revision = state.activation_revision

        try:
            login_result = self._login_service.login(
                profile_dir=profile_dir,
                credentials=credentials,
                stable_fingerprint_key=stable_fingerprint_key,
                proxy_url=proxy_url,
                headless=headless,
            )
            if inspect.isawaitable(login_result):
                login_result = await login_result
        except ProfileProjectAuthorizationRequired as exc:
            # Preserve the static category without retaining an upstream
            # exception message, DOM fragment, project identity, or key value.
            raise ProfileProjectAuthorizationRequired(
                error_detail_code=_exception_login_error_detail_code(exc),
            ) from None
        except ProfileLoginManualAttention as exc:
            # Preserve the actionable category but never an injected message.
            raise ProfileLoginManualAttention(
                error_detail_code=_exception_login_error_detail_code(exc),
            ) from None
        except ProfileLoginRetryableFailed as exc:
            # Preserve retryability without retaining an injected exception.
            raise ProfileLoginRetryableFailed(
                error_detail_code=_exception_login_error_detail_code(exc),
            ) from None
        except ProfileLoginFailed as exc:
            raise ProfileLoginFailed(
                error_detail_code=_exception_login_error_detail_code(exc),
            ) from None
        except Exception:
            raise ProfileLoginFailed() from None

        completed = _read_login_attribute(
            login_result,
            "completed",
            missing=True,
            failed=False,
        )
        status = _read_login_attribute(
            login_result,
            "status",
            missing=None,
            failed=None,
        )
        reason = _read_login_attribute(
            login_result,
            "reason",
            missing=None,
            failed=None,
        )
        if type(status) is not str:
            status = None
        detail_code = _profile_login_error_detail_code(status, reason)

        if completed is not True:
            if status == "manual_attention":
                if (
                    detail_code
                    is ProfileLoginErrorDetailCode.PROJECT_API_KEY_REQUIRED
                ):
                    raise ProfileProjectAuthorizationRequired(
                        error_detail_code=detail_code,
                    ) from None
                raise ProfileLoginManualAttention(
                    error_detail_code=detail_code,
                ) from None
            if status == "retryable":
                raise ProfileLoginRetryableFailed(
                    error_detail_code=detail_code,
                ) from None
            raise ProfileLoginFailed(error_detail_code=detail_code) from None

        storage_state = _read_login_attribute(
            login_result,
            "storage_state",
            missing=None,
            failed=None,
        )
        if not isinstance(storage_state, Mapping):
            raise ProfileLoginFailed() from None

        try:
            saved_auth_file = self._store.save_generation_auth(
                account_id,
                generation_id,
                dict(storage_state),
            )
        except Exception:
            raise ProfileLoginFailed() from None

        probe_context = ProfileProbeContext(
            account_id=account_id,
            generation_id=generation_id,
            profile_dir=profile_dir,
            auth_file=saved_auth_file,
            stable_fingerprint_key=stable_fingerprint_key,
            proxy_url=proxy_url,
        )
        try:
            probe_result = self._probe(probe_context)
            if not inspect.isawaitable(probe_result):
                raise TypeError("profile probe must be asynchronous")
            probe_result = await probe_result
        except ProfileProjectAuthorizationRequired:
            raise ProfileProjectAuthorizationRequired(
                "persistent profile requires project authorization"
            ) from None
        except Exception:
            raise ProfileProbeFailed("restarted profile readiness probe failed") from None
        if probe_result is not True and probe_result is not ProbeStatus.PASSED:
            raise ProfileProbeFailed("restarted profile readiness probe failed")

        try:
            activated = self._store.activate_generation(
                account_id,
                generation_id,
                expected_revision=candidate_revision,
            )
        except GenerationConflictError:
            raise ProfileActivationConflict(
                "generation changed before candidate activation"
            ) from None
        except Exception:
            raise ProfileProvisionError("candidate generation activation failed") from None

        return ProfileProvisionResult(
            account_id=account_id,
            generation_id=generation_id,
            revision=activated.activation_revision,
            probe_status=ProbeStatus.PASSED,
        )
