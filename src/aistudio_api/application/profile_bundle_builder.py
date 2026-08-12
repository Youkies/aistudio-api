"""Build encrypted Linux CloakBrowser profiles from one-shot stdin secrets.

The builder is intentionally a local, single-job primitive.  Credentials,
proxy URLs, and encryption keys live only in repr-hidden request objects and a
private scratch tree.  A bundle is published only after the login browser and
every verification runtime have closed, then the complete plaintext tree is
removed before success is returned.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import inspect
import json
import math
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Final, Protocol, TypeAlias
from urllib.parse import urlsplit

from aistudio_api.application.enrollment_service import (
    _close_forwarder_cancellation_safe,
    _fingerprint_key,
    _proxy_ref,
    _requires_proxy_forwarder,
    _validate_browser_proxy_url,
)
from aistudio_api.application.profile_probe import (
    PROFILE_PROBE_FAILURE_CODES,
    RestartedProfileProbe,
)
from aistudio_api.application.profile_provisioner import (
    ProbeStatus,
    ProfileProbeContext,
    ProfileProjectAuthorizationRequired,
)
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.identity import (
    InvalidAccountIdentity,
    derive_managed_account_id,
)
from aistudio_api.infrastructure.account.persistent_login import (
    LoginCredentials,
    PersistentProfileLoginService,
)
from aistudio_api.infrastructure.account.profile_bundle import (
    PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    ProfileBundleCodec,
    ProfileBundleSummary,
    ProfileRuntimeDescriptor,
    current_cloak_runtime_descriptor,
    load_profile_bundle_key,
)
from aistudio_api.infrastructure.browser.browser_engine import (
    async_launch_persistent_context,
    build_browser_context_options,
)
from aistudio_api.infrastructure.browser.proxy_forwarder import (
    AuthenticatedProxyForwarder,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import (
    GOOGLE_ACCOUNT_LIST_URL,
    GOOGLE_MY_ACCOUNT_URL,
    BrowserSession,
)


PROFILE_BUILD_REQUEST_SCHEMA: Final = 1
MAX_PROFILE_BUILD_STDIN_BYTES: Final = 64 * 1024
DEFAULT_PROFILE_BUILD_ROOT: Final = Path("/app/data/profile-builds")
PROFILE_BUILD_PRODUCER: Final = "linux-profile-builder"
DEFAULT_RESTARTED_PROFILE_PROBE_TIMEOUT: Final = 120.0
DEFAULT_FRESH_PROFILE_IDENTITY_TIMEOUT: Final = 150.0
_FRESH_PROFILE_IDENTITY_CLOSE_TIMEOUT: Final = 30.0
PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS: Final = (
    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
)
_PROFILE_BUILD_STATUS_BY_READINESS: Final = {
    PROFILE_BUNDLE_BUILD_READINESS_PASSED: "built",
    PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED: "built_blocked",
    PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS: "built_blocked",
}
_DETACHED_IDENTITY_CLOSE_TASKS: set[asyncio.Task[Any]] = set()

_REQUIRED_TOP_LEVEL_FIELDS: Final = frozenset(
    {
        "schema",
        "account_id",
        "credentials",
        "proxy_url",
        "identity_key_b64",
        "bundle_key_b64",
    }
)
_OPTIONAL_TOP_LEVEL_FIELDS: Final = frozenset({"bootstrap_cookies"})
_CREDENTIAL_FIELDS: Final = frozenset(
    {
        "email",
        "password",
        "totp_secret",
        "recovery_email",
        "ui_locale",
    }
)
_READ_CHUNK_BYTES: Final = 1024 * 1024
_COOKIE_REQUIRED_FIELDS: Final = frozenset({"name", "value"})
_COOKIE_OPTIONAL_FIELDS: Final = frozenset(
    {
        "url",
        "domain",
        "path",
        "expires",
        "httpOnly",
        "secure",
        "sameSite",
        "partitionKey",
    }
)
_MAX_BOOTSTRAP_COOKIES: Final = 256
_PUBLIC_ERROR_CODE_INITIALS: Final = frozenset("abcdefghijklmnopqrstuvwxyz")
_PUBLIC_ERROR_CODE_CHARACTERS: Final = frozenset(
    "abcdefghijklmnopqrstuvwxyz0123456789_"
)
_LOGIN_RETRYABLE_STAGE_PREFIXES: Final = (
    "browser_launch",
    "auth_seed",
    "auth_seed_identity_probe",
    "google_login",
    "aistudio_entry",
    "identity_probe",
    "storage_export",
    "login_navigation",
    "login_step_detection",
    "login_blocker_detection",
    "login_choose_account_submission",
    "login_selection_submission",
    "login_manual_submission",
    "login_phone_submission",
    "login_email_submission",
    "login_password_submission",
    "login_recovery_email_submission",
    "login_otp_submission",
    "login_unknown_submission",
    "login_step_transition",
    "aistudio_navigation",
)
_LOGIN_STALLED_CODES: Final = frozenset(
    f"login_{kind}_stalled"
    for kind in (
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
)
_LOGIN_FORM_UNAVAILABLE_CODES: Final = frozenset(
    f"login_{kind}_form_unavailable"
    for kind in (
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
)
_KNOWN_LOGIN_RETRYABLE_CODES: Final = frozenset(
    {
        "login_email_next_disabled",
        "login_email_value_missing",
        "login_failed",
        "login_form_unavailable",
        "login_password_successor_visible",
        "login_step_stalled",
        "login_timeout",
        "session_not_authenticated",
        "identity_unverified",
        "profile_cleanup_failed",
    }
    | _LOGIN_FORM_UNAVAILABLE_CODES
    | _LOGIN_STALLED_CODES
    | {
        f"{stage}_{suffix}"
        for stage in _LOGIN_RETRYABLE_STAGE_PREFIXES
        for suffix in ("failed", "timeout")
    }
)
_KNOWN_LOGIN_FAILED_CODES: Final = frozenset(
    {
        "account_not_found",
        "signin_failed",
    }
)
_KNOWN_LOGIN_MANUAL_CODES: Final = frozenset(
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
    }
)


class ProfileBundleBuildError(RuntimeError):
    """Base class for deliberately static, non-secret builder failures."""

    __slots__ = ("code",)

    def __init__(
        self,
        message: str,
        *,
        code: str = "profile_build_failed",
    ) -> None:
        self.code = (
            code
            if isinstance(code, str)
            and code
            and len(code) <= 64
            and code[0] in _PUBLIC_ERROR_CODE_INITIALS
            and all(
                character in _PUBLIC_ERROR_CODE_CHARACTERS
                for character in code
            )
            else "profile_build_failed"
        )
        super().__init__(message)


def _login_retryable_error_code(reason: object) -> str:
    """Map only known static login reasons to public diagnostic codes."""

    if isinstance(reason, str) and reason in _KNOWN_LOGIN_RETRYABLE_CODES:
        return reason
    return "login_retryable"


def _login_failed_error_code(reason: object) -> str:
    if isinstance(reason, str) and reason in _KNOWN_LOGIN_FAILED_CODES:
        return reason
    return "login_failed"


def _login_manual_error_code(reason: object) -> str:
    if isinstance(reason, str) and reason in _KNOWN_LOGIN_MANUAL_CODES:
        return reason
    return "manual_attention"


class InvalidProfileBuildRequest(ProfileBundleBuildError, ValueError):
    """The bounded stdin document does not match the exact request contract."""


@dataclass(frozen=True, slots=True)
class ProfileBuildRequest:
    """Validated one-shot build material, with every secret hidden from repr."""

    account_id: str
    credentials: LoginCredentials = field(repr=False)
    proxy_url: str = field(repr=False)
    identity_key: bytes = field(repr=False)
    bundle_key: bytes = field(repr=False)
    bootstrap_cookies: tuple[dict[str, Any], ...] = field(
        default_factory=tuple,
        repr=False,
    )

    def __post_init__(self) -> None:
        if not isinstance(self.credentials, LoginCredentials):
            raise InvalidProfileBuildRequest("profile build request is invalid")
        if not isinstance(self.proxy_url, str):
            raise InvalidProfileBuildRequest("profile build request is invalid")
        _validate_sticky_proxy(self.proxy_url)
        if not isinstance(self.identity_key, bytes) or len(self.identity_key) != 32:
            raise InvalidProfileBuildRequest("profile build request is invalid")
        if not isinstance(self.bundle_key, bytes) or len(self.bundle_key) != 32:
            raise InvalidProfileBuildRequest("profile build request is invalid")
        normalized_cookies = _parse_bootstrap_cookies(list(self.bootstrap_cookies))
        object.__setattr__(self, "bootstrap_cookies", normalized_cookies)
        try:
            derived = derive_managed_account_id(
                self.credentials.email,
                self.identity_key,
            )
        except InvalidAccountIdentity:
            raise InvalidProfileBuildRequest("profile build request is invalid") from None
        if not isinstance(self.account_id, str) or not hmac.compare_digest(
            self.account_id,
            derived,
        ):
            raise InvalidProfileBuildRequest("profile build request is invalid")


@dataclass(frozen=True, slots=True)
class ProfileBuildIdentityContext:
    """Inputs for a fresh HMAC identity verification runtime."""

    account_id: str
    profile_dir: Path = field(repr=False)
    stable_fingerprint_key: str = field(repr=False)
    proxy_url: str = field(repr=False)
    identity_key: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ProfileBundleBuildResult:
    """Safe summary of a completely built and durably published bundle."""

    status: str
    readiness: str
    sha256: str
    bundle_bytes: int
    file_count: int
    unpacked_bytes: int
    runtime: ProfileRuntimeDescriptor


def _build_status_for_readiness(readiness: object) -> str:
    """Return the only valid status/readiness combinations."""

    if type(readiness) is not str:
        raise ProfileBundleBuildError("profile build readiness is invalid")
    status = _PROFILE_BUILD_STATUS_BY_READINESS.get(readiness)
    if status is None:
        raise ProfileBundleBuildError("profile build readiness is invalid")
    return status


def _has_nonempty_login_storage(storage_state: dict[str, Any]) -> bool:
    """Recognize only concrete non-empty Playwright auth collections."""

    try:
        cookies = storage_state.get("cookies")
        origins = storage_state.get("origins")
    except Exception:
        return False
    return (type(cookies) is list and len(cookies) > 0) or (
        type(origins) is list and len(origins) > 0
    )


class _LoginService(Protocol):
    def login(self, **kwargs: Any) -> object | Awaitable[object]: ...


class _Probe(Protocol):
    def __call__(self, context: ProfileProbeContext) -> object | Awaitable[object]: ...


class _IdentityVerifier(Protocol):
    def __call__(
        self,
        context: ProfileBuildIdentityContext,
    ) -> object | Awaitable[object]: ...


class _Forwarder(Protocol):
    @property
    def browser_proxy_url(self) -> str: ...

    def start(self) -> object: ...

    def close(self) -> object: ...


class _Codec(Protocol):
    def export(self, output_path: Path, **kwargs: Any) -> ProfileBundleSummary: ...


ProbeFactory: TypeAlias = Callable[[bytes], _Probe]
ForwarderFactory: TypeAlias = Callable[[str], _Forwarder | Awaitable[_Forwarder]]
CodecFactory: TypeAlias = Callable[[bytes], _Codec]
StoreFactory: TypeAlias = Callable[[Path], AccountStore]
RuntimeProvider: TypeAlias = Callable[[], ProfileRuntimeDescriptor]
FilesystemValidator: TypeAlias = Callable[[Path], None]


def read_profile_build_stdin(stream: BinaryIO) -> bytes:
    """Read one bounded request without ever echoing its contents."""

    try:
        payload = stream.read(MAX_PROFILE_BUILD_STDIN_BYTES + 1)
    except Exception:
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if isinstance(payload, str):
        try:
            payload = payload.encode("utf-8")
        except UnicodeError:
            raise InvalidProfileBuildRequest(
                "profile build request is invalid"
            ) from None
    if (
        not isinstance(payload, bytes)
        or not payload
        or len(payload) > MAX_PROFILE_BUILD_STDIN_BYTES
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    return payload


def parse_profile_build_request(payload: bytes) -> ProfileBuildRequest:
    """Parse the exact schema and verify the email-to-account HMAC contract."""

    if (
        not isinstance(payload, bytes)
        or not payload
        or len(payload) > MAX_PROFILE_BUILD_STDIN_BYTES
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if not isinstance(document, dict):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    document_fields = set(document)
    if (
        not _REQUIRED_TOP_LEVEL_FIELDS.issubset(document_fields)
        or not document_fields.issubset(
            _REQUIRED_TOP_LEVEL_FIELDS | _OPTIONAL_TOP_LEVEL_FIELDS
        )
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    schema = document.get("schema")
    if isinstance(schema, bool) or schema != PROFILE_BUILD_REQUEST_SCHEMA:
        raise InvalidProfileBuildRequest("profile build request is invalid")

    raw_credentials = document.get("credentials")
    if (
        not isinstance(raw_credentials, dict)
        or set(raw_credentials) != _CREDENTIAL_FIELDS
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    email = _bounded_string(raw_credentials.get("email"), maximum=320)
    password = _bounded_string(raw_credentials.get("password"), maximum=4096)
    totp_secret = _bounded_optional_string(
        raw_credentials.get("totp_secret"),
        maximum=512,
    )
    recovery_email = _bounded_optional_string(
        raw_credentials.get("recovery_email"),
        maximum=320,
    )
    ui_locale = _bounded_optional_string(
        raw_credentials.get("ui_locale"),
        maximum=64,
    )
    proxy_url = _bounded_string(document.get("proxy_url"), maximum=4096)
    _validate_sticky_proxy(proxy_url)
    identity_key = _decode_exact_key(document.get("identity_key_b64"))
    try:
        bundle_key = load_profile_bundle_key(document.get("bundle_key_b64"))
    except Exception:
        raise InvalidProfileBuildRequest("profile build request is invalid") from None

    account_id = document.get("account_id")
    try:
        derived_account_id = derive_managed_account_id(email, identity_key)
    except InvalidAccountIdentity:
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if not isinstance(account_id, str) or not hmac.compare_digest(
        account_id,
        derived_account_id,
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")

    return ProfileBuildRequest(
        account_id=account_id,
        credentials=LoginCredentials(
            email=email,
            password=password,
            totp_secret=totp_secret,
            recovery_email=recovery_email,
            ui_locale=ui_locale,
        ),
        proxy_url=proxy_url,
        identity_key=identity_key,
        bundle_key=bundle_key,
        bootstrap_cookies=_parse_bootstrap_cookies(
            document.get("bootstrap_cookies")
        ),
    )


def _parse_bootstrap_cookies(value: object) -> tuple[dict[str, Any], ...]:
    if value is None:
        return ()
    if isinstance(value, list) and not value:
        return ()
    if (
        not isinstance(value, list)
        or len(value) > _MAX_BOOTSTRAP_COOKIES
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    normalized: list[dict[str, Any]] = []
    for raw_cookie in value:
        if not isinstance(raw_cookie, dict):
            raise InvalidProfileBuildRequest("profile build request is invalid")
        fields = set(raw_cookie)
        if (
            not _COOKIE_REQUIRED_FIELDS.issubset(fields)
            or not fields.issubset(
                _COOKIE_REQUIRED_FIELDS | _COOKIE_OPTIONAL_FIELDS
            )
        ):
            raise InvalidProfileBuildRequest("profile build request is invalid")
        name = _bounded_cookie_string(raw_cookie.get("name"), maximum=256)
        cookie_value = _bounded_cookie_string(
            raw_cookie.get("value"),
            maximum=16 * 1024,
            allow_empty=True,
        )
        has_url = "url" in fields
        has_domain = "domain" in fields
        has_path = "path" in fields
        if has_url == (has_domain and has_path) or has_domain != has_path:
            raise InvalidProfileBuildRequest("profile build request is invalid")

        cookie: dict[str, Any] = {
            "name": name,
            "value": cookie_value,
        }
        if has_url:
            cookie["url"] = _validated_cookie_url(raw_cookie.get("url"))
        else:
            domain = _bounded_cookie_string(
                raw_cookie.get("domain"),
                maximum=253,
            )
            path = _bounded_cookie_string(raw_cookie.get("path"), maximum=2048)
            if (
                not domain.lstrip(".")
                or any(character in domain for character in "/@?#\\")
                or any(character.isspace() for character in domain)
                or not path.startswith("/")
            ):
                raise InvalidProfileBuildRequest("profile build request is invalid")
            cookie["domain"] = domain
            cookie["path"] = path

        http_only = raw_cookie.get("httpOnly", False)
        secure = raw_cookie.get("secure", False)
        if (
            not isinstance(http_only, bool)
            or not isinstance(secure, bool)
        ):
            raise InvalidProfileBuildRequest("profile build request is invalid")
        cookie["httpOnly"] = http_only
        cookie["secure"] = secure
        if "sameSite" in fields:
            same_site = raw_cookie.get("sameSite")
            if same_site not in {"Strict", "Lax", "None"}:
                raise InvalidProfileBuildRequest("profile build request is invalid")
            cookie["sameSite"] = same_site
        if "partitionKey" in fields:
            cookie["partitionKey"] = _validated_partition_key(
                raw_cookie.get("partitionKey")
            )
        expires = raw_cookie.get("expires")
        if expires is not None:
            if (
                isinstance(expires, bool)
                or not isinstance(expires, (int, float))
                or not math.isfinite(float(expires))
            ):
                raise InvalidProfileBuildRequest("profile build request is invalid")
            if float(expires) > 0:
                cookie["expires"] = float(expires)
        normalized.append(cookie)
    return tuple(normalized)


def _validated_cookie_url(value: object) -> str:
    url = _bounded_cookie_string(value, maximum=4096)
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (parsed.path and not parsed.path.startswith("/"))
        or port is not None
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    return url


def _validated_partition_key(value: object) -> str:
    partition_key = _bounded_cookie_string(value, maximum=4096)
    try:
        parsed = urlsplit(partition_key)
        port = parsed.port
    except ValueError:
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or port is not None
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    return partition_key


def _bounded_cookie_string(
    value: object,
    *,
    maximum: int,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str) or (not value and not allow_empty):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if len(encoded) > maximum or any(ord(character) < 0x20 for character in value):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    return value


def _bounded_string(value: object, *, maximum: int) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidProfileBuildRequest("profile build request is invalid")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if not encoded or len(encoded) > maximum or "\x00" in value:
        raise InvalidProfileBuildRequest("profile build request is invalid")
    return value


def _bounded_optional_string(value: object, *, maximum: int) -> str | None:
    if value is None:
        return None
    return _bounded_string(value, maximum=maximum)


def _decode_exact_key(value: object) -> bytes:
    if not isinstance(value, str):
        raise InvalidProfileBuildRequest("profile build request is invalid")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if len(decoded) != 32:
        raise InvalidProfileBuildRequest("profile build request is invalid")
    return decoded


def _validate_sticky_proxy(proxy_url: str) -> None:
    try:
        parsed = urlsplit(proxy_url)
        port = parsed.port
    except (TypeError, ValueError, UnicodeError):
        raise InvalidProfileBuildRequest("profile build request is invalid") from None
    if (
        parsed.scheme.lower() not in {"http", "https", "socks5"}
        or not parsed.hostname
        or port is None
        or not 1 <= port <= 65535
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or any(ord(character) < 0x21 or character.isspace() for character in proxy_url)
        or (parsed.password is not None and parsed.username is None)
        or (
            parsed.scheme.lower() == "https"
            and (parsed.username is not None or parsed.password is not None)
        )
    ):
        raise InvalidProfileBuildRequest("profile build request is invalid")


def _default_store_factory(accounts_dir: Path) -> AccountStore:
    return AccountStore(accounts_dir)


def _default_codec_factory(key: bytes) -> ProfileBundleCodec:
    return ProfileBundleCodec(key)


def _identity_bound_probe_factory(identity_key: bytes) -> RestartedProfileProbe:
    """Bind the stdin HMAC key to each fresh probe client without global env."""

    safe_key = bytes(identity_key)

    def client_factory(context: ProfileProbeContext) -> AIStudioClient:
        expected_profile_dir = context.auth_file.resolve().parent / "profile"
        if context.profile_dir.resolve() != expected_profile_dir:
            raise ValueError("profile probe context is inconsistent")
        client = AIStudioClient(
            auth_file=str(context.auth_file),
            stable_fingerprint_key=context.stable_fingerprint_key,
            proxy_url=context.proxy_url,
        )
        # BrowserSession normally reads the server key from Settings.  This
        # one-shot CLI must never put its key in env, so bind it directly to the
        # newly constructed, job-local session before any browser is launched.
        client._session._identity_key = safe_key
        return client

    return RestartedProfileProbe(client_factory=client_factory)


class FreshProfileIdentityVerifier:
    """Open a new persistent runtime and verify its account by HMAC ID."""

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    async def __call__(self, context: ProfileBuildIdentityContext) -> bool:
        browser_context: Any | None = None
        passed = False
        close_passed = True
        try:
            browser_context = await async_launch_persistent_context(
                str(context.profile_dir),
                headless=True,
                stable_fingerprint_key=context.stable_fingerprint_key,
                proxy_url=context.proxy_url,
                **build_browser_context_options(headless=True),
            )
            observed = await self._account_list_identity(browser_context)
            if observed is not None:
                passed = self._matches(context, observed)
            else:
                passed = await self._my_account_identity(browser_context, context)
        except asyncio.CancelledError:
            raise
        except Exception:
            passed = False
        finally:
            if browser_context is not None:
                close_passed = await _close_identity_context(browser_context)
        return passed and close_passed

    @staticmethod
    async def _account_list_identity(browser_context: Any) -> str | None:
        for _attempt in range(2):
            page = None
            try:
                page = await browser_context.new_page()
                response = await page.goto(
                    GOOGLE_ACCOUNT_LIST_URL,
                    wait_until="commit",
                    timeout=15_000,
                )
                if response is None or not response.ok:
                    continue
                raw_payload = await response.text()
                return BrowserSession._parse_primary_google_account_email(raw_payload)
            except Exception:
                pass
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
        return None

    @staticmethod
    async def _my_account_identity(
        browser_context: Any,
        expected: ProfileBuildIdentityContext,
    ) -> bool:
        for _attempt in range(2):
            page = None
            try:
                page = await browser_context.new_page()
                response = await page.goto(
                    GOOGLE_MY_ACCOUNT_URL,
                    wait_until="commit",
                    timeout=30_000,
                )
                if response is None or not response.ok:
                    continue
                await page.wait_for_timeout(2_000)
                if not BrowserSession._is_authenticated_my_account_url(
                    getattr(page, "url", "")
                ):
                    continue
                candidates = BrowserSession._canonical_emails_in_html(
                    await page.content()
                )
                if any(
                    FreshProfileIdentityVerifier._matches(expected, candidate)
                    for candidate in candidates
                ):
                    return True
            except Exception:
                pass
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
        return False

    @staticmethod
    def _matches(context: ProfileBuildIdentityContext, email: str) -> bool:
        try:
            observed_account_id = derive_managed_account_id(
                email,
                context.identity_key,
            )
        except InvalidAccountIdentity:
            return False
        return hmac.compare_digest(observed_account_id, context.account_id)


async def _close_identity_context(context: Any) -> bool:
    """Close once within a hard bound, even for cancellation-resistant code."""

    close_started = asyncio.Event()

    async def invoke() -> None:
        close_started.set()
        await _await_if_needed(context.close())

    close_task = asyncio.create_task(invoke())
    deadline = (
        asyncio.get_running_loop().time()
        + _FRESH_PROFILE_IDENTITY_CLOSE_TIMEOUT
    )
    caller_cancelled = False
    close_passed = False
    timed_out = False

    # Start the exactly-once close attempt before honoring caller cancellation.
    while not close_started.is_set():
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            caller_cancelled = True

    while True:
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        if remaining <= 0:
            timed_out = True
            break
        try:
            await asyncio.wait_for(
                asyncio.shield(close_task),
                timeout=remaining,
            )
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if close_task.done() and close_task.cancelled():
                if current is not None and current.cancelling():
                    caller_cancelled = True
                break
            caller_cancelled = True
            continue
        except asyncio.TimeoutError:
            timed_out = True
            break
        except Exception:
            break
        else:
            close_passed = True
            break

    if timed_out:
        _DETACHED_IDENTITY_CLOSE_TASKS.add(close_task)

        def consume(completed: asyncio.Task[Any]) -> None:
            _DETACHED_IDENTITY_CLOSE_TASKS.discard(completed)
            try:
                completed.exception()
            except BaseException:
                pass

        close_task.add_done_callback(consume)
        if not close_task.done():
            close_task.cancel()

    if caller_cancelled:
        raise asyncio.CancelledError
    return close_passed


class ProfileBundleBuilder:
    """Create one encrypted bundle in a private disposable Linux workspace."""

    def __init__(
        self,
        *,
        work_root: Path = DEFAULT_PROFILE_BUILD_ROOT,
        login_service: _LoginService | None = None,
        probe_factory: ProbeFactory = _identity_bound_probe_factory,
        identity_verifier: _IdentityVerifier | None = None,
        forwarder_factory: ForwarderFactory = AuthenticatedProxyForwarder,
        codec_factory: CodecFactory = _default_codec_factory,
        store_factory: StoreFactory = _default_store_factory,
        runtime_provider: RuntimeProvider = current_cloak_runtime_descriptor,
        filesystem_validator: FilesystemValidator | None = None,
        restarted_profile_probe_timeout: float = (
            DEFAULT_RESTARTED_PROFILE_PROBE_TIMEOUT
        ),
        fresh_profile_identity_timeout: float = (
            DEFAULT_FRESH_PROFILE_IDENTITY_TIMEOUT
        ),
    ) -> None:
        if not isinstance(work_root, Path):
            raise TypeError("work_root must be a Path")
        effective_filesystem_validator = (
            _validate_linux_profile_filesystem
            if filesystem_validator is None
            else filesystem_validator
        )
        for dependency in (
            probe_factory,
            forwarder_factory,
            codec_factory,
            store_factory,
            runtime_provider,
            effective_filesystem_validator,
        ):
            if not callable(dependency):
                raise TypeError("profile builder dependency is invalid")
        self._work_root = work_root
        self._login_service = login_service or PersistentProfileLoginService()
        self._probe_factory = probe_factory
        self._identity_verifier = identity_verifier or FreshProfileIdentityVerifier()
        self._forwarder_factory = forwarder_factory
        self._codec_factory = codec_factory
        self._store_factory = store_factory
        self._runtime_provider = runtime_provider
        self._filesystem_validator = effective_filesystem_validator
        self._restarted_profile_probe_timeout = _positive_finite_timeout(
            restarted_profile_probe_timeout,
            name="restarted_profile_probe_timeout",
        )
        self._fresh_profile_identity_timeout = _positive_finite_timeout(
            fresh_profile_identity_timeout,
            name="fresh_profile_identity_timeout",
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    async def build(
        self,
        request: ProfileBuildRequest,
        output_path: Path,
    ) -> ProfileBundleBuildResult:
        if not isinstance(request, ProfileBuildRequest):
            raise InvalidProfileBuildRequest("profile build request is invalid")
        output = _validate_new_output_path(output_path)
        scratch: Path | None = None
        output_ready = False
        try:
            runtime = self._runtime_provider()
            if not isinstance(runtime, ProfileRuntimeDescriptor) or not runtime.platform.startswith(
                "linux-"
            ):
                raise ProfileBundleBuildError(
                    "profile build requires an exact Linux CloakBrowser runtime"
                )
            scratch = _create_private_scratch(
                self._work_root,
                self._filesystem_validator,
            )
            summary, readiness = await self._build_and_export(
                request=request,
                output_path=output,
                scratch=scratch,
                runtime=runtime,
            )
            status = _build_status_for_readiness(readiness)
            digest, bundle_bytes = await _run_blocking_cancellation_safe(
                _hash_private_output,
                output,
            )
            result = ProfileBundleBuildResult(
                status=status,
                readiness=readiness,
                sha256=digest,
                bundle_bytes=bundle_bytes,
                file_count=summary.file_count,
                unpacked_bytes=summary.unpacked_bytes,
                runtime=summary.runtime,
            )
            output_ready = True
        except asyncio.CancelledError:
            raise
        except ProfileBundleBuildError:
            raise
        except Exception:
            raise ProfileBundleBuildError("profile build failed") from None
        finally:
            cleanup_error = False
            if scratch is not None:
                try:
                    await _run_blocking_cancellation_safe(
                        _remove_private_scratch,
                        scratch,
                    )
                except asyncio.CancelledError:
                    _unlink_new_output(output)
                    raise
                except Exception:
                    cleanup_error = True
            if cleanup_error:
                _unlink_new_output(output)
                raise ProfileBundleBuildError(
                    "profile build workspace cleanup failed"
                ) from None
            if not output_ready:
                _unlink_new_output(output)
        return result

    async def _build_and_export(
        self,
        *,
        request: ProfileBuildRequest,
        output_path: Path,
        scratch: Path,
        runtime: ProfileRuntimeDescriptor,
    ) -> tuple[ProfileBundleSummary, str]:
        store = self._store_factory(scratch / "accounts")
        store.save_account(
            name="Managed account",
            email=None,
            storage_state={},
            account_id=request.account_id,
        )
        fingerprint_key = _fingerprint_key(request.account_id)
        proxy_ref = _proxy_ref(request.account_id, request.proxy_url)
        generation = store.create_generation(
            request.account_id,
            fingerprint_key=fingerprint_key,
            proxy_ref=proxy_ref,
            producer=PROFILE_BUILD_PRODUCER,
        )
        profile_dir = store.get_generation_profile_path(
            request.account_id,
            generation.generation_id,
        )
        auth_file = store.get_generation_auth_path(
            request.account_id,
            generation.generation_id,
        )
        if profile_dir is None or auth_file is None:
            raise ProfileBundleBuildError("profile build workspace is invalid")
        _harden_private_tree(scratch)

        readiness = await self._login_and_verify(
            request=request,
            store=store,
            generation_id=generation.generation_id,
            profile_dir=profile_dir,
            auth_file=auth_file,
            fingerprint_key=fingerprint_key,
        )
        _build_status_for_readiness(readiness)
        # Every browser and proxy adapter is closed at this point.  Reject any
        # leftover sockets/symlinks and normalize all plaintext permissions
        # before the codec scans the stopped profile.
        await _run_blocking_cancellation_safe(_harden_private_tree, scratch)
        try:
            codec = self._codec_factory(request.bundle_key)
            summary = await _run_blocking_cancellation_safe(
                codec.export,
                output_path,
                account_id=request.account_id,
                profile_dir=profile_dir,
                fingerprint_key=fingerprint_key,
                proxy_url=request.proxy_url,
                runtime=runtime,
                build_readiness=readiness,
            )
        except asyncio.CancelledError:
            raise
        except ProfileBundleBuildError:
            raise
        except Exception:
            raise ProfileBundleBuildError(
                "profile bundle export failed",
                code="profile_bundle_export_failed",
            ) from None
        if not isinstance(summary, ProfileBundleSummary):
            raise ProfileBundleBuildError(
                "profile bundle export failed",
                code="profile_bundle_export_failed",
            )
        return summary, readiness

    async def _login_and_verify(
        self,
        *,
        request: ProfileBuildRequest,
        store: AccountStore,
        generation_id: str,
        profile_dir: Path,
        auth_file: Path,
        fingerprint_key: str,
    ) -> str:
        forwarder: _Forwarder | None = None
        browser_proxy_url = request.proxy_url
        try:
            try:
                requires_forwarder = _requires_proxy_forwarder(request.proxy_url)
            except Exception:
                raise ProfileBundleBuildError("profile proxy is invalid") from None
            if requires_forwarder:
                try:
                    created = self._forwarder_factory(request.proxy_url)
                    forwarder = await _await_if_needed(created)
                    if forwarder is None:
                        raise TypeError
                    await _await_if_needed(forwarder.start())
                    browser_proxy_url = forwarder.browser_proxy_url
                    _validate_browser_proxy_url(browser_proxy_url)
                except asyncio.CancelledError:
                    raise
                except ProfileBundleBuildError:
                    raise
                except Exception:
                    raise ProfileBundleBuildError(
                        "profile proxy adapter could not start"
                    ) from None

            project_blocked = False
            botguard_blocked = False
            authenticated_storage_saved = False
            try:
                login_result = self._login_service.login(
                    profile_dir=profile_dir,
                    credentials=request.credentials,
                    stable_fingerprint_key=fingerprint_key,
                    proxy_url=browser_proxy_url,
                    headless=True,
                    bootstrap_cookies=request.bootstrap_cookies,
                )
                login_result = await _await_if_needed(login_result)
            except asyncio.CancelledError:
                raise
            except ProfileProjectAuthorizationRequired:
                login_result = None
                project_blocked = True
            except Exception:
                raise ProfileBundleBuildError(
                    "persistent profile login failed",
                    code="login_runtime_failed",
                ) from None

            if not project_blocked:
                try:
                    status = getattr(login_result, "status", None)
                    reason = getattr(login_result, "reason", None)
                    login_completed = getattr(login_result, "completed", False)
                except ProfileBundleBuildError:
                    raise
                except Exception:
                    raise ProfileBundleBuildError(
                        "persistent profile login completion is invalid",
                        code="login_completion_invalid",
                    ) from None
                if (
                    status == "manual_attention"
                    and reason == "project_api_key_required"
                ):
                    project_blocked = True
                elif login_completed is not True:
                    error_code = _login_failed_error_code(reason)
                    if status == "retryable":
                        error_code = _login_retryable_error_code(reason)
                    elif status == "manual_attention":
                        error_code = _login_manual_error_code(reason)
                    raise ProfileBundleBuildError(
                        "persistent profile login failed",
                        code=error_code,
                    )

            if project_blocked:
                try:
                    store.save_generation_auth(
                        request.account_id,
                        generation_id,
                        {},
                    )
                except ProfileBundleBuildError:
                    raise
                except Exception:
                    raise ProfileBundleBuildError(
                        "profile authentication storage failed",
                        code="profile_auth_storage_failed",
                    ) from None
            else:
                try:
                    storage_state = getattr(login_result, "storage_state", None)
                    if not isinstance(storage_state, Mapping):
                        raise TypeError
                    normalized_storage_state = dict(storage_state)
                except ProfileBundleBuildError:
                    raise
                except Exception:
                    raise ProfileBundleBuildError(
                        "persistent profile login completion is invalid",
                        code="login_completion_invalid",
                    ) from None
                try:
                    has_nonempty_login_storage = _has_nonempty_login_storage(
                        normalized_storage_state
                    )
                    store.save_generation_auth(
                        request.account_id,
                        generation_id,
                        normalized_storage_state,
                    )
                    authenticated_storage_saved = has_nonempty_login_storage
                except ProfileBundleBuildError:
                    raise
                except Exception:
                    raise ProfileBundleBuildError(
                        "profile authentication storage failed",
                        code="profile_auth_storage_failed",
                    ) from None
                finally:
                    normalized_storage_state.clear()
                context = ProfileProbeContext(
                    account_id=request.account_id,
                    generation_id=generation_id,
                    profile_dir=profile_dir,
                    auth_file=auth_file,
                    stable_fingerprint_key=fingerprint_key,
                    proxy_url=browser_proxy_url,
                )
                probe_deadline = asyncio.timeout(
                    self._restarted_profile_probe_timeout
                )
                try:
                    probe = self._probe_factory(request.identity_key)
                    async with probe_deadline:
                        probe_result = await _await_if_needed(probe(context))
                except asyncio.CancelledError:
                    raise
                except ProfileBundleBuildError:
                    raise
                except TimeoutError:
                    if probe_deadline.expired():
                        raise ProfileBundleBuildError(
                            "restarted profile readiness probe timed out",
                            code="restarted_profile_probe_timeout",
                        ) from None
                    raise ProfileBundleBuildError(
                        "restarted profile readiness probe failed",
                        code="restarted_profile_probe_failed",
                    ) from None
                except ProfileProjectAuthorizationRequired:
                    project_blocked = True
                except Exception:
                    raise ProfileBundleBuildError(
                        "restarted profile readiness probe failed",
                        code="restarted_profile_probe_failed",
                    ) from None
                else:
                    if probe_result is not True and probe_result is not ProbeStatus.PASSED:
                        try:
                            probe_failure_code = getattr(
                                probe,
                                "last_failure_code",
                                None,
                            )
                        except Exception:
                            probe_failure_code = None
                        if (
                            type(probe_failure_code) is not str
                            or probe_failure_code not in PROFILE_PROBE_FAILURE_CODES
                        ):
                            probe_failure_code = "restarted_profile_probe_failed"
                        if (
                            probe_failure_code
                            == PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
                            and authenticated_storage_saved
                        ):
                            try:
                                cleanup_succeeded = getattr(
                                    probe,
                                    "last_cleanup_succeeded",
                                    False,
                                )
                            except Exception:
                                cleanup_succeeded = False
                            if cleanup_succeeded is True:
                                botguard_blocked = True
                            else:
                                raise ProfileBundleBuildError(
                                    "restarted profile readiness probe failed",
                                    code=probe_failure_code,
                                )
                        else:
                            raise ProfileBundleBuildError(
                                "restarted profile readiness probe failed",
                                code=probe_failure_code,
                            )

            if project_blocked or botguard_blocked:
                identity_context = ProfileBuildIdentityContext(
                    account_id=request.account_id,
                    profile_dir=profile_dir,
                    stable_fingerprint_key=fingerprint_key,
                    proxy_url=browser_proxy_url,
                    identity_key=request.identity_key,
                )
                identity_deadline = asyncio.timeout(
                    self._fresh_profile_identity_timeout
                )
                try:
                    async with identity_deadline:
                        identity_verified = await _await_if_needed(
                            self._identity_verifier(identity_context)
                        )
                except asyncio.CancelledError:
                    raise
                except ProfileBundleBuildError:
                    raise
                except TimeoutError:
                    if identity_deadline.expired():
                        raise ProfileBundleBuildError(
                            "fresh profile identity verification timed out",
                            code="fresh_profile_identity_timeout",
                        ) from None
                    raise ProfileBundleBuildError(
                        "fresh profile identity verification failed",
                        code="fresh_profile_identity_failed",
                    ) from None
                except Exception:
                    raise ProfileBundleBuildError(
                        "fresh profile identity verification failed",
                        code="fresh_profile_identity_failed",
                    ) from None
                if identity_verified is not True:
                    raise ProfileBundleBuildError(
                        "fresh profile identity verification failed",
                        code="fresh_profile_identity_failed",
                    )
                if botguard_blocked:
                    return PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
                return PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED
            return PROFILE_BUNDLE_BUILD_READINESS_PASSED
        finally:
            browser_proxy_url = ""
            if forwarder is not None:
                try:
                    await _close_forwarder_cancellation_safe(forwarder)
                except asyncio.CancelledError:
                    raise
                except ProfileBundleBuildError:
                    raise
                except Exception:
                    raise ProfileBundleBuildError(
                        "profile proxy adapter could not close",
                        code="profile_proxy_adapter_close_failed",
                    ) from None
                finally:
                    forwarder = None


async def _await_if_needed(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _positive_finite_timeout(value: object, *, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


async def _run_blocking_cancellation_safe(
    function: Callable[..., Any],
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


def _create_private_scratch(
    work_root: Path,
    filesystem_validator: FilesystemValidator,
) -> Path:
    try:
        work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_info = work_root.lstat()
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise ValueError
        os.chmod(work_root, 0o700)
        filesystem_validator(work_root.resolve())
        raw = tempfile.mkdtemp(prefix=".aispg-build-", dir=work_root)
        scratch = Path(raw)
        os.chmod(scratch, 0o700)
        return scratch
    except Exception:
        raise ProfileBundleBuildError("profile build workspace is unavailable") from None


def _validate_linux_profile_filesystem(
    root: Path,
    *,
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
) -> None:
    """Reject Windows/network-backed mounts for the Chromium profile tree."""

    if sys.platform != "linux":
        raise ProfileBundleBuildError(
            "profile build workspace requires a Linux filesystem"
        )
    try:
        resolved = root.resolve(strict=True)
        lines = mountinfo_path.read_text(encoding="utf-8").splitlines()
        matches: list[tuple[int, str]] = []
        for line in lines:
            fields, separator, trailing = line.partition(" - ")
            if not separator:
                continue
            prefix = fields.split()
            suffix = trailing.split()
            if len(prefix) < 5 or not suffix:
                continue
            mount_point = Path(_decode_mountinfo_path(prefix[4]))
            try:
                resolved.relative_to(mount_point)
            except ValueError:
                continue
            matches.append((len(mount_point.parts), suffix[0].casefold()))
        if not matches:
            raise ValueError
        filesystem = max(matches, key=lambda item: item[0])[1]
    except ProfileBundleBuildError:
        raise
    except Exception:
        raise ProfileBundleBuildError(
            "profile build workspace filesystem is unavailable"
        ) from None

    rejected = {
        "9p",
        "cifs",
        "drvfs",
        "fuseblk",
        "ntfs",
        "ntfs3",
        "prl_fs",
        "smbfs",
        "vboxsf",
    }
    if filesystem in rejected or filesystem.startswith("fuse."):
        raise ProfileBundleBuildError(
            "profile build workspace filesystem is unsupported"
        )


def _decode_mountinfo_path(value: str) -> str:
    decoded = value
    for escaped, character in (
        ("\\040", " "),
        ("\\011", "\t"),
        ("\\012", "\n"),
        ("\\134", "\\"),
    ):
        decoded = decoded.replace(escaped, character)
    return decoded


def _harden_private_tree(root: Path) -> None:
    try:
        root_info = root.lstat()
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise ValueError
        os.chmod(root, 0o700)
        for directory, names, files in os.walk(root, topdown=True, followlinks=False):
            directory_path = Path(directory)
            directory_info = directory_path.lstat()
            if stat.S_ISLNK(directory_info.st_mode) or not stat.S_ISDIR(
                directory_info.st_mode
            ):
                raise ValueError
            os.chmod(directory_path, 0o700)
            for name in names:
                child = directory_path / name
                info = child.lstat()
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    raise ValueError
                os.chmod(child, 0o700)
            for name in files:
                child = directory_path / name
                info = child.lstat()
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    raise ValueError
                os.chmod(child, 0o600)
    except Exception:
        raise ProfileBundleBuildError("profile build workspace is invalid") from None


def _remove_private_scratch(scratch: Path) -> None:
    try:
        if scratch.is_symlink():
            raise ValueError
        if scratch.exists():
            shutil.rmtree(scratch)
    except Exception:
        raise ProfileBundleBuildError(
            "profile build workspace cleanup failed"
        ) from None


def _validate_new_output_path(value: object) -> Path:
    if not isinstance(value, Path) or value.name in {"", ".", ".."}:
        raise InvalidProfileBuildRequest("profile bundle output is invalid")
    try:
        if value.exists() or value.is_symlink():
            raise InvalidProfileBuildRequest("profile bundle output already exists")
        parent = value.parent.resolve()
        if not parent.is_dir() or parent.is_symlink():
            raise InvalidProfileBuildRequest("profile bundle output is invalid")
        return parent / value.name
    except InvalidProfileBuildRequest:
        raise
    except Exception:
        raise InvalidProfileBuildRequest("profile bundle output is invalid") from None


def _hash_private_output(path: Path) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                raise ValueError
            digest = hashlib.sha256()
            while chunk := handle.read(_READ_CHUNK_BYTES):
                digest.update(chunk)
        os.chmod(path, 0o600)
        return digest.hexdigest(), info.st_size
    except Exception:
        raise ProfileBundleBuildError("profile bundle output is invalid") from None


def _unlink_new_output(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


__all__ = [
    "DEFAULT_FRESH_PROFILE_IDENTITY_TIMEOUT",
    "DEFAULT_PROFILE_BUILD_ROOT",
    "DEFAULT_RESTARTED_PROFILE_PROBE_TIMEOUT",
    "MAX_PROFILE_BUILD_STDIN_BYTES",
    "PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS",
    "PROFILE_BUILD_PRODUCER",
    "PROFILE_BUILD_REQUEST_SCHEMA",
    "FreshProfileIdentityVerifier",
    "InvalidProfileBuildRequest",
    "ProfileBuildIdentityContext",
    "ProfileBuildRequest",
    "ProfileBundleBuildError",
    "ProfileBundleBuildResult",
    "ProfileBundleBuilder",
    "parse_profile_build_request",
    "read_profile_build_stdin",
]
