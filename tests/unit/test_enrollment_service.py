from __future__ import annotations

import asyncio
import hmac
import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from aistudio_api.application.enrollment_service import (
    RESTART_RECOVERY_POLICY,
    EnrollmentConflict,
    EnrollmentErrorCode,
    EnrollmentErrorDetailCode,
    EnrollmentJobNotFound,
    EnrollmentJobState,
    EnrollmentRequest,
    EnrollmentService,
    EnrollmentServiceClosed,
    InvalidEnrollmentRequest,
)
from aistudio_api.application.profile_provisioner import (
    InvalidProvisionRequest,
    ProbeStatus,
    ProfileActivationConflict,
    ProfileLoginErrorDetailCode,
    ProfileLoginFailed,
    ProfileLoginManualAttention,
    ProfileLoginRetryableFailed,
    ProfileProjectAuthorizationRequired,
    ProfileProbeFailed,
    ProfileProvisionError,
    ProfileProvisionResult,
)
from aistudio_api.infrastructure.account import account_store as account_store_module
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.persistent_login import LoginCredentials
from aistudio_api.infrastructure.account.identity import derive_managed_account_id
from aistudio_api.infrastructure.account.proxy_vault import ProxyVault


@pytest.fixture(autouse=True)
def _disable_legacy_auth_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        account_store_module,
        "_resolve_legacy_auth_file",
        lambda: None,
    )


def _credentials(suffix: str = "one") -> LoginCredentials:
    return LoginCredentials(
        email=f"secret-email-{suffix}@invalid.test",
        password=f"secret-password-{suffix}",
        totp_secret=f"secret-totp-{suffix}",
        recovery_email=f"secret-recovery-{suffix}@invalid.test",
    )


class _RecordingProvisioner:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def provision(self, **kwargs: Any) -> ProfileProvisionResult:
        self.calls.append(kwargs)
        return ProfileProvisionResult(
            account_id=kwargs["account_id"],
            generation_id=f"gen_{len(self.calls)}",
            revision=len(self.calls),
            probe_status=ProbeStatus.PASSED,
        )


class _BlockingProvisioner(_RecordingProvisioner):
    def __init__(self, expected_overlap: int = 1) -> None:
        super().__init__()
        self.expected_overlap = expected_overlap
        self.active = 0
        self.maximum = 0
        self.overlap_reached = asyncio.Event()
        self.release = asyncio.Event()

    async def provision(self, **kwargs: Any) -> ProfileProvisionResult:
        self.calls.append(kwargs)
        self.active += 1
        self.maximum = max(self.maximum, self.active)
        if self.active >= self.expected_overlap:
            self.overlap_reached.set()
        try:
            await self.release.wait()
            return ProfileProvisionResult(
                account_id=kwargs["account_id"],
                generation_id=f"gen_{len(self.calls)}",
                revision=len(self.calls),
                probe_status=ProbeStatus.PASSED,
            )
        finally:
            self.active -= 1


class _FakeForwarder:
    def __init__(
        self,
        identity: int,
        *,
        fail_start: str | None = None,
        fail_close: str | None = None,
    ) -> None:
        self.identity = identity
        self.fail_start = fail_start
        self.fail_close = fail_close
        self.start_calls = 0
        self.close_calls = 0
        self.started = False
        self.closed = False

    @property
    def browser_proxy_url(self) -> str:
        if not self.started:
            raise RuntimeError("forwarder was not started")
        return f"http://127.0.0.1:{31000 + self.identity}"

    async def start(self):
        self.start_calls += 1
        if self.fail_start is not None:
            raise RuntimeError(self.fail_start)
        self.started = True
        return self

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        if self.fail_close is not None:
            raise RuntimeError(self.fail_close)


class _FakeForwarderFactory:
    def __init__(
        self,
        *,
        fail_start: str | None = None,
        fail_close: str | None = None,
    ) -> None:
        self.fail_start = fail_start
        self.fail_close = fail_close
        self.upstreams: list[str] = []
        self.instances: list[_FakeForwarder] = []

    def __call__(self, upstream: str) -> _FakeForwarder:
        self.upstreams.append(upstream)
        instance = _FakeForwarder(
            len(self.instances),
            fail_start=self.fail_start,
            fail_close=self.fail_close,
        )
        self.instances.append(instance)
        return instance


async def _wait_for_state(
    service: EnrollmentService,
    job_id: str,
    states: set[EnrollmentJobState],
):
    async def poll():
        while True:
            status = await service.get_status(job_id)
            if status.state in states:
                return status
            await asyncio.sleep(0)

    return await asyncio.wait_for(poll(), timeout=2)


async def _wait_terminal(service: EnrollmentService, job_id: str):
    return await _wait_for_state(
        service,
        job_id,
        {
            EnrollmentJobState.SUCCEEDED,
            EnrollmentJobState.FAILED,
            EnrollmentJobState.CANCELLED,
        },
    )


def test_success_registers_only_anonymous_empty_metadata_and_encrypts_proxy(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = AccountStore(tmp_path / "accounts")
        vault_path = tmp_path / "proxies.json"
        vault = ProxyVault(vault_path, master_key=bytes(range(32)))
        provisioner = _RecordingProvisioner()
        forwarders = _FakeForwarderFactory()
        service = EnrollmentService(
            store,
            provisioner,  # type: ignore[arg-type]
            proxy_vault=vault,
            forwarder_factory=forwarders,
        )
        credentials = _credentials()
        proxy_url = (
            "http://secret-proxy-user:secret-proxy-password@"
            "secret-proxy.invalid:8080"
        )
        request = EnrollmentRequest(
            account_id="acc_opaque_one",
            credentials=credentials,
            proxy_url=proxy_url,
        )

        submitted = await service.submit(
            request,
            idempotency_key="idem_opaque_one",
        )
        completed = await _wait_terminal(service, submitted.job_id)

        assert submitted.state is EnrollmentJobState.QUEUED
        assert completed.state is EnrollmentJobState.SUCCEEDED
        assert completed.result is not None
        assert completed.result.generation_id == "gen_1"
        assert completed.result.revision == 1
        assert completed.error_code is None
        assert completed.error_detail_code is None

        account = store.get_account("acc_opaque_one")
        assert account is not None
        assert account.name == "Managed account"
        assert account.email is None
        auth_path = store.get_auth_path("acc_opaque_one")
        assert auth_path is not None
        assert json.loads(auth_path.read_text(encoding="utf-8")) == {}
        generation_state = store.get_generation_state("acc_opaque_one")
        assert generation_state is not None
        assert generation_state.active_generation_id is None
        assert generation_state.candidate_generation_id is None

        assert len(provisioner.calls) == 1
        call = provisioner.calls[0]
        assert call["credentials"] is credentials
        assert call["proxy_url"] == forwarders.instances[0].browser_proxy_url
        assert call["proxy_ref"].startswith("px_")
        assert vault.list_refs() == (call["proxy_ref"],)
        assert vault.resolve(call["proxy_ref"]) == proxy_url
        assert forwarders.upstreams == [proxy_url]
        assert forwarders.instances[0].start_calls == 1
        assert forwarders.instances[0].close_calls == 1

        public_rendering = " ".join(
            (
                repr(request),
                repr(service),
                repr(submitted),
                repr(completed),
                json.dumps(asdict(completed), default=lambda value: value.value),
            )
        )
        persisted = b"\n".join(
            path.read_bytes()
            for path in sorted(tmp_path.rglob("*.json"))
        )
        for secret in (
            credentials.email,
            credentials.password,
            credentials.totp_secret,
            credentials.recovery_email,
            proxy_url,
            "secret-proxy-password",
        ):
            assert secret is not None
            assert secret not in public_rendering
            assert secret.encode() not in persisted

        task = service._tasks.get(completed.job_id)
        if task is not None:
            frame = task.get_coro().cr_frame
            assert frame is None or frame.f_locals.get("credentials") is None
            assert frame is None or frame.f_locals.get("proxy_url") is None
        internal_jobs = repr(service._jobs)
        assert credentials.password not in internal_jobs
        assert proxy_url not in internal_jobs

        await service.shutdown()

    asyncio.run(scenario())


def test_identity_key_rejects_mismatched_account_before_job_creation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        identity_key = b"i" * 32
        credentials = _credentials("identity")
        correct_id = derive_managed_account_id(credentials.email, identity_key)
        wrong_id = "acc_" + ("0" * 64)
        assert not hmac.compare_digest(correct_id, wrong_id)
        store = AccountStore(tmp_path / "accounts")
        provisioner = _RecordingProvisioner()
        service = EnrollmentService(
            store,
            provisioner,  # type: ignore[arg-type]
            identity_key=identity_key,
        )

        with pytest.raises(
            InvalidEnrollmentRequest,
            match="does not match enrollment",
        ):
            await service.submit(
                EnrollmentRequest(wrong_id, credentials),
                idempotency_key="idem_mismatch",
            )

        assert await service.list_jobs() == ()
        assert store.list_accounts() == []
        assert provisioner.calls == []

        submitted = await service.submit(
            EnrollmentRequest(correct_id, credentials),
            idempotency_key="idem_match",
        )
        completed = await _wait_terminal(service, submitted.job_id)
        assert completed.state is EnrollmentJobState.SUCCEEDED
        await service.shutdown()

    asyncio.run(scenario())


def test_fingerprint_and_proxy_refs_are_deterministic_but_not_plaintext(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = AccountStore(tmp_path / "accounts")
        vault = ProxyVault(tmp_path / "proxy.json", master_key=bytes(range(32)))
        provisioner = _RecordingProvisioner()
        forwarders = _FakeForwarderFactory()
        service = EnrollmentService(
            store,
            provisioner,  # type: ignore[arg-type]
            proxy_vault=vault,
            forwarder_factory=forwarders,
        )
        proxy_url = "http://user:password@proxy.invalid:8080"

        first = await service.submit(
            EnrollmentRequest("acc_stable", _credentials("a"), proxy_url),
            idempotency_key="idem_stable_a",
        )
        await _wait_terminal(service, first.job_id)
        second = await service.submit(
            EnrollmentRequest("acc_stable", _credentials("b"), proxy_url),
            idempotency_key="idem_stable_b",
        )
        await _wait_terminal(service, second.job_id)

        assert len(provisioner.calls) == 2
        assert provisioner.calls[0]["stable_fingerprint_key"] == (
            provisioner.calls[1]["stable_fingerprint_key"]
        )
        assert provisioner.calls[0]["proxy_ref"] == provisioner.calls[1][
            "proxy_ref"
        ]
        fingerprint = provisioner.calls[0]["stable_fingerprint_key"]
        proxy_ref = provisioner.calls[0]["proxy_ref"]
        assert re.fullmatch(r"fp_[0-9a-f]{64}", fingerprint)
        assert re.fullmatch(r"px_[0-9a-f]{64}", proxy_ref)
        assert "acc_stable" not in fingerprint
        assert "proxy.invalid" not in proxy_ref
        assert vault.list_refs() == (proxy_ref,)

        await service.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://secret-user:secret-password@proxy.invalid:8080",
        "socks5://secret-user:secret-password@proxy.invalid:1080",
    ],
)
def test_credentialed_http_and_socks_use_forwarder_for_entire_provision(
    tmp_path: Path,
    proxy_url: str,
) -> None:
    async def scenario() -> None:
        vault = ProxyVault(tmp_path / "proxy.json", master_key=bytes(range(32)))
        provisioner = _BlockingProvisioner()
        forwarders = _FakeForwarderFactory()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            proxy_vault=vault,
            forwarder_factory=forwarders,
        )

        job = await service.submit(
            EnrollmentRequest("acc_forwarded", _credentials(), proxy_url),
        )
        await asyncio.wait_for(provisioner.overlap_reached.wait(), timeout=1)

        assert len(forwarders.instances) == 1
        forwarder = forwarders.instances[0]
        assert forwarders.upstreams == [proxy_url]
        assert forwarder.start_calls == 1
        assert forwarder.close_calls == 0
        assert provisioner.calls[0]["proxy_url"] == forwarder.browser_proxy_url
        proxy_ref = provisioner.calls[0]["proxy_ref"]
        assert vault.resolve(proxy_ref) == proxy_url

        provisioner.release.set()
        completed = await _wait_terminal(service, job.job_id)
        assert completed.state is EnrollmentJobState.SUCCEEDED
        assert forwarder.close_calls == 1
        assert forwarder.closed
        assert proxy_url not in repr(completed)
        await service.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://proxy.invalid:8080",
        "https://proxy.invalid:8443",
        "socks5://proxy.invalid:1080",
    ],
)
def test_uncredentialed_proxy_is_passed_directly_without_forwarder(
    tmp_path: Path,
    proxy_url: str,
) -> None:
    async def scenario() -> None:
        provisioner = _RecordingProvisioner()
        forwarders = _FakeForwarderFactory()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            proxy_vault=ProxyVault(
                tmp_path / "proxy.json",
                master_key=bytes(range(32)),
            ),
            forwarder_factory=forwarders,
        )

        job = await service.submit(
            EnrollmentRequest("acc_direct", _credentials(), proxy_url),
        )
        completed = await _wait_terminal(service, job.job_id)

        assert completed.state is EnrollmentJobState.SUCCEEDED
        assert provisioner.calls[0]["proxy_url"] == proxy_url
        assert forwarders.instances == []
        await service.shutdown()

    asyncio.run(scenario())


def test_credentialed_https_proxy_fails_closed_without_starting_or_provisioning(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        proxy_url = "https://secret:password@proxy.invalid:8443"
        provisioner = _RecordingProvisioner()
        forwarders = _FakeForwarderFactory()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            proxy_vault=ProxyVault(
                tmp_path / "proxy.json",
                master_key=bytes(range(32)),
            ),
            forwarder_factory=forwarders,
        )

        job = await service.submit(
            EnrollmentRequest("acc_https_auth", _credentials(), proxy_url),
        )
        failed = await _wait_terminal(service, job.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is (
            EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED
        )
        assert provisioner.calls == []
        assert forwarders.instances == []
        assert proxy_url not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_forwarder_start_failure_is_static_and_still_closes_once(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        secret = "forwarder-start-secret"
        proxy_url = f"http://user:{secret}@proxy.invalid:8080"
        provisioner = _RecordingProvisioner()
        forwarders = _FakeForwarderFactory(fail_start=secret)
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            proxy_vault=ProxyVault(
                tmp_path / "proxy.json",
                master_key=bytes(range(32)),
            ),
            forwarder_factory=forwarders,
        )

        job = await service.submit(
            EnrollmentRequest("acc_start_failure", _credentials(), proxy_url),
        )
        failed = await _wait_terminal(service, job.job_id)

        assert failed.error_code is (
            EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED
        )
        assert provisioner.calls == []
        assert forwarders.instances[0].start_calls == 1
        assert forwarders.instances[0].close_calls == 1
        assert secret not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_provision_failure_closes_forwarder_and_preserves_safe_category(
    tmp_path: Path,
) -> None:
    secret = "provision-upstream-secret"

    class FailingProvisioner:
        async def provision(self, **_kwargs: Any):
            raise ProfileLoginFailed(secret)

    async def scenario() -> None:
        proxy_url = f"http://user:{secret}@proxy.invalid:8080"
        forwarders = _FakeForwarderFactory()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            FailingProvisioner(),  # type: ignore[arg-type]
            proxy_vault=ProxyVault(
                tmp_path / "proxy.json",
                master_key=bytes(range(32)),
            ),
            forwarder_factory=forwarders,
        )

        job = await service.submit(
            EnrollmentRequest("acc_provision_failure", _credentials(), proxy_url),
        )
        failed = await _wait_terminal(service, job.job_id)

        assert failed.error_code is EnrollmentErrorCode.LOGIN_FAILED
        assert forwarders.instances[0].close_calls == 1
        assert secret not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_cancelled_provision_closes_forwarder_before_cancelled_terminal_state(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        proxy_url = "socks5://user:password@proxy.invalid:1080"
        provisioner = _BlockingProvisioner()
        forwarders = _FakeForwarderFactory()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            proxy_vault=ProxyVault(
                tmp_path / "proxy.json",
                master_key=bytes(range(32)),
            ),
            forwarder_factory=forwarders,
        )
        job = await service.submit(
            EnrollmentRequest("acc_cancel_forwarder", _credentials(), proxy_url),
        )
        await asyncio.wait_for(provisioner.overlap_reached.wait(), timeout=1)

        cancelled = await service.cancel(job.job_id)

        assert cancelled.state is EnrollmentJobState.CANCELLED
        assert cancelled.error_code is None
        assert cancelled.error_detail_code is None
        assert provisioner.active == 0
        assert forwarders.instances[0].close_calls == 1
        assert forwarders.instances[0].closed
        await service.shutdown()

    asyncio.run(scenario())


def test_forwarder_close_failure_replaces_success_with_static_failure(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        secret = "forwarder-close-secret"
        proxy_url = f"http://user:{secret}@proxy.invalid:8080"
        provisioner = _RecordingProvisioner()
        forwarders = _FakeForwarderFactory(fail_close=secret)
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            proxy_vault=ProxyVault(
                tmp_path / "proxy.json",
                master_key=bytes(range(32)),
            ),
            forwarder_factory=forwarders,
        )

        job = await service.submit(
            EnrollmentRequest("acc_close_failure", _credentials(), proxy_url),
        )
        failed = await _wait_terminal(service, job.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is (
            EnrollmentErrorCode.PROXY_FORWARDER_CLOSE_FAILED
        )
        assert failed.result is None
        assert forwarders.instances[0].close_calls == 1
        assert secret not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_existing_account_metadata_is_never_overwritten(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = AccountStore(tmp_path / "accounts")
        store.save_account(
            name="Existing metadata",
            email="existing-metadata@invalid.test",
            storage_state={"existing": True},
            account_id="acc_existing",
        )
        provisioner = _RecordingProvisioner()
        service = EnrollmentService(
            store,
            provisioner,  # type: ignore[arg-type]
        )

        job = await service.submit(
            EnrollmentRequest("acc_existing", _credentials()),
        )
        await _wait_terminal(service, job.job_id)

        account = store.get_account("acc_existing")
        assert account is not None
        assert account.name == "Existing metadata"
        assert account.email == "existing-metadata@invalid.test"
        auth_path = store.get_auth_path("acc_existing")
        assert auth_path is not None
        assert json.loads(auth_path.read_text()) == {"existing": True}
        await service.shutdown()

    asyncio.run(scenario())


def test_idempotency_and_single_active_job_per_account(tmp_path: Path) -> None:
    async def scenario() -> None:
        provisioner = _BlockingProvisioner()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
        )
        first_request = EnrollmentRequest("acc_one", _credentials("first"))
        first = await service.submit(first_request, idempotency_key="idem_same")

        repeated = await service.submit(
            EnrollmentRequest("acc_one", _credentials("discarded")),
            idempotency_key="idem_same",
        )
        assert repeated.job_id == first.job_id

        with pytest.raises(EnrollmentConflict) as different_key:
            await service.submit(
                EnrollmentRequest("acc_one", _credentials("conflict")),
                idempotency_key="idem_different",
            )
        with pytest.raises(EnrollmentConflict) as different_account:
            await service.submit(
                EnrollmentRequest("acc_two", _credentials("conflict-two")),
                idempotency_key="idem_same",
            )
        assert "acc_one" not in str(different_key.value)
        assert "acc_two" not in str(different_account.value)

        await asyncio.wait_for(provisioner.overlap_reached.wait(), timeout=1)
        provisioner.release.set()
        await _wait_terminal(service, first.job_id)

        next_job = await service.submit(
            EnrollmentRequest("acc_one", _credentials("next")),
            idempotency_key="idem_next",
        )
        await _wait_terminal(service, next_job.job_id)
        assert next_job.job_id != first.job_id
        assert len(provisioner.calls) == 2
        await service.shutdown()

    asyncio.run(scenario())


def test_max_concurrency_two_keeps_remaining_jobs_queued(tmp_path: Path) -> None:
    async def scenario() -> None:
        provisioner = _BlockingProvisioner(expected_overlap=2)
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            max_concurrency=2,
        )
        jobs = [
            await service.submit(
                EnrollmentRequest(f"acc_batch_{index}", _credentials(str(index)))
            )
            for index in range(5)
        ]

        await asyncio.wait_for(provisioner.overlap_reached.wait(), timeout=1)
        statuses = [await service.get_status(job.job_id) for job in jobs]
        assert sum(item.state is EnrollmentJobState.RUNNING for item in statuses) == 2
        assert sum(item.state is EnrollmentJobState.QUEUED for item in statuses) == 3
        assert provisioner.maximum == 2

        provisioner.release.set()
        completed = [await _wait_terminal(service, job.job_id) for job in jobs]
        assert all(item.state is EnrollmentJobState.SUCCEEDED for item in completed)
        assert provisioner.maximum == 2
        assert len(provisioner.calls) == 5
        await service.shutdown()

    asyncio.run(scenario())


def test_injected_capacity_gate_controls_browser_admission(tmp_path: Path) -> None:
    async def scenario() -> None:
        capacity_gate = asyncio.Semaphore(1)
        await capacity_gate.acquire()
        provisioner = _RecordingProvisioner()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            max_concurrency=5,
            capacity_gate=capacity_gate,
        )
        job = await service.submit(
            EnrollmentRequest("acc_shared_gate", _credentials()),
        )
        await asyncio.sleep(0)
        assert (await service.get_status(job.job_id)).state is EnrollmentJobState.QUEUED
        assert provisioner.calls == []

        capacity_gate.release()
        completed = await _wait_terminal(service, job.job_id)
        assert completed.state is EnrollmentJobState.SUCCEEDED
        assert len(provisioner.calls) == 1
        await service.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (
            ProfileLoginManualAttention("upstream-secret"),
            EnrollmentErrorCode.MANUAL_ATTENTION,
        ),
        (
            ProfileProjectAuthorizationRequired("upstream-secret"),
            EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED,
        ),
        (
            ProfileLoginRetryableFailed("upstream-secret"),
            EnrollmentErrorCode.LOGIN_RETRYABLE,
        ),
        (ProfileLoginFailed("upstream-secret"), EnrollmentErrorCode.LOGIN_FAILED),
        (ProfileProbeFailed("upstream-secret"), EnrollmentErrorCode.PROBE_FAILED),
        (
            ProfileActivationConflict("upstream-secret"),
            EnrollmentErrorCode.ACTIVATION_CONFLICT,
        ),
        (
            InvalidProvisionRequest("upstream-secret"),
            EnrollmentErrorCode.INVALID_PROVISION_REQUEST,
        ),
        (
            ProfileProvisionError("upstream-secret"),
            EnrollmentErrorCode.PROVISION_FAILED,
        ),
        (RuntimeError("upstream-secret"), EnrollmentErrorCode.PROVISION_FAILED),
    ],
)
def test_provision_failures_expose_only_static_error_codes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    expected_code: EnrollmentErrorCode,
) -> None:
    class FailingProvisioner:
        async def provision(self, **_kwargs: Any):
            raise failure

    async def scenario() -> None:
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            FailingProvisioner(),  # type: ignore[arg-type]
        )
        job = await service.submit(
            EnrollmentRequest("acc_failure", _credentials()),
        )
        failed = await _wait_terminal(service, job.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is expected_code
        assert failed.error_detail_code is None
        assert failed.result is None
        rendered = f"{failed!r} {failed!s} {caplog.text}"
        assert "upstream-secret" not in rendered
        await service.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failure", "expected_code", "expected_detail"),
    [
        (
            ProfileLoginManualAttention(
                error_detail_code=ProfileLoginErrorDetailCode.CAPTCHA,
            ),
            EnrollmentErrorCode.MANUAL_ATTENTION,
            EnrollmentErrorDetailCode.CAPTCHA,
        ),
        (
            ProfileProjectAuthorizationRequired(
                error_detail_code=(
                    ProfileLoginErrorDetailCode.PROJECT_API_KEY_REQUIRED
                ),
            ),
            EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED,
            EnrollmentErrorDetailCode.PROJECT_API_KEY_REQUIRED,
        ),
        (
            ProfileLoginRetryableFailed(
                error_detail_code=ProfileLoginErrorDetailCode.STORAGE_EXPORT_TIMEOUT,
            ),
            EnrollmentErrorCode.LOGIN_RETRYABLE,
            EnrollmentErrorDetailCode.STORAGE_EXPORT_TIMEOUT,
        ),
        (
            ProfileLoginFailed(
                error_detail_code=ProfileLoginErrorDetailCode.CREDENTIALS_REJECTED,
            ),
            EnrollmentErrorCode.LOGIN_FAILED,
            EnrollmentErrorDetailCode.CREDENTIALS_REJECTED,
        ),
    ],
)
def test_login_detail_codes_cross_the_second_enrollment_allowlist(
    tmp_path: Path,
    failure: Exception,
    expected_code: EnrollmentErrorCode,
    expected_detail: EnrollmentErrorDetailCode,
) -> None:
    enrollment_details = {item.value for item in EnrollmentErrorDetailCode}
    login_details = {item.value for item in ProfileLoginErrorDetailCode}
    assert login_details < enrollment_details
    assert enrollment_details - login_details == {
        "restarted_profile_probe_generate_botguard_failed"
    }

    class FailingProvisioner:
        async def provision(self, **_kwargs: Any):
            raise failure

    async def scenario() -> None:
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            FailingProvisioner(),  # type: ignore[arg-type]
        )
        job = await service.submit(
            EnrollmentRequest("acc_detailed_failure", _credentials()),
        )
        failed = await _wait_terminal(service, job.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is expected_code
        assert failed.error_detail_code is expected_detail
        assert failed.result is None
        await service.shutdown()

    asyncio.run(scenario())


def test_hostile_exception_detail_attribute_falls_back_to_none(
    tmp_path: Path,
) -> None:
    secret = "hostile-enrollment-detail-that-must-not-escape"

    class HostileManual(ProfileLoginManualAttention):
        def __getattribute__(self, name: str) -> object:
            if name == "error_detail_code":
                raise RuntimeError(secret)
            return super().__getattribute__(name)

    class RawStringManual(ProfileLoginManualAttention):
        def __getattribute__(self, name: str) -> object:
            if name == "error_detail_code":
                return "captcha"
            return super().__getattribute__(name)

    async def run_failure(failure: Exception, suffix: str) -> None:
        class FailingProvisioner:
            async def provision(self, **_kwargs: Any):
                raise failure

        service = EnrollmentService(
            AccountStore(tmp_path / suffix),
            FailingProvisioner(),  # type: ignore[arg-type]
        )
        job = await service.submit(
            EnrollmentRequest(f"acc_{suffix}", _credentials(suffix)),
        )
        failed = await _wait_terminal(service, job.job_id)
        assert failed.error_code is EnrollmentErrorCode.MANUAL_ATTENTION
        assert failed.error_detail_code is None
        assert secret not in f"{failed!s} {failed!r}"
        await service.shutdown()

    asyncio.run(
        run_failure(
            HostileManual(
                secret,
                error_detail_code=ProfileLoginErrorDetailCode.CAPTCHA,
            ),
            "hostile_detail",
        )
    )
    asyncio.run(
        run_failure(
            RawStringManual(secret),
            "raw_string_detail",
        )
    )


def test_proxy_without_vault_fails_before_provision_with_static_code(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provisioner = _RecordingProvisioner()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
        )
        proxy_url = "http://secret:password@proxy.invalid:8080"
        job = await service.submit(
            EnrollmentRequest("acc_no_vault", _credentials(), proxy_url),
        )
        failed = await _wait_terminal(service, job.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is EnrollmentErrorCode.PROXY_VAULT_UNAVAILABLE
        assert provisioner.calls == []
        assert proxy_url not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_registration_and_proxy_storage_failures_hide_upstream_text() -> None:
    secret_marker = "upstream-preparation-secret"

    class FailingStore:
        def get_account(self, _account_id: str):
            raise RuntimeError(secret_marker)

    class FailingVault:
        def put(self, _proxy_ref: str, _proxy_url: str) -> None:
            raise RuntimeError(secret_marker)

    async def scenario() -> None:
        registration = EnrollmentService(
            FailingStore(),  # type: ignore[arg-type]
            _RecordingProvisioner(),  # type: ignore[arg-type]
        )
        registration_job = await registration.submit(
            EnrollmentRequest("acc_registration_failure", _credentials()),
        )
        registration_failed = await _wait_terminal(
            registration,
            registration_job.job_id,
        )
        assert registration_failed.error_code is (
            EnrollmentErrorCode.ACCOUNT_REGISTRATION_FAILED
        )
        assert secret_marker not in repr(registration_failed)
        await registration.shutdown()

        class ExistingStore:
            def get_account(self, _account_id: str):
                return object()

        proxy = EnrollmentService(
            ExistingStore(),  # type: ignore[arg-type]
            _RecordingProvisioner(),  # type: ignore[arg-type]
            proxy_vault=FailingVault(),  # type: ignore[arg-type]
        )
        proxy_job = await proxy.submit(
            EnrollmentRequest(
                "acc_proxy_failure",
                _credentials(),
                "http://user:password@proxy.invalid:8080",
            ),
        )
        proxy_failed = await _wait_terminal(proxy, proxy_job.job_id)
        assert proxy_failed.error_code is EnrollmentErrorCode.PROXY_STORAGE_FAILED
        assert secret_marker not in repr(proxy_failed)
        await proxy.shutdown()

    asyncio.run(scenario())


def test_immediate_cancel_handles_task_that_has_not_started(tmp_path: Path) -> None:
    async def scenario() -> None:
        provisioner = _RecordingProvisioner()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
        )
        job = await service.submit(
            EnrollmentRequest("acc_cancel_early", _credentials()),
        )

        cancelled = await service.cancel(job.job_id)

        assert cancelled.state is EnrollmentJobState.CANCELLED
        assert provisioner.calls == []
        assert await service.cancel(job.job_id) == cancelled
        await service.shutdown()

    asyncio.run(scenario())


def test_cancel_sends_one_request_while_job_finishes_cleanup(tmp_path: Path) -> None:
    class CancellationCleanupProvisioner:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.cancel_received = asyncio.Event()
            self.allow_cleanup = asyncio.Event()

        async def provision(self, **kwargs: Any) -> ProfileProvisionResult:
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancel_received.set()
                await self.allow_cleanup.wait()
                raise

    async def scenario() -> None:
        provisioner = CancellationCleanupProvisioner()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
        )
        job = await service.submit(
            EnrollmentRequest("acc_cancel_once", _credentials()),
        )
        await asyncio.wait_for(provisioner.started.wait(), timeout=1)
        job_task = service._tasks[job.job_id]

        cancel_task = asyncio.create_task(service.cancel(job.job_id))
        await asyncio.wait_for(provisioner.cancel_received.wait(), timeout=1)
        await asyncio.sleep(0)

        assert job_task.cancelling() == 1
        assert not cancel_task.done()

        provisioner.allow_cleanup.set()
        cancelled = await asyncio.wait_for(cancel_task, timeout=1)
        assert cancelled.state is EnrollmentJobState.CANCELLED
        await service.shutdown()

    asyncio.run(scenario())


def test_shutdown_cancels_running_and_queued_jobs_then_rejects_submit(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provisioner = _BlockingProvisioner()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            max_concurrency=1,
        )
        jobs = [
            await service.submit(
                EnrollmentRequest(f"acc_shutdown_{index}", _credentials(str(index)))
            )
            for index in range(3)
        ]
        await asyncio.wait_for(provisioner.overlap_reached.wait(), timeout=1)
        statuses = [await service.get_status(job.job_id) for job in jobs]
        assert [item.state for item in statuses].count(EnrollmentJobState.RUNNING) == 1
        assert [item.state for item in statuses].count(EnrollmentJobState.QUEUED) == 2

        await service.shutdown()

        final = [await service.get_status(job.job_id) for job in jobs]
        assert all(item.state is EnrollmentJobState.CANCELLED for item in final)
        assert provisioner.active == 0
        assert service.is_closed
        assert service._tasks == {}
        await service.shutdown()
        with pytest.raises(EnrollmentServiceClosed):
            await service.submit(
                EnrollmentRequest("acc_after_shutdown", _credentials("closed"))
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("value", [0, 6, True, 1.5])
def test_max_concurrency_is_strictly_bounded(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ValueError, match="between 1 and 5"):
        EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            _RecordingProvisioner(),  # type: ignore[arg-type]
            max_concurrency=value,
        )


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_max_history_must_be_positive(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            _RecordingProvisioner(),  # type: ignore[arg-type]
            max_history=value,
        )


def test_history_evicts_only_oldest_terminal_jobs_and_their_idempotency(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            _RecordingProvisioner(),  # type: ignore[arg-type]
            max_history=2,
        )
        completed_ids: list[str] = []
        for index in range(4):
            job = await service.submit(
                EnrollmentRequest(
                    f"acc_history_{index}",
                    _credentials(str(index)),
                ),
                idempotency_key=f"idem_history_{index}",
            )
            await _wait_terminal(service, job.job_id)
            completed_ids.append(job.job_id)
            while job.job_id in service._tasks:
                await asyncio.sleep(0)

        retained = await service.list_jobs()
        assert [item.job_id for item in retained] == completed_ids[-2:]
        with pytest.raises(EnrollmentJobNotFound):
            await service.get_status(completed_ids[0])

        # Eviction removes the reverse idempotency mapping, so a durable
        # producer may legitimately resubmit an expired outbox record.
        replacement = await service.submit(
            EnrollmentRequest("acc_history_0", _credentials("replacement")),
            idempotency_key="idem_history_0",
        )
        assert replacement.job_id != completed_ids[0]
        await _wait_terminal(service, replacement.job_id)
        await service.shutdown()

    asyncio.run(scenario())


def test_shutdown_remains_safe_when_terminal_pruning_evicts_cancelled_jobs(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provisioner = _BlockingProvisioner()
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            provisioner,  # type: ignore[arg-type]
            max_concurrency=1,
            max_history=1,
        )
        for index in range(3):
            await service.submit(
                EnrollmentRequest(
                    f"acc_pruned_shutdown_{index}",
                    _credentials(str(index)),
                )
            )
        await asyncio.wait_for(provisioner.overlap_reached.wait(), timeout=1)

        await service.shutdown()

        assert service._tasks == {}
        assert provisioner.active == 0
        retained = await service.list_jobs()
        assert len(retained) == 1
        assert retained[0].state is EnrollmentJobState.CANCELLED

    asyncio.run(scenario())


def test_public_contract_lists_only_safe_fields_and_documents_restart_policy(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            _RecordingProvisioner(),  # type: ignore[arg-type]
        )
        job = await service.submit(
            EnrollmentRequest("acc_public", _credentials()),
        )
        completed = await _wait_terminal(service, job.job_id)
        listed = await service.list_jobs()

        assert listed == (completed,)
        assert set(asdict(completed)) == {
            "account_id",
            "job_id",
            "state",
            "created_at",
            "updated_at",
            "result",
            "error_code",
            "error_detail_code",
        }
        assert set(asdict(completed.result)) == {"generation_id", "revision"}
        assert RESTART_RECOVERY_POLICY == "durable_producer_must_resubmit"
        assert re.fullmatch(r"job_[0-9a-f]{32}", completed.job_id)
        missing_id = "job_missing_opaque"
        with pytest.raises(EnrollmentJobNotFound) as missing:
            await service.get_status(missing_id)
        assert missing_id not in str(missing.value)
        await service.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("unsafe", ["", "../escape", "has space", "x" * 129])
def test_unsafe_opaque_inputs_are_rejected_without_echo(
    tmp_path: Path,
    unsafe: str,
) -> None:
    credentials = _credentials()
    with pytest.raises(InvalidEnrollmentRequest) as account_error:
        EnrollmentRequest(unsafe, credentials)
    assert unsafe not in str(account_error.value) or unsafe == ""

    async def scenario() -> None:
        service = EnrollmentService(
            AccountStore(tmp_path / "accounts"),
            _RecordingProvisioner(),  # type: ignore[arg-type]
        )
        with pytest.raises(InvalidEnrollmentRequest) as idempotency_error:
            await service.submit(
                EnrollmentRequest("acc_safe", credentials),
                idempotency_key=unsafe,
            )
        assert unsafe not in str(idempotency_error.value) or unsafe == ""
        await service.shutdown()

    asyncio.run(scenario())
