import asyncio
import json
from dataclasses import dataclass, fields
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aistudio_api.application.profile_provisioner import (
    InvalidProvisionRequest,
    ProbeStatus,
    ProfileActivationConflict,
    ProfileLoginErrorDetailCode,
    ProfileLoginFailed,
    ProfileLoginManualAttention,
    ProfileLoginRetryableFailed,
    ProfileProjectAuthorizationRequired,
    ProfileProbeContext,
    ProfileProbeFailed,
    ProfileProvisionResult,
    ProfileProvisioner,
)
from aistudio_api.infrastructure.account.account_store import AccountStore


@dataclass
class LeakyCredentials:
    email: str
    password: str
    totp_secret: str


class SuccessfulLogin:
    def __init__(self, storage_state: dict[str, Any] | None = None) -> None:
        self.storage_state = storage_state or {
            "cookies": [{"name": "session", "value": "cookie-value"}],
            "origins": [],
        }
        self.calls: list[dict[str, Any]] = []

    async def login(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(storage_state=self.storage_state)


class FailingLogin:
    def __init__(self, secret_text: str) -> None:
        self.secret_text = secret_text

    async def login(self, **kwargs: Any) -> SimpleNamespace:
        raise RuntimeError(f"upstream included {self.secret_text} {kwargs['proxy_url']}")


def _store_with_account(tmp_path: Path) -> tuple[AccountStore, str]:
    store = AccountStore(tmp_path / "accounts")
    account_id = "acc_test"
    store.save_account(
        name="anonymous test account",
        email="private-address@example.invalid",
        storage_state={"cookies": [], "origins": []},
        account_id=account_id,
    )
    return store, account_id


def _activate_initial(store: AccountStore, account_id: str) -> str:
    generation_id = "gen_initial"
    store.create_generation(account_id, generation_id, auth_state={})
    store.activate_generation(account_id, generation_id, expected_revision=1)
    return generation_id


def _credentials() -> LeakyCredentials:
    return LeakyCredentials(
        email="private-address@example.invalid",
        password="password-secret",
        totp_secret="totp-secret",
    )


_EXPECTED_MANUAL_DETAILS = frozenset(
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
_EXPECTED_FAILED_DETAILS = frozenset(
    {
        "credentials_invalid",
        "account_not_found",
        "credentials_rejected",
        "signin_failed",
        "unsupported_region",
        "identity_mismatch",
    }
)
_EXPECTED_LOGIN_STEP_KINDS = (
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
_EXPECTED_RETRYABLE_STAGE_PREFIXES = (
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
    *(f"login_{kind}_submission" for kind in _EXPECTED_LOGIN_STEP_KINDS),
    "login_step_transition",
    "aistudio_navigation",
)
_EXPECTED_RETRYABLE_DETAILS = frozenset(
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
        for stage in _EXPECTED_RETRYABLE_STAGE_PREFIXES
        for suffix in ("failed", "timeout")
    }
    | {
        f"login_{kind}_{suffix}"
        for kind in _EXPECTED_LOGIN_STEP_KINDS
        for suffix in ("stalled", "form_unavailable")
    }
)


def test_success_creates_probes_and_cas_activates_candidate(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        login = SuccessfulLogin()
        observed: list[ProfileProbeContext] = []

        async def restarted_probe(context: ProfileProbeContext) -> bool:
            observed.append(context)
            assert context.profile_dir.is_dir()
            assert context.auth_file.is_file()
            return True

        provisioner = ProfileProvisioner(store, login, restarted_probe)
        proxy_url = "http://proxy-user:proxy-password@proxy.invalid:8080"
        result = await provisioner.provision(
            account_id=account_id,
            credentials=_credentials(),
            stable_fingerprint_key="stable-browser-identity",
            proxy_ref="proxy-alias-01",
            proxy_url=proxy_url,
        )

        assert result.account_id == account_id
        assert result.revision == 2
        assert result.probe_status is ProbeStatus.PASSED
        assert [item.name for item in fields(ProfileProvisionResult)] == [
            "account_id",
            "generation_id",
            "revision",
            "probe_status",
        ]

        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == result.generation_id
        assert state.candidate_generation_id is None
        assert state.activation_revision == result.revision

        generation = store.get_generation(account_id, result.generation_id)
        assert generation is not None
        assert generation.fingerprint_key == "stable-browser-identity"
        assert generation.proxy_ref == "proxy-alias-01"
        auth_path = store.get_generation_auth_path(
            account_id, result.generation_id, require_exists=True
        )
        assert auth_path is not None
        assert json.loads(auth_path.read_text(encoding="utf-8")) == login.storage_state

        assert len(login.calls) == 1
        assert login.calls[0]["proxy_url"] == proxy_url
        assert login.calls[0]["credentials"].password == "password-secret"
        assert observed[0].proxy_url == proxy_url

        persisted_text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (tmp_path / "accounts").rglob("*.json")
        )
        assert proxy_url not in persisted_text
        assert "proxy-password" not in persisted_text
        assert "password-secret" not in persisted_text
        assert "totp-secret" not in persisted_text

    asyncio.run(scenario())


def test_login_failure_keeps_existing_active_generation_and_sanitizes_error(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)
        probe_called = False
        secret = "credential-that-must-not-escape"

        async def probe(_context: ProfileProbeContext) -> bool:
            nonlocal probe_called
            probe_called = True
            return True

        provisioner = ProfileProvisioner(store, FailingLogin(secret), probe)
        proxy_url = "http://proxy-user:proxy-secret@proxy.invalid:8080"
        with pytest.raises(ProfileLoginFailed) as caught:
            await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref="proxy-alias-01",
                proxy_url=proxy_url,
            )

        rendered = f"{caught.value!s} {caught.value!r}"
        assert secret not in rendered
        assert proxy_url not in rendered
        assert "proxy-secret" not in rendered
        assert caught.value.__cause__ is None
        assert not probe_called
        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial

        class ReturnedFailureLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                # Even a malformed failed result carrying state must not be
                # promoted merely because storage_state happens to be present.
                return SimpleNamespace(
                    completed=False,
                    status="failed",
                    reason=secret,
                    storage_state={"cookies": [{"value": secret}]},
                )

        returned_failure = ProfileProvisioner(
            store, ReturnedFailureLogin(), probe
        )
        with pytest.raises(ProfileLoginFailed) as returned_caught:
            await returned_failure.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref="proxy-alias-01",
                proxy_url=proxy_url,
            )
        assert type(returned_caught.value) is ProfileLoginFailed
        assert secret not in repr(returned_caught.value)
        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial

    asyncio.run(scenario())


def test_manual_attention_status_keeps_category_without_exposing_reason(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)
        secret = "manual-challenge-secret-that-must-not-escape"
        probe_called = False

        class ManualAttentionLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                return SimpleNamespace(
                    completed=False,
                    status="manual_attention",
                    reason=secret,
                    storage_state={"cookies": [{"value": secret}]},
                )

        async def probe(_context: ProfileProbeContext) -> bool:
            nonlocal probe_called
            probe_called = True
            return True

        provisioner = ProfileProvisioner(
            store,
            ManualAttentionLogin(),
            probe,
        )
        with pytest.raises(ProfileLoginManualAttention) as caught:
            await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )

        assert isinstance(caught.value, ProfileLoginFailed)
        assert type(caught.value) is ProfileLoginManualAttention
        assert secret not in f"{caught.value!s} {caught.value!r}"
        assert caught.value.__cause__ is None
        assert not probe_called
        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial
        assert state.candidate_generation_id is not None
        persisted = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (tmp_path / "accounts").rglob("*.json")
        )
        assert secret not in persisted

        class RaisingManualAttentionLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                raise ProfileLoginManualAttention(secret)

        raising = ProfileProvisioner(
            store,
            RaisingManualAttentionLogin(),
            probe,
        )
        with pytest.raises(ProfileLoginManualAttention) as raised:
            await raising.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )
        assert secret not in f"{raised.value!s} {raised.value!r}"
        assert raised.value.__cause__ is None

    asyncio.run(scenario())


def test_retryable_login_status_keeps_specific_sanitized_category(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)
        secret = "retryable-browser-secret-that-must-not-escape"
        probe_called = False

        class RetryableLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                return SimpleNamespace(
                    completed=False,
                    status="retryable",
                    reason=secret,
                    storage_state={"cookies": [{"value": secret}]},
                )

        async def probe(_context: ProfileProbeContext) -> bool:
            nonlocal probe_called
            probe_called = True
            return True

        provisioner = ProfileProvisioner(store, RetryableLogin(), probe)
        with pytest.raises(ProfileLoginRetryableFailed) as caught:
            await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )

        assert isinstance(caught.value, ProfileLoginFailed)
        assert type(caught.value) is ProfileLoginRetryableFailed
        assert secret not in f"{caught.value!s} {caught.value!r}"
        assert caught.value.__cause__ is None
        assert not probe_called
        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial

        class RaisingRetryableLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                raise ProfileLoginRetryableFailed(secret)

        raising = ProfileProvisioner(store, RaisingRetryableLogin(), probe)
        with pytest.raises(ProfileLoginRetryableFailed) as raised:
            await raising.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )
        assert type(raised.value) is ProfileLoginRetryableFailed
        assert secret not in f"{raised.value!s} {raised.value!r}"
        assert raised.value.__cause__ is None

    asyncio.run(scenario())


def test_project_api_key_status_keeps_specific_sanitized_category(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)
        secret = "project-dom-or-key-material-that-must-not-escape"
        probe_called = False

        class ProjectBlockedLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                return SimpleNamespace(
                    completed=False,
                    status="manual_attention",
                    reason="project_api_key_required",
                    storage_state={"cookies": [{"value": secret}]},
                )

        async def probe(_context: ProfileProbeContext) -> bool:
            nonlocal probe_called
            probe_called = True
            return True

        provisioner = ProfileProvisioner(
            store,
            ProjectBlockedLogin(),
            probe,
        )
        with pytest.raises(ProfileProjectAuthorizationRequired) as caught:
            await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )

        assert isinstance(caught.value, ProfileLoginManualAttention)
        assert isinstance(caught.value, ProfileLoginFailed)
        assert type(caught.value) is ProfileProjectAuthorizationRequired
        assert secret not in f"{caught.value!s} {caught.value!r}"
        assert caught.value.__cause__ is None
        assert not probe_called
        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial
        persisted = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (tmp_path / "accounts").rglob("*.json")
        )
        assert secret not in persisted

        class RaisingProjectBlockedLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                raise ProfileProjectAuthorizationRequired(secret)

        raised_provisioner = ProfileProvisioner(
            store,
            RaisingProjectBlockedLogin(),
            probe,
        )
        with pytest.raises(ProfileProjectAuthorizationRequired) as raised:
            await raised_provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )
        assert type(raised.value) is ProfileProjectAuthorizationRequired
        assert secret not in f"{raised.value!s} {raised.value!r}"
        assert raised.value.__cause__ is None

    asyncio.run(scenario())


def test_all_current_login_detail_codes_cross_only_the_exact_status_allowlist(
    tmp_path: Path,
) -> None:
    expected_values = (
        _EXPECTED_MANUAL_DETAILS
        | _EXPECTED_RETRYABLE_DETAILS
        | _EXPECTED_FAILED_DETAILS
    )
    assert {item.value for item in ProfileLoginErrorDetailCode} == expected_values

    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)

        async def forbidden_probe(_context: ProfileProbeContext) -> bool:
            raise AssertionError("failed login must not reach the profile probe")

        categories = (
            ("manual_attention", _EXPECTED_MANUAL_DETAILS),
            ("retryable", _EXPECTED_RETRYABLE_DETAILS),
            ("failed", _EXPECTED_FAILED_DETAILS),
        )
        for status, reasons in categories:
            for reason in sorted(reasons):
                class ClassifiedLogin:
                    async def login(self, **_kwargs: Any) -> SimpleNamespace:
                        return SimpleNamespace(
                            completed=False,
                            status=status,
                            reason=reason,
                        )

                if reason == "project_api_key_required":
                    expected_type = ProfileProjectAuthorizationRequired
                elif status == "manual_attention":
                    expected_type = ProfileLoginManualAttention
                elif status == "retryable":
                    expected_type = ProfileLoginRetryableFailed
                else:
                    expected_type = ProfileLoginFailed

                provisioner = ProfileProvisioner(
                    store,
                    ClassifiedLogin(),
                    forbidden_probe,
                )
                with pytest.raises(expected_type) as caught:
                    await provisioner.provision(
                        account_id=account_id,
                        credentials=_credentials(),
                        stable_fingerprint_key="stable-browser-identity",
                        proxy_ref=None,
                        proxy_url=None,
                    )

                assert type(caught.value.error_detail_code) is (
                    ProfileLoginErrorDetailCode
                )
                assert caught.value.error_detail_code is (
                    ProfileLoginErrorDetailCode(reason)
                )
                assert caught.value.__cause__ is None

    asyncio.run(scenario())


def test_unknown_hostile_and_raising_login_details_fail_closed(
    tmp_path: Path,
) -> None:
    secret = "hostile-login-detail-that-must-not-escape"

    class StringSubclass(str):
        pass

    class ReturnedManual:
        completed = False
        status = "manual_attention"

        def __init__(self, reason: object) -> None:
            self.reason = reason

    class RaisingReason:
        completed = False
        status = "manual_attention"

        @property
        def reason(self) -> str:
            raise RuntimeError(secret)

    class RaisingStatus:
        completed = False
        reason = "captcha"

        @property
        def status(self) -> str:
            raise RuntimeError(secret)

    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)

        async def forbidden_probe(_context: ProfileProbeContext) -> bool:
            raise AssertionError("failed login must not reach the profile probe")

        for returned in (
            ReturnedManual(secret),
            ReturnedManual(StringSubclass("captcha")),
            ReturnedManual("credentials_rejected"),
            RaisingReason(),
        ):
            class Login:
                async def login(self, **_kwargs: Any) -> object:
                    return returned

            with pytest.raises(ProfileLoginManualAttention) as caught:
                await ProfileProvisioner(store, Login(), forbidden_probe).provision(
                    account_id=account_id,
                    credentials=_credentials(),
                    stable_fingerprint_key="stable-browser-identity",
                    proxy_ref=None,
                    proxy_url=None,
                )
            assert caught.value.error_detail_code is None
            assert secret not in f"{caught.value!s} {caught.value!r}"
            assert caught.value.__cause__ is None

        class StatusLogin:
            async def login(self, **_kwargs: Any) -> RaisingStatus:
                return RaisingStatus()

        with pytest.raises(ProfileLoginFailed) as caught:
            await ProfileProvisioner(store, StatusLogin(), forbidden_probe).provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )
        assert type(caught.value) is ProfileLoginFailed
        assert caught.value.error_detail_code is None
        assert secret not in f"{caught.value!s} {caught.value!r}"
        assert caught.value.__cause__ is None

        direct = ProfileLoginManualAttention(
            secret,
            error_detail_code=ProfileLoginErrorDetailCode.CAPTCHA,
        )
        assert direct.error_detail_code is ProfileLoginErrorDetailCode.CAPTCHA
        assert secret not in f"{direct!s} {direct!r}"

    asyncio.run(scenario())


def test_failed_probe_never_activates_candidate(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)

        async def failed_probe(_context: ProfileProbeContext) -> bool:
            return False

        provisioner = ProfileProvisioner(store, SuccessfulLogin(), failed_probe)
        with pytest.raises(ProfileProbeFailed):
            await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref="proxy-alias-01",
                proxy_url="http://proxy.invalid:8080",
            )

        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial
        assert state.candidate_generation_id is not None
        candidate_auth = store.get_generation_auth_path(
            account_id,
            state.candidate_generation_id,
            require_exists=True,
        )
        assert candidate_auth is not None

    asyncio.run(scenario())


def test_probe_project_forbidden_keeps_specific_sanitized_category(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)
        secret = "probe-project-secret-that-must-not-escape"

        async def project_blocked_probe(_context: ProfileProbeContext) -> bool:
            raise ProfileProjectAuthorizationRequired(secret)

        provisioner = ProfileProvisioner(
            store,
            SuccessfulLogin(),
            project_blocked_probe,
        )
        with pytest.raises(ProfileProjectAuthorizationRequired) as caught:
            await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )

        assert secret not in f"{caught.value!s} {caught.value!r}"
        assert caught.value.__cause__ is None
        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial

    asyncio.run(scenario())


def test_same_account_provisioning_is_serialized(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        calls = 0
        active = 0
        maximum = 0

        class BlockingLogin:
            async def login(self, **_kwargs: Any) -> SimpleNamespace:
                nonlocal calls, active, maximum
                calls += 1
                call_number = calls
                active += 1
                maximum = max(maximum, active)
                try:
                    if call_number == 1:
                        first_entered.set()
                        await release_first.wait()
                    return SimpleNamespace(storage_state={})
                finally:
                    active -= 1

        async def probe(_context: ProfileProbeContext) -> bool:
            await asyncio.sleep(0)
            return True

        provisioner = ProfileProvisioner(store, BlockingLogin(), probe)

        async def run_one() -> ProfileProvisionResult:
            return await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref="proxy-alias-01",
                proxy_url="http://proxy.invalid:8080",
            )

        first = asyncio.create_task(run_one())
        await asyncio.wait_for(first_entered.wait(), timeout=1)
        second = asyncio.create_task(run_one())
        await asyncio.sleep(0.02)

        assert calls == 1
        assert active == 1
        release_first.set()
        results = await asyncio.gather(first, second)

        assert calls == 2
        assert maximum == 1
        assert results[0].generation_id != results[1].generation_id
        assert results[0].revision == 2
        assert results[1].revision == 4

    asyncio.run(scenario())


def test_external_generation_change_causes_cas_conflict_without_switching_active(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)

        async def racing_probe(_context: ProfileProbeContext) -> ProbeStatus:
            store.create_generation(account_id, "gen_competing")
            return ProbeStatus.PASSED

        provisioner = ProfileProvisioner(store, SuccessfulLogin(), racing_probe)
        with pytest.raises(ProfileActivationConflict):
            await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref="proxy-alias-01",
                proxy_url="http://proxy.invalid:8080",
            )

        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == initial
        assert state.candidate_generation_id == "gen_competing"

    asyncio.run(scenario())


def test_public_repr_and_validation_do_not_expose_runtime_secrets(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        contexts: list[ProfileProbeContext] = []

        async def probe(context: ProfileProbeContext) -> bool:
            contexts.append(context)
            return True

        provisioner = ProfileProvisioner(store, SuccessfulLogin(), probe)
        proxy_url = "http://proxy-user:proxy-secret@proxy.invalid:8080"
        credentials = _credentials()
        result = await provisioner.provision(
            account_id=account_id,
            credentials=credentials,
            stable_fingerprint_key="fingerprint-secret-like-value",
            proxy_ref="proxy-alias-01",
            proxy_url=proxy_url,
        )

        rendered = " ".join(
            [repr(provisioner), repr(result), repr(contexts[0])]
        )
        for secret in (
            credentials.email,
            credentials.password,
            credentials.totp_secret,
            proxy_url,
            "proxy-secret",
            "fingerprint-secret-like-value",
        ):
            assert secret not in rendered

        with pytest.raises(InvalidProvisionRequest) as caught:
            await provisioner.provision(
                account_id=account_id,
                credentials=credentials,
                stable_fingerprint_key="fingerprint-secret-like-value",
                proxy_ref=proxy_url,
                proxy_url=proxy_url,
            )
        assert proxy_url not in f"{caught.value!s} {caught.value!r}"

    asyncio.run(scenario())


def test_repeated_login_and_probe_failures_are_bounded_by_safe_pruning(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        initial = _activate_initial(store, account_id)

        async def unused_probe(_context: ProfileProbeContext) -> bool:
            return True

        login_failures = ProfileProvisioner(
            store,
            FailingLogin("private-login-root-cause"),
            unused_probe,
        )
        for _ in range(3):
            with pytest.raises(ProfileLoginFailed):
                await login_failures.provision(
                    account_id=account_id,
                    credentials=_credentials(),
                    stable_fingerprint_key="stable-browser-identity",
                    proxy_ref=None,
                    proxy_url=None,
                )
            state = store.get_generation_state(account_id)
            assert state is not None
            store.prune_generations(
                account_id,
                protected_generation_ids=(),
                expected_revision=state.activation_revision,
            )

        async def failed_probe(context: ProfileProbeContext) -> bool:
            (context.profile_dir / "large-profile.bin").write_bytes(b"x" * 1024)
            return False

        probe_failures = ProfileProvisioner(
            store,
            SuccessfulLogin(),
            failed_probe,
        )
        for _ in range(3):
            with pytest.raises(ProfileProbeFailed):
                await probe_failures.provision(
                    account_id=account_id,
                    credentials=_credentials(),
                    stable_fingerprint_key="stable-browser-identity",
                    proxy_ref=None,
                    proxy_url=None,
                )
            state = store.get_generation_state(account_id)
            assert state is not None
            store.prune_generations(
                account_id,
                protected_generation_ids=(),
                expected_revision=state.activation_revision,
            )

        final_state = store.get_generation_state(account_id)
        assert final_state is not None
        assert final_state.active_generation_id == initial
        assert final_state.previous_generation_id is None
        assert final_state.candidate_generation_id is not None
        generations_dir = (
            tmp_path / "accounts" / account_id / "generations"
        )
        assert {path.name for path in generations_dir.iterdir()} == {
            initial,
            final_state.candidate_generation_id,
        }

    asyncio.run(scenario())


def test_repeated_success_pruning_keeps_rollback_pair(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, account_id = _store_with_account(tmp_path)
        _activate_initial(store, account_id)

        async def passed_probe(_context: ProfileProbeContext) -> bool:
            return True

        provisioner = ProfileProvisioner(
            store,
            SuccessfulLogin(),
            passed_probe,
        )
        results: list[ProfileProvisionResult] = []
        for _ in range(4):
            result = await provisioner.provision(
                account_id=account_id,
                credentials=_credentials(),
                stable_fingerprint_key="stable-browser-identity",
                proxy_ref=None,
                proxy_url=None,
            )
            results.append(result)
            store.prune_generations(
                account_id,
                protected_generation_ids=(),
                expected_revision=result.revision,
            )

        state = store.get_generation_state(account_id)
        assert state is not None
        assert state.active_generation_id == results[-1].generation_id
        assert state.previous_generation_id == results[-2].generation_id
        generations_dir = tmp_path / "accounts" / account_id / "generations"
        expected_pair = {
            results[-1].generation_id,
            results[-2].generation_id,
        }
        assert {path.name for path in generations_dir.iterdir()} == expected_pair

        rolled_back = store.rollback_generation(
            account_id,
            expected_revision=state.activation_revision,
        )
        store.prune_generations(
            account_id,
            protected_generation_ids=(),
            expected_revision=rolled_back.activation_revision,
        )
        assert rolled_back.active_generation_id == results[-2].generation_id
        assert rolled_back.previous_generation_id == results[-1].generation_id
        assert {path.name for path in generations_dir.iterdir()} == expected_pair

    asyncio.run(scenario())
