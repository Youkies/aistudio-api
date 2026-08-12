from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aistudio_api.application.enrollment_service import _fingerprint_key, _proxy_ref
from aistudio_api.application.profile_bundle_builder import (
    DEFAULT_FRESH_PROFILE_IDENTITY_TIMEOUT,
    DEFAULT_RESTARTED_PROFILE_PROBE_TIMEOUT,
    MAX_PROFILE_BUILD_STDIN_BYTES,
    PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS,
    FreshProfileIdentityVerifier,
    InvalidProfileBuildRequest,
    ProfileBuildIdentityContext,
    ProfileBundleBuildError,
    ProfileBundleBuilder,
    parse_profile_build_request,
    read_profile_build_stdin,
)
from aistudio_api.application.profile_probe import (
    PROFILE_PROBE_FAILURE_CODES,
    RestartedProfileProbe,
)
from aistudio_api.application.profile_provisioner import (
    ProfileProjectAuthorizationRequired,
)
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.identity import derive_managed_account_id
from aistudio_api.infrastructure.account.persistent_login import (
    PersistentLoginResult,
)
from aistudio_api.infrastructure.account.profile_bundle import (
    ProfileBundleCodec,
    ProfileBundleSummary,
    ProfileRuntimeDescriptor,
)


IDENTITY_KEY = b"i" * 32
BUNDLE_KEY = b"b" * 32
EMAIL = "portable.builder@example.com"
PASSWORD = "SENSITIVE_PASSWORD_SENTINEL"
TOTP = "SENSITIVE_TOTP_SENTINEL"
RECOVERY = "SENSITIVE_RECOVERY_SENTINEL@example.com"
PROXY = "http://proxy-user:SENSITIVE_PROXY_SENTINEL@127.0.0.1:3128"
ACCOUNT_ID = derive_managed_account_id(EMAIL, IDENTITY_KEY)
RUNTIME = ProfileRuntimeDescriptor(
    platform="linux-amd64",
    browser_version="146.0.7680.177.5",
    wrapper_version="0.5.6",
)


def _payload(**overrides: Any) -> bytes:
    document: dict[str, Any] = {
        "schema": 1,
        "account_id": ACCOUNT_ID,
        "credentials": {
            "email": EMAIL,
            "password": PASSWORD,
            "totp_secret": TOTP,
            "recovery_email": RECOVERY,
            "ui_locale": "en-US",
        },
        "proxy_url": PROXY,
        "identity_key_b64": base64.b64encode(IDENTITY_KEY).decode("ascii"),
        "bundle_key_b64": base64.b64encode(BUNDLE_KEY).decode("ascii"),
    }
    document.update(overrides)
    return json.dumps(document).encode("utf-8")


def _request():
    return parse_profile_build_request(_payload())


class FakeLogin:
    def __init__(
        self,
        events: list[str],
        result: PersistentLoginResult,
        *,
        wait: asyncio.Event | None = None,
    ) -> None:
        self.events = events
        self.result = result
        self.wait = wait

    async def login(self, **kwargs: Any) -> PersistentLoginResult:
        self.events.append("login")
        assert kwargs["stable_fingerprint_key"] == _fingerprint_key(ACCOUNT_ID)
        assert kwargs["proxy_url"] == "http://127.0.0.1:43123"
        assert isinstance(kwargs["bootstrap_cookies"], tuple)
        profile = Path(kwargs["profile_dir"])
        default = profile / "Default"
        default.mkdir(mode=0o777)
        (default / "Cookies").write_text(
            "SENSITIVE_PROFILE_SENTINEL",
            encoding="utf-8",
        )
        os.chmod(default / "Cookies", 0o666)
        if self.wait is not None:
            await self.wait.wait()
        return self.result


class FakeForwarder:
    def __init__(
        self,
        events: list[str],
        *,
        close_error: bool = False,
    ) -> None:
        self.events = events
        self.close_error = close_error

    @property
    def browser_proxy_url(self) -> str:
        return "http://127.0.0.1:43123"

    async def start(self) -> "FakeForwarder":
        self.events.append("forwarder-start")
        return self

    async def close(self) -> None:
        self.events.append("forwarder-close")
        if self.close_error:
            raise RuntimeError("SENSITIVE_CLOSE_SENTINEL")


class TrackingCodec:
    def __init__(self, key: bytes, events: list[str]) -> None:
        self.codec = ProfileBundleCodec(key)
        self.events = events

    def export(self, output_path: Path, **kwargs: Any) -> ProfileBundleSummary:
        self.events.append("export")
        assert "forwarder-close" in self.events
        profile = Path(kwargs["profile_dir"])
        for directory, names, files in os.walk(profile):
            assert stat.S_IMODE(Path(directory).stat().st_mode) == 0o700
            for name in names:
                assert stat.S_IMODE((Path(directory) / name).stat().st_mode) == 0o700
            for name in files:
                assert stat.S_IMODE((Path(directory) / name).stat().st_mode) == 0o600
        manifest = json.loads((profile.parent / "manifest.json").read_text())
        assert manifest["fingerprint_key"] == _fingerprint_key(ACCOUNT_ID)
        assert manifest["proxy_ref"] == _proxy_ref(ACCOUNT_ID, PROXY)
        return self.codec.export(output_path, **kwargs)


def _builder(
    tmp_path: Path,
    events: list[str],
    *,
    login_result: PersistentLoginResult | None = None,
    probe: Any = None,
    identity_verifier: Any = None,
    forwarder_close_error: bool = False,
    wait: asyncio.Event | None = None,
    probe_timeout: float = DEFAULT_RESTARTED_PROFILE_PROBE_TIMEOUT,
    identity_timeout: float = DEFAULT_FRESH_PROFILE_IDENTITY_TIMEOUT,
    codec_factory: Any = None,
    store_factory: Any = None,
) -> ProfileBundleBuilder:
    result = login_result or PersistentLoginResult(
        "completed",
        storage_state={"cookies": [], "origins": []},
    )

    async def default_probe(_context: Any) -> bool:
        events.append("probe")
        return True

    async def default_identity(_context: Any) -> bool:
        events.append("identity")
        return True

    dependencies: dict[str, Any] = {}
    if codec_factory is not None:
        dependencies["codec_factory"] = codec_factory
    if store_factory is not None:
        dependencies["store_factory"] = store_factory

    return ProfileBundleBuilder(
        work_root=tmp_path / "work",
        login_service=FakeLogin(events, result, wait=wait),
        probe_factory=lambda key: probe or default_probe,
        identity_verifier=identity_verifier or default_identity,
        forwarder_factory=lambda _url: FakeForwarder(
            events,
            close_error=forwarder_close_error,
        ),
        codec_factory=dependencies.pop(
            "codec_factory",
            lambda key: TrackingCodec(key, events),
        ),
        runtime_provider=lambda: RUNTIME,
        filesystem_validator=lambda _root: None,
        restarted_profile_probe_timeout=probe_timeout,
        fresh_profile_identity_timeout=identity_timeout,
        **dependencies,
    )


def test_strict_request_parser_verifies_hmac_and_hides_every_secret() -> None:
    request = _request()

    assert request.account_id == ACCOUNT_ID
    assert request.identity_key == IDENTITY_KEY
    assert request.bundle_key == BUNDLE_KEY
    assert request.credentials.email == EMAIL
    rendered = repr(request)
    for secret in (EMAIL, PASSWORD, TOTP, RECOVERY, PROXY, "696969"):
        assert secret not in rendered


def test_strict_request_parser_normalizes_repr_hidden_bootstrap_cookies() -> None:
    cookie_secret = "SENSITIVE_COOKIE_SENTINEL"
    request = parse_profile_build_request(
        _payload(
            bootstrap_cookies=[
                {
                    "name": "SID",
                    "value": cookie_secret,
                    "domain": ".google.com",
                    "path": "/",
                    "expires": -1,
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "None",
                }
            ]
        )
    )

    assert request.bootstrap_cookies == (
        {
            "name": "SID",
            "value": cookie_secret,
            "domain": ".google.com",
            "path": "/",
            "httpOnly": True,
            "secure": True,
            "sameSite": "None",
        },
    )
    assert cookie_secret not in repr(request)


def test_strict_request_parser_preserves_host_cookie_url_and_missing_samesite() -> None:
    cookie_secret = "SENSITIVE_HOST_COOKIE_SENTINEL"
    request = parse_profile_build_request(
        _payload(
            bootstrap_cookies=[
                {
                    "name": "__Host-session",
                    "value": cookie_secret,
                    "url": "https://accounts.google.com/",
                    "httpOnly": True,
                    "secure": True,
                    "partitionKey": "https://google.com",
                }
            ]
        )
    )

    assert request.bootstrap_cookies == (
        {
            "name": "__Host-session",
            "value": cookie_secret,
            "url": "https://accounts.google.com/",
            "httpOnly": True,
            "secure": True,
            "partitionKey": "https://google.com",
        },
    )
    assert "sameSite" not in request.bootstrap_cookies[0]
    assert "domain" not in request.bootstrap_cookies[0]
    assert "path" not in request.bootstrap_cookies[0]
    assert cookie_secret not in repr(request)


@pytest.mark.parametrize(
    "cookies",
    [
        [{"name": "SID", "value": "x", "domain": ".google.com"}],
        [{"name": "SID", "value": "x"}],
        [
            {
                "name": "SID",
                "value": "x",
                "url": "https://accounts.google.com/",
                "domain": "accounts.google.com",
                "path": "/",
            }
        ],
        [
            {
                "name": "SID",
                "value": "x",
                "url": "https://accounts.google.com/?secret=query",
            }
        ],
        [
            {
                "name": "SID",
                "value": "x",
                "url": "https://accounts.google.com/",
                "partitionKey": "https://google.com/not-an-origin",
            }
        ],
        [
            {
                "name": "SID",
                "value": "x",
                "domain": ".google.com",
                "path": "/",
                "unexpected": "value",
            }
        ],
        [
            {
                "name": "SID",
                "value": "x",
                "domain": ".google.com",
                "path": "/",
                "sameSite": "invalid",
            }
        ],
    ],
)
def test_strict_request_parser_rejects_invalid_bootstrap_cookies(cookies) -> None:
    with pytest.raises(InvalidProfileBuildRequest):
        parse_profile_build_request(_payload(bootstrap_cookies=cookies))


@pytest.mark.parametrize(
    "payload",
    [
        b"{}",
        _payload(schema=True),
        _payload(schema=2),
        _payload(account_id="acc_" + "0" * 64),
        _payload(extra="not-allowed"),
        _payload(proxy_url="http://127.0.0.1"),
        _payload(proxy_url="https://user:pass@127.0.0.1:443"),
        _payload(identity_key_b64="not-base64"),
        _payload(bundle_key_b64=base64.b64encode(b"short").decode()),
    ],
)
def test_strict_request_parser_rejects_invalid_documents(payload: bytes) -> None:
    with pytest.raises(InvalidProfileBuildRequest) as caught:
        parse_profile_build_request(payload)
    assert str(caught.value) == "profile build request is invalid"
    assert caught.value.__cause__ is None


def test_strict_request_parser_requires_exact_credentials_fields() -> None:
    document = json.loads(_payload())
    document["credentials"]["unexpected"] = "SENSITIVE_EXTRA_SENTINEL"
    with pytest.raises(InvalidProfileBuildRequest):
        parse_profile_build_request(json.dumps(document).encode())


def test_bounded_stdin_rejects_oversize_without_echo() -> None:
    with pytest.raises(InvalidProfileBuildRequest) as caught:
        read_profile_build_stdin(io.BytesIO(b"x" * (MAX_PROFILE_BUILD_STDIN_BYTES + 1)))
    assert "x" * 100 not in str(caught.value)


def test_passed_build_closes_forwarder_before_atomic_export_and_cleans_plaintext(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        output = tmp_path / "passed.bundle"
        result = await _builder(tmp_path, events).build(_request(), output)

        assert result.status == "built"
        assert result.readiness == "passed"
        assert len(result.sha256) == 64
        assert result.bundle_bytes == output.stat().st_size
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
        assert events == [
            "forwarder-start",
            "login",
            "probe",
            "forwarder-close",
            "export",
        ]
        assert list((tmp_path / "work").iterdir()) == []

        extracted = ProfileBundleCodec(BUNDLE_KEY).extract(
            output,
            tmp_path / "extracted",
            expected_account_id=ACCOUNT_ID,
            expected_fingerprint_key=_fingerprint_key(ACCOUNT_ID),
            expected_runtime=RUNTIME,
        )
        assert extracted.manifest.proxy_url == PROXY
        assert (extracted.profile_dir / "Default" / "Cookies").read_text() == (
            "SENSITIVE_PROFILE_SENTINEL"
        )

    asyncio.run(scenario())


def test_login_project_blocker_requires_fresh_identity_then_exports(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []

        async def identity(context: ProfileBuildIdentityContext) -> bool:
            events.append("identity")
            assert context.account_id == ACCOUNT_ID
            assert context.identity_key == IDENTITY_KEY
            assert context.proxy_url == "http://127.0.0.1:43123"
            return True

        output = tmp_path / "blocked.bundle"
        builder = _builder(
            tmp_path,
            events,
            login_result=PersistentLoginResult(
                "manual_attention",
                "project_api_key_required",
            ),
            identity_verifier=identity,
        )
        result = await builder.build(_request(), output)

        assert result.status == "built_blocked"
        assert result.readiness == "project_api_key_required"
        assert events == [
            "forwarder-start",
            "login",
            "identity",
            "forwarder-close",
            "export",
        ]
        assert output.is_file()

    asyncio.run(scenario())


def test_probe_project_blocker_still_requires_separate_fresh_identity(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []

        async def blocked_probe(_context: Any) -> bool:
            events.append("probe")
            raise ProfileProjectAuthorizationRequired()

        async def identity(_context: Any) -> bool:
            events.append("identity")
            return True

        result = await _builder(
            tmp_path,
            events,
            probe=blocked_probe,
            identity_verifier=identity,
        ).build(_request(), tmp_path / "probe-blocked.bundle")

        assert result.status == "built_blocked"
        assert events.index("identity") > events.index("probe")
        assert events.index("forwarder-close") > events.index("identity")

    asyncio.run(scenario())


@pytest.mark.parametrize("auth_collection", ["cookies", "origins"])
def test_exact_botguard_blocker_with_saved_auth_and_clean_probe_exports(
    tmp_path: Path,
    auth_collection: str,
) -> None:
    class BotGuardBlockedProbe:
        last_failure_code = PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
        last_cleanup_succeeded = True

        async def __call__(self, _context: Any) -> bool:
            events.append("probe")
            return False

    async def scenario() -> None:
        events.clear()

        async def identity(_context: ProfileBuildIdentityContext) -> bool:
            events.append("identity")
            return True

        storage_state = {"cookies": [], "origins": []}
        storage_state[auth_collection] = [
            {"safe_shape": "SENSITIVE_AUTH_STORAGE_SENTINEL"}
        ]
        output = tmp_path / f"botguard-{auth_collection}.bundle"
        result = await _builder(
            tmp_path,
            events,
            login_result=PersistentLoginResult(
                "completed",
                storage_state=storage_state,
            ),
            probe=BotGuardBlockedProbe(),
            identity_verifier=identity,
        ).build(_request(), output)

        assert result.status == "built_blocked"
        assert result.readiness == PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
        assert events == [
            "forwarder-start",
            "login",
            "probe",
            "identity",
            "forwarder-close",
            "export",
        ]
        extracted = ProfileBundleCodec(BUNDLE_KEY).extract(
            output,
            tmp_path / f"botguard-{auth_collection}-extracted",
            expected_account_id=ACCOUNT_ID,
            expected_fingerprint_key=_fingerprint_key(ACCOUNT_ID),
            expected_runtime=RUNTIME,
        )
        assert (
            extracted.manifest.build_readiness
            == PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
        )
        assert b"SENSITIVE_AUTH_STORAGE_SENTINEL" not in output.read_bytes()

    events: list[str] = []
    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("storage_state", "cleanup_succeeded"),
    [
        ({"cookies": [], "origins": []}, True),
        ({"cookies": [{"name": "SID"}], "origins": []}, False),
    ],
)
def test_botguard_blocker_requires_saved_auth_and_probe_cleanup_evidence(
    tmp_path: Path,
    storage_state: dict[str, Any],
    cleanup_succeeded: bool,
) -> None:
    class BotGuardBlockedProbe:
        last_failure_code = PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
        last_cleanup_succeeded = cleanup_succeeded

        async def __call__(self, _context: Any) -> bool:
            events.append("probe")
            return False

    async def scenario() -> None:
        output = tmp_path / f"botguard-denied-{cleanup_succeeded}.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult(
                    "completed",
                    storage_state=storage_state,
                ),
                probe=BotGuardBlockedProbe(),
            ).build(_request(), output)

        assert caught.value.code == PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
        assert str(caught.value) == "restarted profile readiness probe failed"
        assert "identity" not in events
        assert "export" not in events
        assert not output.exists()

    events: list[str] = []
    asyncio.run(scenario())


@pytest.mark.parametrize("identity_mode", ["false", "timeout"])
def test_botguard_blocker_requires_fresh_identity_success(
    tmp_path: Path,
    identity_mode: str,
) -> None:
    class BotGuardBlockedProbe:
        last_failure_code = PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
        last_cleanup_succeeded = True

        async def __call__(self, _context: Any) -> bool:
            events.append("probe")
            return False

    async def scenario() -> None:
        never = asyncio.Event()

        async def identity(_context: ProfileBuildIdentityContext) -> bool:
            events.append("identity")
            if identity_mode == "timeout":
                await never.wait()
            return False

        output = tmp_path / f"botguard-identity-{identity_mode}.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult(
                    "completed",
                    storage_state={
                        "cookies": [{"name": "SID"}],
                        "origins": [],
                    },
                ),
                probe=BotGuardBlockedProbe(),
                identity_verifier=identity,
                identity_timeout=0.01,
            ).build(_request(), output)

        expected_code = (
            "fresh_profile_identity_timeout"
            if identity_mode == "timeout"
            else "fresh_profile_identity_failed"
        )
        assert caught.value.code == expected_code
        assert "export" not in events
        assert not output.exists()

    events: list[str] = []
    asyncio.run(scenario())


def test_project_blocker_identity_mismatch_never_exports(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []

        async def mismatch(_context: Any) -> bool:
            events.append("identity")
            return False

        output = tmp_path / "must-not-exist.bundle"
        builder = _builder(
            tmp_path,
            events,
            login_result=PersistentLoginResult(
                "manual_attention",
                "project_api_key_required",
            ),
            identity_verifier=mismatch,
        )
        with pytest.raises(ProfileBundleBuildError) as caught:
            await builder.build(_request(), output)

        assert str(caught.value) == "fresh profile identity verification failed"
        assert caught.value.code == "fresh_profile_identity_failed"
        assert not output.exists()
        assert "export" not in events
        assert list((tmp_path / "work").iterdir()) == []

    asyncio.run(scenario())


def test_non_project_login_failure_never_exports_or_leaks_error(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        output = tmp_path / "failure.bundle"
        builder = _builder(
            tmp_path,
            events,
            login_result=PersistentLoginResult(
                "failed",
                "SENSITIVE_LOGIN_ERROR_SENTINEL",
            ),
        )
        with pytest.raises(ProfileBundleBuildError) as caught:
            await builder.build(_request(), output)

        assert str(caught.value) == "persistent profile login failed"
        assert caught.value.code == "login_failed"
        assert "SENSITIVE_LOGIN_ERROR_SENTINEL" not in repr(caught.value)
        assert not output.exists()
        assert "export" not in events

    asyncio.run(scenario())


def test_completed_login_with_invalid_storage_state_has_phase_code(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        output = tmp_path / "invalid-login-completion.bundle"

        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult("completed"),
            ).build(_request(), output)

        assert caught.value.code == "login_completion_invalid"
        assert str(caught.value) == "persistent profile login completion is invalid"
        assert events.count("forwarder-close") == 1
        assert "probe" not in events
        assert "export" not in events
        assert not output.exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("project_blocked", [False, True])
def test_generation_auth_storage_failure_has_phase_code(
    tmp_path: Path,
    project_blocked: bool,
) -> None:
    class FailingAuthStore(AccountStore):
        def save_generation_auth(
            self,
            account_id: str,
            generation_id: str,
            storage_state: dict[str, Any],
        ) -> Path:
            raise RuntimeError("SENSITIVE_AUTH_STORAGE_SENTINEL")

    async def scenario() -> None:
        events: list[str] = []
        output = tmp_path / f"auth-storage-{project_blocked}.bundle"
        login_result = None
        if project_blocked:
            login_result = PersistentLoginResult(
                "manual_attention",
                "project_api_key_required",
            )

        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=login_result,
                store_factory=FailingAuthStore,
            ).build(_request(), output)

        assert caught.value.code == "profile_auth_storage_failed"
        assert str(caught.value) == "profile authentication storage failed"
        assert "SENSITIVE_AUTH_STORAGE_SENTINEL" not in repr(caught.value)
        assert events.count("forwarder-close") == 1
        assert "probe" not in events
        assert "identity" not in events
        assert "export" not in events
        assert not output.exists()

    asyncio.run(scenario())


def test_false_restarted_probe_result_has_phase_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []

        async def failed_probe(_context: Any) -> bool:
            events.append("probe")
            return False

        output = tmp_path / "probe-false.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                probe=failed_probe,
            ).build(_request(), output)

        assert caught.value.code == "restarted_profile_probe_failed"
        assert str(caught.value) == "restarted profile readiness probe failed"
        assert events.count("forwarder-close") == 1
        assert "export" not in events
        assert not output.exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_code", sorted(PROFILE_PROBE_FAILURE_CODES))
def test_false_restarted_probe_uses_exact_diagnostic_allowlist(
    tmp_path: Path,
    failure_code: str,
) -> None:
    class DiagnosedProbe:
        property_reads = 0

        @property
        def last_failure_code(self) -> str:
            self.property_reads += 1
            return failure_code

        async def __call__(self, _context: Any) -> bool:
            return False

    async def scenario() -> None:
        events: list[str] = []
        probe = DiagnosedProbe()

        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                probe=probe,
            ).build(_request(), tmp_path / f"{failure_code}.bundle")

        assert caught.value.code == failure_code
        assert str(caught.value) == "restarted profile readiness probe failed"
        assert probe.property_reads == 1
        assert events.count("forwarder-close") == 1
        assert "export" not in events

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "unsafe_code",
    [
        None,
        "SENSITIVE_VALID_LOOKING_CODE",
        ["restarted_profile_probe_empty_output"],
    ],
)
def test_false_restarted_probe_rejects_unknown_or_non_string_diagnostic(
    tmp_path: Path,
    unsafe_code: object,
) -> None:
    class UnsafeProbe:
        @property
        def last_failure_code(self) -> object:
            return unsafe_code

        async def __call__(self, _context: Any) -> bool:
            return False

    async def scenario() -> None:
        output = tmp_path / "unsafe-probe-code.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                [],
                probe=UnsafeProbe(),
            ).build(_request(), output)

        assert caught.value.code == "restarted_profile_probe_failed"
        assert "SENSITIVE_VALID_LOOKING_CODE" not in repr(caught.value)
        assert not output.exists()

    asyncio.run(scenario())


def test_false_restarted_probe_property_failure_uses_generic_phase_code(
    tmp_path: Path,
) -> None:
    class RaisingPropertyProbe:
        @property
        def last_failure_code(self) -> str:
            raise RuntimeError("SENSITIVE_PROPERTY_SENTINEL")

        async def __call__(self, _context: Any) -> bool:
            return False

    async def scenario() -> None:
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                [],
                probe=RaisingPropertyProbe(),
            ).build(_request(), tmp_path / "raising-property.bundle")

        assert caught.value.code == "restarted_profile_probe_failed"
        assert "SENSITIVE_PROPERTY_SENTINEL" not in repr(caught.value)

    asyncio.run(scenario())


def test_false_restarted_probe_rejects_hostile_string_subclass(
    tmp_path: Path,
) -> None:
    class HostileCode(str):
        def __hash__(self) -> int:
            raise RuntimeError("SENSITIVE_HASH_SENTINEL")

        def __eq__(self, _other: object) -> bool:
            raise RuntimeError("SENSITIVE_EQUALITY_SENTINEL")

    class HostileProbe:
        last_failure_code = HostileCode(
            "restarted_profile_probe_empty_output"
        )

        async def __call__(self, _context: Any) -> bool:
            return False

    async def scenario() -> None:
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                [],
                probe=HostileProbe(),
            ).build(_request(), tmp_path / "hostile-code.bundle")

        assert caught.value.code == "restarted_profile_probe_failed"
        rendered = repr(caught.value)
        assert "SENSITIVE_HASH_SENTINEL" not in rendered
        assert "SENSITIVE_EQUALITY_SENTINEL" not in rendered

    asyncio.run(scenario())


def test_profile_bundle_export_exception_has_phase_code(tmp_path: Path) -> None:
    class FailingCodec:
        def export(self, _output_path: Path, **_kwargs: Any) -> None:
            raise RuntimeError("SENSITIVE_EXPORT_SENTINEL")

    async def scenario() -> None:
        events: list[str] = []
        output = tmp_path / "export-failed.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                codec_factory=lambda _key: FailingCodec(),
            ).build(_request(), output)

        assert caught.value.code == "profile_bundle_export_failed"
        assert str(caught.value) == "profile bundle export failed"
        assert "SENSITIVE_EXPORT_SENTINEL" not in repr(caught.value)
        assert events.count("forwarder-close") == 1
        assert not output.exists()

    asyncio.run(scenario())


def test_phase_wrapper_preserves_existing_static_build_error(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []

        async def static_probe_failure(_context: Any) -> bool:
            raise ProfileBundleBuildError(
                "static probe failure",
                code="identity_unverified",
            )

        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                probe=static_probe_failure,
            ).build(_request(), tmp_path / "static-preserved.bundle")

        assert caught.value.code == "identity_unverified"
        assert str(caught.value) == "static probe failure"
        assert events.count("forwarder-close") == 1
        assert "export" not in events

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("reason", "expected_code"),
    [
        ("auth_seed_failed", "auth_seed_failed"),
        ("auth_seed_identity_probe_timeout", "auth_seed_identity_probe_timeout"),
        ("login_navigation_timeout", "login_navigation_timeout"),
        ("login_timeout", "login_timeout"),
        ("login_email_next_disabled", "login_email_next_disabled"),
        ("login_email_value_missing", "login_email_value_missing"),
        (
            "login_password_successor_visible",
            "login_password_successor_visible",
        ),
        ("login_email_stalled", "login_email_stalled"),
        ("login_password_stalled", "login_password_stalled"),
        ("login_recovery_email_stalled", "login_recovery_email_stalled"),
        ("login_otp_stalled", "login_otp_stalled"),
        ("login_choose_account_stalled", "login_choose_account_stalled"),
        ("login_selection_stalled", "login_selection_stalled"),
        ("login_manual_stalled", "login_manual_stalled"),
        ("login_phone_stalled", "login_phone_stalled"),
        ("login_unknown_stalled", "login_unknown_stalled"),
        ("login_email_form_unavailable", "login_email_form_unavailable"),
        ("login_password_form_unavailable", "login_password_form_unavailable"),
        (
            "login_recovery_email_form_unavailable",
            "login_recovery_email_form_unavailable",
        ),
        ("login_otp_form_unavailable", "login_otp_form_unavailable"),
        (
            "login_choose_account_form_unavailable",
            "login_choose_account_form_unavailable",
        ),
        (
            "login_selection_form_unavailable",
            "login_selection_form_unavailable",
        ),
        ("login_manual_form_unavailable", "login_manual_form_unavailable"),
        ("login_phone_form_unavailable", "login_phone_form_unavailable"),
        ("login_unknown_form_unavailable", "login_unknown_form_unavailable"),
        ("aistudio_navigation_failed", "aistudio_navigation_failed"),
        ("identity_unverified", "identity_unverified"),
        ("profile_cleanup_failed", "profile_cleanup_failed"),
        ("login_future_stage_timeout", "login_retryable"),
        ("SENSITIVE_UNKNOWN_REASON_SENTINEL", "login_retryable"),
        (None, "login_retryable"),
    ],
)
def test_retryable_login_reasons_use_only_static_allowlisted_error_codes(
    tmp_path: Path,
    reason: str | None,
    expected_code: str,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        output = tmp_path / f"{expected_code}-{len(events)}.bundle"
        builder = _builder(
            tmp_path,
            events,
            login_result=PersistentLoginResult("retryable", reason),
        )

        with pytest.raises(ProfileBundleBuildError) as caught:
            await builder.build(_request(), output)

        assert caught.value.code == expected_code
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,63}", caught.value.code)
        assert str(caught.value) == "persistent profile login failed"
        assert "SENSITIVE_UNKNOWN_REASON_SENTINEL" not in repr(caught.value)
        assert not output.exists()
        assert "export" not in events

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status", "reason", "expected_code"),
    [
        ("failed", "account_not_found", "account_not_found"),
        ("failed", "signin_failed", "signin_failed"),
        ("failed", "SENSITIVE_UNKNOWN_FAILURE", "login_failed"),
        ("manual_attention", "captcha", "captcha"),
        ("manual_attention", "manual_challenge", "manual_challenge"),
        (
            "manual_attention",
            "one_time_code_required",
            "one_time_code_required",
        ),
        (
            "manual_attention",
            "SENSITIVE_UNKNOWN_MANUAL_REASON",
            "manual_attention",
        ),
    ],
)
def test_failed_and_manual_login_reasons_preserve_only_static_allowlist(
    tmp_path: Path,
    status: str,
    reason: str,
    expected_code: str,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult(status, reason),
            ).build(_request(), tmp_path / f"{expected_code}.bundle")

        assert caught.value.code == expected_code
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,63}", caught.value.code)
        assert "SENSITIVE_UNKNOWN" not in repr(caught.value)
        assert "export" not in events

    asyncio.run(scenario())


def test_every_known_retryable_code_matches_public_error_code_contract() -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    assert builder_module._KNOWN_LOGIN_RETRYABLE_CODES
    assert builder_module._LOGIN_STALLED_CODES == {
        "login_choose_account_stalled",
        "login_selection_stalled",
        "login_manual_stalled",
        "login_phone_stalled",
        "login_email_stalled",
        "login_password_stalled",
        "login_recovery_email_stalled",
        "login_otp_stalled",
        "login_unknown_stalled",
    }
    assert builder_module._LOGIN_FORM_UNAVAILABLE_CODES == {
        "login_choose_account_form_unavailable",
        "login_selection_form_unavailable",
        "login_manual_form_unavailable",
        "login_phone_form_unavailable",
        "login_email_form_unavailable",
        "login_password_form_unavailable",
        "login_recovery_email_form_unavailable",
        "login_otp_form_unavailable",
        "login_unknown_form_unavailable",
    }
    assert builder_module._KNOWN_LOGIN_FAILED_CODES == {
        "account_not_found",
        "signin_failed",
    }
    assert builder_module._KNOWN_LOGIN_MANUAL_CODES == {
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
    assert all(
        re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
        for code in (
            builder_module._KNOWN_LOGIN_RETRYABLE_CODES
            | builder_module._KNOWN_LOGIN_FAILED_CODES
            | builder_module._KNOWN_LOGIN_MANUAL_CODES
        )
    )


def test_default_verification_budgets_keep_each_build_path_below_fifteen_minutes() -> None:
    assert DEFAULT_RESTARTED_PROFILE_PROBE_TIMEOUT == 120.0
    assert DEFAULT_FRESH_PROFILE_IDENTITY_TIMEOUT == 150.0
    assert 630.0 + DEFAULT_RESTARTED_PROFILE_PROBE_TIMEOUT < 900.0
    assert 630.0 + DEFAULT_FRESH_PROFILE_IDENTITY_TIMEOUT < 900.0


@pytest.mark.parametrize(
    ("option", "invalid"),
    [
        ("restarted_profile_probe_timeout", 0),
        ("restarted_profile_probe_timeout", float("nan")),
        ("restarted_profile_probe_timeout", float("inf")),
        ("fresh_profile_identity_timeout", -1),
        ("fresh_profile_identity_timeout", False),
        ("fresh_profile_identity_timeout", "150"),
    ],
)
def test_verification_deadlines_require_positive_finite_numbers(
    option: str,
    invalid: object,
) -> None:
    with pytest.raises(ValueError, match=rf"^{option} must be a positive finite number$"):
        ProfileBundleBuilder(**{option: invalid})


def test_restarted_profile_probe_deadline_cancels_client_and_never_exports(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        never = asyncio.Event()

        class HangingClient:
            async def warmup(self) -> None:
                events.append("probe-warmup")
                await never.wait()

            async def generate_content(self, **_kwargs: Any) -> object:
                raise AssertionError("generate must not run")

            async def close(self) -> None:
                events.append("probe-client-close")

        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: HangingClient(),
        )
        output = tmp_path / "probe-timeout.bundle"

        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                probe=probe,
                probe_timeout=0.01,
            ).build(_request(), output)

        assert caught.value.code == "restarted_profile_probe_timeout"
        assert str(caught.value) == "restarted profile readiness probe timed out"
        assert events.count("probe-client-close") == 1
        assert events.count("forwarder-close") == 1
        assert "export" not in events
        assert not output.exists()
        assert list((tmp_path / "work").iterdir()) == []
        for secret in (PASSWORD, TOTP, RECOVERY, PROXY):
            assert secret not in repr(caught.value)

    asyncio.run(scenario())


@pytest.mark.parametrize("hang_stage", ["launch", "page"])
def test_fresh_identity_deadline_covers_launch_and_page_helpers_and_closes_once(
    monkeypatch,
    tmp_path: Path,
    hang_stage: str,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    async def scenario() -> None:
        events: list[str] = []
        never = asyncio.Event()

        class Page:
            async def goto(self, *_args: Any, **_kwargs: Any) -> object:
                events.append("identity-goto")
                await never.wait()
                raise AssertionError("unreachable")

            async def close(self) -> None:
                events.append("identity-page-close")

        class Context:
            async def new_page(self) -> Page:
                events.append("identity-new-page")
                return Page()

            async def close(self) -> None:
                events.append("identity-context-close")

        async def launch(*_args: Any, **_kwargs: Any) -> Context:
            events.append("identity-launch")
            if hang_stage == "launch":
                await never.wait()
            return Context()

        monkeypatch.setattr(
            builder_module,
            "async_launch_persistent_context",
            launch,
        )
        output = tmp_path / f"identity-{hang_stage}-timeout.bundle"

        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult(
                    "manual_attention",
                    "project_api_key_required",
                ),
                identity_verifier=FreshProfileIdentityVerifier(),
                identity_timeout=0.01,
            ).build(_request(), output)

        assert caught.value.code == "fresh_profile_identity_timeout"
        assert str(caught.value) == "fresh profile identity verification timed out"
        expected_close_count = 0 if hang_stage == "launch" else 1
        assert events.count("identity-page-close") == expected_close_count
        assert events.count("identity-context-close") == expected_close_count
        assert events.count("forwarder-close") == 1
        assert "export" not in events
        assert not output.exists()
        assert list((tmp_path / "work").iterdir()) == []
        for secret in (PASSWORD, TOTP, RECOVERY, PROXY):
            assert secret not in repr(caught.value)

    asyncio.run(scenario())


@pytest.mark.parametrize("verification", ["probe", "identity"])
def test_upstream_timeout_errors_remain_sanitized_ordinary_failures(
    tmp_path: Path,
    verification: str,
) -> None:
    async def scenario() -> None:
        events: list[str] = []

        async def upstream_timeout(_context: Any) -> bool:
            events.append(verification)
            raise TimeoutError("SENSITIVE_UPSTREAM_TIMEOUT_SENTINEL")

        expected_message = "restarted profile readiness probe failed"
        expected_code = "restarted_profile_probe_failed"
        builder_options: dict[str, Any] = {"probe": upstream_timeout}
        if verification == "identity":
            expected_message = "fresh profile identity verification failed"
            expected_code = "fresh_profile_identity_failed"
            builder_options = {
                "login_result": PersistentLoginResult(
                    "manual_attention",
                    "project_api_key_required",
                ),
                "identity_verifier": upstream_timeout,
            }
        output = tmp_path / f"upstream-{verification}-timeout.bundle"

        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                **builder_options,
            ).build(_request(), output)

        assert caught.value.code == expected_code
        assert str(caught.value) == expected_message
        assert "SENSITIVE_UPSTREAM_TIMEOUT_SENTINEL" not in repr(caught.value)
        assert events.count("forwarder-close") == 1
        assert "export" not in events
        assert not output.exists()

    asyncio.run(scenario())


def test_caller_cancellation_during_probe_propagates_after_exactly_once_cleanup(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        started = asyncio.Event()
        never = asyncio.Event()

        class HangingClient:
            async def warmup(self) -> None:
                events.append("probe-warmup")
                started.set()
                await never.wait()

            async def generate_content(self, **_kwargs: Any) -> object:
                raise AssertionError("generate must not run")

            async def close(self) -> None:
                events.append("probe-client-close")

        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: HangingClient(),
        )
        output = tmp_path / "probe-cancelled.bundle"
        task = asyncio.create_task(
            _builder(
                tmp_path,
                events,
                probe=probe,
                probe_timeout=60.0,
            ).build(_request(), output)
        )
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert events.count("probe-client-close") == 1
        assert events.count("forwarder-close") == 1
        assert "export" not in events
        assert not output.exists()
        assert list((tmp_path / "work").iterdir()) == []

    asyncio.run(scenario())


def test_caller_cancellation_during_fresh_identity_propagates_after_cleanup(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    async def scenario() -> None:
        events: list[str] = []
        started = asyncio.Event()
        never = asyncio.Event()

        class Page:
            async def goto(self, *_args: Any, **_kwargs: Any) -> object:
                events.append("identity-goto")
                started.set()
                await never.wait()
                raise AssertionError("unreachable")

            async def close(self) -> None:
                events.append("identity-page-close")

        class Context:
            async def new_page(self) -> Page:
                return Page()

            async def close(self) -> None:
                events.append("identity-context-close")

        async def launch(*_args: Any, **_kwargs: Any) -> Context:
            return Context()

        monkeypatch.setattr(
            builder_module,
            "async_launch_persistent_context",
            launch,
        )
        output = tmp_path / "identity-cancelled.bundle"
        task = asyncio.create_task(
            _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult(
                    "manual_attention",
                    "project_api_key_required",
                ),
                identity_verifier=FreshProfileIdentityVerifier(),
                identity_timeout=60.0,
            ).build(_request(), output)
        )
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert events.count("identity-page-close") == 1
        assert events.count("identity-context-close") == 1
        assert events.count("forwarder-close") == 1
        assert "export" not in events
        assert not output.exists()
        assert list((tmp_path / "work").iterdir()) == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "invalid_code",
    [
        "échec",
        "Login_failed",
        "1login_failed",
        "login-failed",
        "a" * 65,
        "",
    ],
)
def test_profile_build_error_rejects_non_ascii_or_malformed_codes(
    invalid_code: str,
) -> None:
    error = ProfileBundleBuildError("static message", code=invalid_code)

    assert error.code == "profile_build_failed"


def test_cancellation_closes_forwarder_and_removes_plaintext(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        never = asyncio.Event()
        output = tmp_path / "cancelled.bundle"
        task = asyncio.create_task(
            _builder(tmp_path, events, wait=never).build(_request(), output)
        )
        while "login" not in events:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert events[-1] == "forwarder-close"
        assert not output.exists()
        assert list((tmp_path / "work").iterdir()) == []

    asyncio.run(scenario())


def test_forwarder_close_failure_prevents_export(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        output = tmp_path / "close-failed.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                forwarder_close_error=True,
            ).build(_request(), output)

        assert str(caught.value) == "profile proxy adapter could not close"
        assert caught.value.code == "profile_proxy_adapter_close_failed"
        assert "export" not in events
        assert not output.exists()

    asyncio.run(scenario())


def test_existing_output_is_never_overwritten(tmp_path: Path) -> None:
    output = tmp_path / "existing.bundle"
    output.write_bytes(b"keep-me")

    async def scenario() -> None:
        with pytest.raises(InvalidProfileBuildRequest):
            await _builder(tmp_path, []).build(_request(), output)

    asyncio.run(scenario())
    assert output.read_bytes() == b"keep-me"


@pytest.mark.parametrize("readiness", [None, "", "unexpected_readiness"])
def test_build_rejects_every_unapproved_status_readiness_combination(
    tmp_path: Path,
    readiness: object,
) -> None:
    class InvalidReadinessBuilder(ProfileBundleBuilder):
        async def _build_and_export(self, **_kwargs: Any):
            return (
                ProfileBundleSummary(
                    account_id=ACCOUNT_ID,
                    file_count=1,
                    unpacked_bytes=1,
                    runtime=RUNTIME,
                ),
                readiness,
            )

    async def scenario() -> None:
        output = tmp_path / "invalid-readiness.bundle"
        builder = InvalidReadinessBuilder(
            work_root=tmp_path / "invalid-readiness-work",
            runtime_provider=lambda: RUNTIME,
            filesystem_validator=lambda _root: None,
        )

        with pytest.raises(ProfileBundleBuildError) as caught:
            await builder.build(_request(), output)

        assert str(caught.value) == "profile build readiness is invalid"
        assert caught.value.code == "profile_build_failed"
        assert not output.exists()
        assert list((tmp_path / "invalid-readiness-work").iterdir()) == []

    asyncio.run(scenario())


def test_repr_hides_injected_dependencies_and_identity_context() -> None:
    context = ProfileBuildIdentityContext(
        account_id=ACCOUNT_ID,
        profile_dir=Path("/SENSITIVE_PROFILE_PATH_SENTINEL"),
        stable_fingerprint_key="SENSITIVE_FINGERPRINT_SENTINEL",
        proxy_url=PROXY,
        identity_key=IDENTITY_KEY,
    )
    rendered = f"{ProfileBundleBuilder()!r} {context!r}"
    for secret in (
        "SENSITIVE_PROFILE_PATH_SENTINEL",
        "SENSITIVE_FINGERPRINT_SENTINEL",
        "SENSITIVE_PROXY_SENTINEL",
        base64.b64encode(IDENTITY_KEY).decode(),
    ):
        assert secret not in rendered


def test_fresh_identity_verifier_uses_observed_email_hmac_and_closes(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    events: list[str] = []

    class Response:
        ok = True

        async def text(self) -> str:
            return json.dumps({"accounts": [{"email": EMAIL}]})

    class Page:
        async def goto(self, *_args: Any, **_kwargs: Any) -> Response:
            events.append("goto")
            return Response()

        async def close(self) -> None:
            events.append("page-close")

    class Context:
        async def new_page(self) -> Page:
            return Page()

        async def close(self) -> None:
            events.append("context-close")

    async def launch(*_args: Any, **_kwargs: Any) -> Context:
        events.append("launch")
        return Context()

    monkeypatch.setattr(builder_module, "async_launch_persistent_context", launch)
    context = ProfileBuildIdentityContext(
        account_id=ACCOUNT_ID,
        profile_dir=tmp_path / "profile",
        stable_fingerprint_key=_fingerprint_key(ACCOUNT_ID),
        proxy_url="http://127.0.0.1:3128",
        identity_key=IDENTITY_KEY,
    )

    assert asyncio.run(FreshProfileIdentityVerifier()(context)) is True
    assert events == ["launch", "goto", "page-close", "context-close"]


def test_fresh_identity_verifier_rejects_different_hmac_identity(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    class Response:
        ok = True

        async def text(self) -> str:
            return json.dumps({"accounts": [{"email": "other@example.com"}]})

    class Page:
        async def goto(self, *_args: Any, **_kwargs: Any) -> Response:
            return Response()

        async def close(self) -> None:
            return None

    class Context:
        async def new_page(self) -> Page:
            return Page()

        async def close(self) -> None:
            return None

    async def launch(*_args: Any, **_kwargs: Any) -> Context:
        return Context()

    monkeypatch.setattr(builder_module, "async_launch_persistent_context", launch)
    context = ProfileBuildIdentityContext(
        account_id=ACCOUNT_ID,
        profile_dir=tmp_path / "profile",
        stable_fingerprint_key=_fingerprint_key(ACCOUNT_ID),
        proxy_url="http://127.0.0.1:3128",
        identity_key=IDENTITY_KEY,
    )

    assert asyncio.run(FreshProfileIdentityVerifier()(context)) is False


def test_identity_context_close_has_hard_bound_when_cancellation_is_suppressed(
    monkeypatch,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    async def scenario() -> None:
        close_started = asyncio.Event()
        cancellation_suppressed = asyncio.Event()
        release_close = asyncio.Event()
        close_calls = 0

        class Context:
            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1
                close_started.set()
                try:
                    await release_close.wait()
                except asyncio.CancelledError:
                    cancellation_suppressed.set()
                    await release_close.wait()

        monkeypatch.setattr(
            builder_module,
            "_FRESH_PROFILE_IDENTITY_CLOSE_TIMEOUT",
            0.01,
        )
        started_at = asyncio.get_running_loop().time()
        assert await builder_module._close_identity_context(Context()) is False
        assert asyncio.get_running_loop().time() - started_at < 0.2
        assert close_started.is_set()
        assert close_calls == 1
        await asyncio.wait_for(cancellation_suppressed.wait(), timeout=0.2)
        assert builder_module._DETACHED_IDENTITY_CLOSE_TASKS

        release_close.set()
        for _attempt in range(20):
            if not builder_module._DETACHED_IDENTITY_CLOSE_TASKS:
                break
            await asyncio.sleep(0)
        assert not builder_module._DETACHED_IDENTITY_CLOSE_TASKS

    asyncio.run(scenario())


def test_identity_context_close_propagates_caller_cancel_after_one_close(
    monkeypatch,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    async def scenario() -> None:
        close_started = asyncio.Event()
        release_close = asyncio.Event()
        close_calls = 0

        class Context:
            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1
                close_started.set()
                await release_close.wait()

        monkeypatch.setattr(
            builder_module,
            "_FRESH_PROFILE_IDENTITY_CLOSE_TIMEOUT",
            0.2,
        )
        task = asyncio.create_task(
            builder_module._close_identity_context(Context())
        )
        await asyncio.wait_for(close_started.wait(), timeout=0.2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert close_calls == 1
        assert not builder_module._DETACHED_IDENTITY_CLOSE_TASKS

    asyncio.run(scenario())


def test_identity_context_close_timeout_never_exports_bundle(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    async def scenario() -> None:
        events: list[str] = []
        cancellation_suppressed = asyncio.Event()
        release_close = asyncio.Event()

        class Response:
            ok = True

            async def text(self) -> str:
                return json.dumps({"accounts": [{"email": EMAIL}]})

        class Page:
            async def goto(self, *_args: Any, **_kwargs: Any) -> Response:
                return Response()

            async def close(self) -> None:
                events.append("identity-page-close")

        class Context:
            async def new_page(self) -> Page:
                return Page()

            async def close(self) -> None:
                events.append("identity-context-close")
                try:
                    await release_close.wait()
                except asyncio.CancelledError:
                    cancellation_suppressed.set()
                    await release_close.wait()

        async def launch(*_args: Any, **_kwargs: Any) -> Context:
            return Context()

        monkeypatch.setattr(
            builder_module,
            "async_launch_persistent_context",
            launch,
        )
        monkeypatch.setattr(
            builder_module,
            "_FRESH_PROFILE_IDENTITY_CLOSE_TIMEOUT",
            0.01,
        )
        output = tmp_path / "identity-close-timeout.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult(
                    "manual_attention",
                    "project_api_key_required",
                ),
                identity_verifier=FreshProfileIdentityVerifier(),
            ).build(_request(), output)

        assert caught.value.code == "fresh_profile_identity_failed"
        assert events.count("identity-context-close") == 1
        assert events.count("forwarder-close") == 1
        assert "export" not in events
        assert not output.exists()
        await asyncio.wait_for(cancellation_suppressed.wait(), timeout=0.2)

        release_close.set()
        for _attempt in range(20):
            if not builder_module._DETACHED_IDENTITY_CLOSE_TASKS:
                break
            await asyncio.sleep(0)
        assert not builder_module._DETACHED_IDENTITY_CLOSE_TASKS

    asyncio.run(scenario())


def test_botguard_blocker_identity_context_close_failure_never_exports(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    events: list[str] = []

    class BotGuardBlockedProbe:
        last_failure_code = PROFILE_BUILD_BOTGUARD_BLOCKED_READINESS
        last_cleanup_succeeded = True

        async def __call__(self, _context: Any) -> bool:
            events.append("probe")
            return False

    class Response:
        ok = True

        async def text(self) -> str:
            return json.dumps({"accounts": [{"email": EMAIL}]})

    class Page:
        async def goto(self, *_args: Any, **_kwargs: Any) -> Response:
            return Response()

        async def close(self) -> None:
            events.append("identity-page-close")

    class Context:
        async def new_page(self) -> Page:
            return Page()

        async def close(self) -> None:
            events.append("identity-context-close")
            raise RuntimeError("SENSITIVE_IDENTITY_CLOSE_SENTINEL")

    async def launch(*_args: Any, **_kwargs: Any) -> Context:
        events.append("identity-launch")
        return Context()

    monkeypatch.setattr(builder_module, "async_launch_persistent_context", launch)

    async def scenario() -> None:
        output = tmp_path / "botguard-identity-close-failed.bundle"
        with pytest.raises(ProfileBundleBuildError) as caught:
            await _builder(
                tmp_path,
                events,
                login_result=PersistentLoginResult(
                    "completed",
                    storage_state={
                        "cookies": [{"name": "SID"}],
                        "origins": [],
                    },
                ),
                probe=BotGuardBlockedProbe(),
                identity_verifier=FreshProfileIdentityVerifier(),
            ).build(_request(), output)

        assert caught.value.code == "fresh_profile_identity_failed"
        assert "SENSITIVE_IDENTITY_CLOSE_SENTINEL" not in repr(caught.value)
        assert events.count("identity-context-close") == 1
        assert "export" not in events
        assert not output.exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("filesystem", ["ntfs3", "drvfs", "9p", "cifs"])
def test_default_filesystem_guard_rejects_host_shared_profile_mounts(
    monkeypatch,
    tmp_path: Path,
    filesystem: str,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    root = tmp_path / "profile-root"
    root.mkdir()
    rendered_root = str(root.resolve()).replace(" ", "\\040")
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        f"1 0 0:1 / / rw - overlay overlay rw\n"
        f"2 1 0:2 / {rendered_root} rw - {filesystem} device rw\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(builder_module.sys, "platform", "linux")

    with pytest.raises(ProfileBundleBuildError) as caught:
        builder_module._validate_linux_profile_filesystem(
            root,
            mountinfo_path=mountinfo,
        )

    assert str(caught.value) == "profile build workspace filesystem is unsupported"


def test_default_filesystem_guard_accepts_linux_native_mount(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from aistudio_api.application import profile_bundle_builder as builder_module

    root = tmp_path / "profile-root"
    root.mkdir()
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 0 0:1 / / rw - ext4 /dev/root rw\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(builder_module.sys, "platform", "linux")

    builder_module._validate_linux_profile_filesystem(
        root,
        mountinfo_path=mountinfo,
    )
