from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from aistudio_api.application.enrollment_service import (
    EnrollmentConflict,
    EnrollmentErrorDetailCode,
    EnrollmentErrorCode,
    EnrollmentJobNotFound,
    EnrollmentJobState,
    _fingerprint_key,
    _proxy_ref,
)
from aistudio_api.application.profile_import_service import (
    PROFILE_IMPORT_PRODUCER,
    ProfileImportService,
)
from aistudio_api.application.profile_provisioner import (
    ProfileProbeContext,
    ProfileProjectAuthorizationRequired,
)
from aistudio_api.infrastructure.account import account_store as account_store_module
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.profile_bundle import (
    ExtractedProfileBundle,
    ProfileBundleManifest,
    PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    ProfileBundleCodec,
    ProfileRuntimeDescriptor,
)
from aistudio_api.infrastructure.account.proxy_vault import ProxyVault


ACCOUNT_ONE = "acc_" + ("1" * 64)
ACCOUNT_TWO = "acc_" + ("2" * 64)
RUNTIME = ProfileRuntimeDescriptor(
    platform="linux-amd64",
    browser_version="146.0.7680.177",
    wrapper_version="0.5.6",
)
KEY = bytes(range(32))


@pytest.fixture(autouse=True)
def _disable_legacy_auth_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        account_store_module,
        "_resolve_legacy_auth_file",
        lambda: None,
    )


def _make_bundle(
    tmp_path: Path,
    codec: ProfileBundleCodec,
    *,
    account_id: str = ACCOUNT_ONE,
    name: str = "profile",
    proxy_url: str | None = None,
    build_readiness: str = "passed",
    files: dict[str, str] | None = None,
) -> Path:
    profile = tmp_path / f"source-{name}"
    profile.mkdir()
    for relative, value in (files or {"Default/Cookies": "profile-state"}).items():
        target = profile / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value, encoding="utf-8")
    bundle = tmp_path / f"{name}.bundle"
    codec.export(
        bundle,
        account_id=account_id,
        profile_dir=profile,
        fingerprint_key=_fingerprint_key(account_id),
        proxy_url=proxy_url,
        runtime=RUNTIME,
        build_readiness=build_readiness,
    )
    return bundle


async def _wait_for_state(
    service: ProfileImportService,
    job_id: str,
    states: set[EnrollmentJobState],
):
    async def poll():
        while True:
            status = await service.get_status(job_id)
            if status.state in states:
                return status
            await asyncio.sleep(0)

    return await asyncio.wait_for(poll(), timeout=3)


async def _wait_terminal(service: ProfileImportService, job_id: str):
    return await _wait_for_state(
        service,
        job_id,
        {
            EnrollmentJobState.SUCCEEDED,
            EnrollmentJobState.FAILED,
            EnrollmentJobState.CANCELLED,
        },
    )


class _FakeForwarder:
    def __init__(self, upstream: str) -> None:
        self._upstream = upstream
        self.start_calls = 0
        self.close_calls = 0
        self.started = False
        self.closed = False

    @property
    def browser_proxy_url(self) -> str:
        if not self.started:
            raise RuntimeError("not started")
        return "http://127.0.0.1:32123"

    async def start(self) -> "_FakeForwarder":
        self.start_calls += 1
        self.started = True
        return self

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True

    def __repr__(self) -> str:
        return "_FakeForwarder()"


class _ForwarderFactory:
    def __init__(self) -> None:
        self.instances: list[_FakeForwarder] = []

    def __call__(self, upstream: str) -> _FakeForwarder:
        instance = _FakeForwarder(upstream)
        self.instances.append(instance)
        return instance


class _TwoRoundProbe:
    def __init__(self, forwarders: _ForwarderFactory | None = None) -> None:
        self.contexts: list[ProfileProbeContext] = []
        self.rounds = 0
        self.forwarders = forwarders

    async def __call__(self, context: ProfileProbeContext) -> bool:
        self.contexts.append(context)
        for _ in range(2):
            assert (context.profile_dir / "Default" / "Cookies").read_text(
                encoding="utf-8"
            ) == "profile-state"
            if self.forwarders is not None:
                forwarder = self.forwarders.instances[0]
                assert forwarder.started
                assert forwarder.close_calls == 0
            self.rounds += 1
            await asyncio.sleep(0)
        return True


class _BlockingProbe:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def __call__(self, _context: ProfileProbeContext) -> bool:
        self.started.set()
        try:
            await self.release.wait()
            return True
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _service(
    tmp_path: Path,
    probe: Any | None = None,
    *,
    probe_factory: Any | None = None,
    codec: ProfileBundleCodec | None = None,
    vault: ProxyVault | None = None,
    forwarders: _ForwarderFactory | None = None,
    max_concurrency: int = 1,
    max_history: int = 4096,
    capacity_gate: asyncio.Semaphore | None = None,
) -> tuple[ProfileImportService, AccountStore, ProfileBundleCodec]:
    actual_codec = codec or ProfileBundleCodec(KEY)
    store = AccountStore(tmp_path / "accounts")
    return (
        ProfileImportService(
            store,
            actual_codec,
            probe,
            expected_runtime=RUNTIME,
            probe_factory=probe_factory,
            proxy_vault=vault,
            forwarder_factory=forwarders or _ForwarderFactory(),
            max_concurrency=max_concurrency,
            max_history=max_history,
            capacity_gate=capacity_gate,
        ),
        store,
        actual_codec,
    )


def test_success_calls_one_probe_which_owns_two_fresh_runtime_rounds_and_activates(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        proxy_url = (
            "socks5://secret-user:secret-password@secret-proxy.invalid:1080"
        )
        vault = ProxyVault(tmp_path / "proxies.json", master_key=b"v" * 32)
        forwarders = _ForwarderFactory()
        probe = _TwoRoundProbe(forwarders)
        service, store, codec = _service(
            tmp_path,
            probe,
            vault=vault,
            forwarders=forwarders,
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="secret-path-sentinel",
            proxy_url=proxy_url,
        )

        submitted = await service.submit(
            ACCOUNT_ONE,
            bundle,
            idempotency_key="idem_success",
        )
        completed = await _wait_terminal(service, submitted.job_id)

        assert submitted.state is EnrollmentJobState.QUEUED
        assert completed.state is EnrollmentJobState.SUCCEEDED
        assert completed.error_code is None
        assert completed.result is not None
        assert not bundle.exists()
        assert probe.rounds == 2
        assert len(probe.contexts) == 1
        assert len(forwarders.instances) == 1
        assert forwarders.instances[0].start_calls == 1
        assert forwarders.instances[0].close_calls == 1
        assert probe.contexts[0].proxy_url == "http://127.0.0.1:32123"

        account = store.get_account(ACCOUNT_ONE)
        assert account is not None
        assert account.name == "Managed account"
        assert account.email is None
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id == completed.result.generation_id
        assert state.candidate_generation_id is None
        assert state.fingerprint_key == _fingerprint_key(ACCOUNT_ONE)
        expected_proxy_ref = _proxy_ref(ACCOUNT_ONE, proxy_url)
        assert state.proxy_ref == expected_proxy_ref
        assert vault.resolve(expected_proxy_ref) == proxy_url
        generation = store.get_generation(
            ACCOUNT_ONE,
            completed.result.generation_id,
        )
        assert generation is not None
        assert generation.producer == PROFILE_IMPORT_PRODUCER
        profile_dir = store.get_generation_profile_path(
            ACCOUNT_ONE,
            completed.result.generation_id,
        )
        assert profile_dir is not None
        assert (profile_dir / "Default" / "Cookies").read_text(
            encoding="utf-8"
        ) == "profile-state"
        auth_file = store.get_generation_auth_path(
            ACCOUNT_ONE,
            completed.result.generation_id,
            require_exists=True,
        )
        assert auth_file is not None
        assert json.loads(auth_file.read_text(encoding="utf-8")) == {}
        assert not list(store.accounts_dir.glob(".profile-import-*"))
        assert not list(profile_dir.parent.glob(".profile-import-*"))

        public = " ".join(
            (
                repr(service),
                repr(submitted),
                repr(completed),
                json.dumps(asdict(completed), default=lambda item: item.value),
            )
        )
        persisted_json = b"\n".join(
            path.read_bytes() for path in tmp_path.rglob("*.json")
        )
        for secret in (
            proxy_url,
            "secret-password",
            "secret-proxy.invalid",
            str(bundle),
        ):
            assert secret not in public
        assert proxy_url.encode() not in persisted_json
        assert "secret-path-sentinel" not in repr(service)
        assert "secret-path-sentinel" not in repr(service._jobs)
        assert service._owned_bundle_paths == {}
        assert await service.list() == (completed,)
        await service.shutdown()

    asyncio.run(scenario())


def test_project_blocker_retains_failed_candidate_and_never_replaces_active(
    tmp_path: Path,
) -> None:
    secret = "secret-project-sentinel"

    class ProjectBlockedProbe:
        async def __call__(self, _context: ProfileProbeContext) -> bool:
            raise ProfileProjectAuthorizationRequired(secret)

    async def scenario() -> None:
        service, store, codec = _service(tmp_path, ProjectBlockedProbe())
        store.save_account("Managed account", None, {}, account_id=ACCOUNT_ONE)
        old = store.create_generation(
            ACCOUNT_ONE,
            auth_state={},
            fingerprint_key=_fingerprint_key(ACCOUNT_ONE),
            producer="old-active",
        )
        old_state = store.get_generation_state(ACCOUNT_ONE)
        assert old_state is not None
        store.activate_generation(
            ACCOUNT_ONE,
            old.generation_id,
            expected_revision=old_state.activation_revision,
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="project-blocked",
            build_readiness=(
                PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED
            ),
        )

        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED
        assert not bundle.exists()
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id == old.generation_id
        assert state.candidate_generation_id is not None
        assert state.candidate_generation_id != old.generation_id
        candidate = store.get_generation(
            ACCOUNT_ONE,
            state.candidate_generation_id,
        )
        assert candidate is not None
        assert candidate.source_readiness == (
            PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED
        )
        candidate_profile = store.get_generation_profile_path(
            ACCOUNT_ONE,
            state.candidate_generation_id,
        )
        assert candidate_profile is not None
        assert (candidate_profile / "Default" / "Cookies").is_file()
        assert secret not in repr(service)
        assert secret not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_botguard_blocked_bundle_is_probed_job_locally_but_never_activated(
    tmp_path: Path,
) -> None:
    class BotguardFailedProbe:
        last_failure_code = (
            PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        )
        last_cleanup_succeeded = True

        async def __call__(self, _context: ProfileProbeContext) -> bool:
            return False

    async def scenario() -> None:
        probes: list[BotguardFailedProbe] = []

        def probe_factory() -> BotguardFailedProbe:
            probe = BotguardFailedProbe()
            probes.append(probe)
            return probe

        service, store, codec = _service(
            tmp_path,
            probe_factory=probe_factory,
        )
        store.save_account("Managed account", None, {}, account_id=ACCOUNT_ONE)
        old = store.create_generation(
            ACCOUNT_ONE,
            auth_state={},
            fingerprint_key=_fingerprint_key(ACCOUNT_ONE),
            producer="old-active",
        )
        old_state = store.get_generation_state(ACCOUNT_ONE)
        assert old_state is not None
        store.activate_generation(
            ACCOUNT_ONE,
            old.generation_id,
            expected_revision=old_state.activation_revision,
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="botguard-blocked",
            build_readiness=(
                PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
            ),
        )

        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is EnrollmentErrorCode.PROBE_FAILED
        assert failed.error_detail_code is (
            EnrollmentErrorDetailCode.RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        )
        assert failed.result is None
        assert len(probes) == 1
        assert service._probe_instances_in_use == set()
        assert not bundle.exists()
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id == old.generation_id
        assert state.candidate_generation_id is not None
        candidate = store.get_generation(
            ACCOUNT_ONE,
            state.candidate_generation_id,
        )
        assert candidate is not None
        assert candidate.source_readiness == (
            PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        )
        await service.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "build_readiness",
    [
        PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
        PROFILE_BUNDLE_BUILD_READINESS_PROJECT_API_KEY_REQUIRED,
    ],
)
def test_blocked_bundle_with_unexpected_passing_probe_remains_candidate(
    tmp_path: Path,
    build_readiness: str,
) -> None:
    class PassingProbe:
        async def __call__(self, _context: ProfileProbeContext) -> bool:
            return True

    async def scenario() -> None:
        service, store, codec = _service(tmp_path, PassingProbe())
        store.save_account("Managed account", None, {}, account_id=ACCOUNT_ONE)
        old = store.create_generation(
            ACCOUNT_ONE,
            auth_state={},
            fingerprint_key=_fingerprint_key(ACCOUNT_ONE),
            producer="old-active",
        )
        old_state = store.get_generation_state(ACCOUNT_ONE)
        assert old_state is not None
        store.activate_generation(
            ACCOUNT_ONE,
            old.generation_id,
            expected_revision=old_state.activation_revision,
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="unexpected-pass",
            build_readiness=build_readiness,
        )

        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is EnrollmentErrorCode.SOURCE_READINESS_BLOCKED
        assert failed.error_detail_code is None
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id == old.generation_id
        assert state.candidate_generation_id is not None
        candidate = store.get_generation(
            ACCOUNT_ONE,
            state.candidate_generation_id,
        )
        assert candidate is not None
        assert candidate.source_readiness == build_readiness
        assert not bundle.exists()
        await service.shutdown()

    asyncio.run(scenario())


def test_botguard_probe_detail_requires_exact_code_and_successful_cleanup(
    tmp_path: Path,
) -> None:
    class UnsafeDiagnosticProbe:
        last_failure_code = (
            PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        )
        last_cleanup_succeeded = False

        async def __call__(self, _context: ProfileProbeContext) -> bool:
            return False

    async def scenario() -> None:
        service, store, codec = _service(tmp_path, UnsafeDiagnosticProbe())
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="cleanup-not-proven",
            build_readiness=(
                PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
            ),
        )

        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.error_code is EnrollmentErrorCode.PROBE_FAILED
        assert failed.error_detail_code is None
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id is None
        assert state.candidate_generation_id is not None
        await service.shutdown()

    asyncio.run(scenario())


def test_cancel_closes_forwarder_once_deletes_bundle_and_leaves_candidate(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        proxy_url = "http://user:password@proxy.invalid:8080"
        vault = ProxyVault(tmp_path / "proxies.json", master_key=b"v" * 32)
        forwarders = _ForwarderFactory()
        probe = _BlockingProbe()
        service, store, codec = _service(
            tmp_path,
            probe,
            vault=vault,
            forwarders=forwarders,
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="cancelled",
            proxy_url=proxy_url,
        )
        submitted = await service.submit(ACCOUNT_ONE, bundle)
        await asyncio.wait_for(probe.started.wait(), timeout=2)

        cancelled = await service.cancel(submitted.job_id)

        assert cancelled.state is EnrollmentJobState.CANCELLED
        assert cancelled.error_code is None
        assert probe.cancelled
        assert not bundle.exists()
        assert forwarders.instances[0].close_calls == 1
        assert forwarders.instances[0].closed
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id is None
        assert state.candidate_generation_id is not None
        assert service._owned_bundle_paths == {}
        await service.shutdown()

    asyncio.run(scenario())


def test_credentialed_https_proxy_fails_closed_before_probe_or_activation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        proxy_url = "https://secret-user:secret-password@proxy.invalid:8443"
        vault = ProxyVault(tmp_path / "proxies.json", master_key=b"v" * 32)
        forwarders = _ForwarderFactory()
        probe = _TwoRoundProbe()
        service, store, codec = _service(
            tmp_path,
            probe,
            vault=vault,
            forwarders=forwarders,
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="https-proxy",
            proxy_url=proxy_url,
        )
        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.error_code is (
            EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED
        )
        assert probe.rounds == 0
        assert forwarders.instances == []
        assert not bundle.exists()
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id is None
        assert state.candidate_generation_id is not None
        assert proxy_url not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_forwarder_close_failure_is_once_and_prevents_activation(tmp_path: Path) -> None:
    secret = "secret-forwarder-close"

    class CloseFailingForwarder(_FakeForwarder):
        async def close(self) -> None:
            await super().close()
            raise RuntimeError(secret)

    class CloseFailingFactory(_ForwarderFactory):
        def __call__(self, upstream: str) -> _FakeForwarder:
            instance = CloseFailingForwarder(upstream)
            self.instances.append(instance)
            return instance

    async def scenario() -> None:
        proxy_url = "http://user:password@proxy.invalid:8080"
        vault = ProxyVault(tmp_path / "proxies.json", master_key=b"v" * 32)
        forwarders = CloseFailingFactory()
        probe = _TwoRoundProbe(forwarders)
        service, store, codec = _service(
            tmp_path,
            probe,
            vault=vault,
            forwarders=forwarders,
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="close-failure",
            proxy_url=proxy_url,
        )
        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.error_code is (
            EnrollmentErrorCode.PROXY_FORWARDER_CLOSE_FAILED
        )
        assert probe.rounds == 2
        assert forwarders.instances[0].close_calls == 1
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id is None
        assert state.candidate_generation_id is not None
        assert secret not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_idempotency_discards_redundant_bundle_but_conflicts_keep_ownership(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        probe = _BlockingProbe()
        service, _store, codec = _service(tmp_path, probe)
        first_bundle = _make_bundle(tmp_path, codec, name="idem-first")
        duplicate_bundle = _make_bundle(tmp_path, codec, name="idem-duplicate")
        conflict_bundle = _make_bundle(tmp_path, codec, name="idem-conflict")
        other_bundle = _make_bundle(
            tmp_path,
            codec,
            account_id=ACCOUNT_TWO,
            name="idem-other",
        )

        first = await service.submit(
            ACCOUNT_ONE,
            first_bundle,
            idempotency_key="idem_one",
        )
        await asyncio.wait_for(probe.started.wait(), timeout=2)
        duplicate = await service.submit(
            ACCOUNT_ONE,
            duplicate_bundle,
            idempotency_key="idem_one",
        )
        assert duplicate.job_id == first.job_id
        assert not duplicate_bundle.exists()
        assert first_bundle.exists()

        with pytest.raises(EnrollmentConflict):
            await service.submit(
                ACCOUNT_ONE,
                conflict_bundle,
                idempotency_key="idem_two",
            )
        assert conflict_bundle.exists()
        with pytest.raises(EnrollmentConflict):
            await service.submit(
                ACCOUNT_TWO,
                other_bundle,
                idempotency_key="idem_one",
            )
        assert other_bundle.exists()

        probe.release.set()
        completed = await _wait_terminal(service, first.job_id)
        assert completed.state is EnrollmentJobState.SUCCEEDED
        assert not first_bundle.exists()
        replay = await service.submit(
            ACCOUNT_ONE,
            first_bundle,
            idempotency_key="idem_one",
        )
        assert replay == completed
        conflict_bundle.unlink()
        other_bundle.unlink()
        await service.shutdown()

    asyncio.run(scenario())


def test_partial_copy_failure_never_publishes_partial_candidate_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistudio_api.application import profile_import_service as module

    async def scenario() -> None:
        probe = _TwoRoundProbe()
        service, store, codec = _service(tmp_path, probe)
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="copy-failure",
            files={
                "Default/Cookies": "profile-state",
                "Default/Preferences": "preferences",
            },
        )
        original = module._copy_regular_file
        calls = 0

        def fail_second(source: Path, destination: Path) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("secret-copy-failure")
            original(source, destination)

        monkeypatch.setattr(module, "_copy_regular_file", fail_second)
        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is EnrollmentErrorCode.PROVISION_FAILED
        assert not bundle.exists()
        assert probe.rounds == 0
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.active_generation_id is None
        assert state.candidate_generation_id is not None
        candidate = store.get_generation_profile_path(
            ACCOUNT_ONE,
            state.candidate_generation_id,
        )
        assert candidate is not None
        assert list(candidate.iterdir()) == []
        assert not list(candidate.parent.glob(".profile-import-*"))
        assert "secret-copy-failure" not in repr(failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_probe_failure_and_invalid_bundle_use_static_errors_and_delete_inputs(
    tmp_path: Path,
) -> None:
    class FalseProbe:
        async def __call__(self, _context: ProfileProbeContext) -> bool:
            return False

    async def scenario() -> None:
        service, store, codec = _service(tmp_path, FalseProbe())
        bundle = _make_bundle(tmp_path, codec, name="probe-failure")
        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)
        assert failed.error_code is EnrollmentErrorCode.PROBE_FAILED
        assert not bundle.exists()
        state = store.get_generation_state(ACCOUNT_ONE)
        assert state is not None
        assert state.candidate_generation_id is not None

        invalid = tmp_path / "invalid-secret-path.bundle"
        invalid.write_bytes(b"not-a-bundle")
        second = await service.submit(ACCOUNT_TWO, invalid)
        invalid_failed = await _wait_terminal(service, second.job_id)
        assert invalid_failed.error_code is (
            EnrollmentErrorCode.INVALID_PROVISION_REQUEST
        )
        assert not invalid.exists()
        assert "invalid-secret-path" not in repr(invalid_failed)
        await service.shutdown()

    asyncio.run(scenario())


def test_management_import_rejects_authenticated_legacy_schema_downgrade(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class PassingProbe:
        async def __call__(self, _context: ProfileProbeContext) -> bool:
            raise AssertionError("legacy bundle must be rejected before probe")

    def legacy_extract(
        _self: ProfileBundleCodec,
        _bundle_path: Path,
        destination: Path,
        **_kwargs: Any,
    ) -> ExtractedProfileBundle:
        profile = destination / "profile"
        (profile / "Default").mkdir(parents=True)
        (profile / "Default" / "Cookies").write_bytes(b"legacy-state")
        return ExtractedProfileBundle(
            manifest=ProfileBundleManifest(
                schema=1,
                account_id=ACCOUNT_ONE,
                created_at="2026-08-12T00:00:00Z",
                browser_engine="cloakbrowser-chromium",
                browser_platform=RUNTIME.platform,
                browser_version=RUNTIME.browser_version,
                wrapper_version=RUNTIME.wrapper_version,
                fingerprint_key=_fingerprint_key(ACCOUNT_ONE),
            ),
            profile_dir=profile,
            file_count=1,
            unpacked_bytes=len(b"legacy-state"),
        )

    monkeypatch.setattr(ProfileBundleCodec, "extract", legacy_extract)

    async def scenario() -> None:
        service, store, _codec = _service(tmp_path, PassingProbe())
        bundle = tmp_path / "legacy.bundle"
        bundle.write_bytes(b"authenticated-legacy-placeholder")

        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.state is EnrollmentJobState.FAILED
        assert failed.error_code is EnrollmentErrorCode.INVALID_PROVISION_REQUEST
        assert store.get_account(ACCOUNT_ONE) is None
        assert not bundle.exists()
        await service.shutdown()

    asyncio.run(scenario())


def test_terminal_publish_happens_after_secret_candidate_references_are_dropped(
    tmp_path: Path,
) -> None:
    class InspectingService(ProfileImportService):
        prepared_at_finish: object = "not-observed"
        bundle_at_finish: object = "not-observed"
        owned_paths_at_finish: object = "not-observed"

        async def _finish(self, job_id: str, **kwargs: Any) -> None:
            job_task = self._tasks.get(job_id)
            frame = None if job_task is None else job_task.get_coro().cr_frame
            if frame is not None:
                self.prepared_at_finish = frame.f_locals.get("prepared")
                self.bundle_at_finish = frame.f_locals.get("bundle_path")
            self.owned_paths_at_finish = dict(self._owned_bundle_paths)
            await super()._finish(job_id, **kwargs)

    class FalseProbe:
        async def __call__(self, _context: ProfileProbeContext) -> bool:
            return False

    async def scenario() -> None:
        codec = ProfileBundleCodec(KEY)
        store = AccountStore(tmp_path / "accounts")
        vault = ProxyVault(tmp_path / "proxies.json", master_key=b"v" * 32)
        service = InspectingService(
            store,
            codec,
            FalseProbe(),
            expected_runtime=RUNTIME,
            proxy_vault=vault,
            forwarder_factory=_ForwarderFactory(),
        )
        bundle = _make_bundle(
            tmp_path,
            codec,
            name="secret-reference",
            proxy_url="http://secret-user:secret-password@proxy.invalid:8080",
        )
        submitted = await service.submit(ACCOUNT_ONE, bundle)
        failed = await _wait_terminal(service, submitted.job_id)

        assert failed.error_code is EnrollmentErrorCode.PROBE_FAILED
        assert service.prepared_at_finish is None
        assert service.bundle_at_finish is None
        assert service.owned_paths_at_finish == {}
        await service.shutdown()

    asyncio.run(scenario())


def test_concurrency_is_bounded_and_history_prunes_only_terminal_jobs(
    tmp_path: Path,
) -> None:
    class ProbeStats:
        def __init__(self) -> None:
            self.active = 0
            self.maximum = 0
            self.two_running = asyncio.Event()
            self.release = asyncio.Event()

    class ConcurrentProbe:
        def __init__(self, stats: ProbeStats) -> None:
            self.stats = stats

        async def __call__(self, _context: ProfileProbeContext) -> bool:
            self.stats.active += 1
            self.stats.maximum = max(
                self.stats.maximum,
                self.stats.active,
            )
            if self.stats.active >= 2:
                self.stats.two_running.set()
            try:
                await self.stats.release.wait()
                return True
            finally:
                self.stats.active -= 1

    async def scenario() -> None:
        stats = ProbeStats()
        service, _store, codec = _service(
            tmp_path,
            probe_factory=lambda: ConcurrentProbe(stats),
            max_concurrency=2,
            max_history=2,
        )
        accounts = ["acc_" + (str(index) * 64) for index in (3, 4, 5)]
        bundles = [
            _make_bundle(
                tmp_path,
                codec,
                account_id=account_id,
                name=f"concurrent-{index}",
            )
            for index, account_id in enumerate(accounts)
        ]
        jobs = [
            await service.submit(account_id, bundle)
            for account_id, bundle in zip(accounts, bundles, strict=True)
        ]
        await asyncio.wait_for(stats.two_running.wait(), timeout=3)
        statuses = [await service.get_status(job.job_id) for job in jobs]
        assert sum(item.state is EnrollmentJobState.RUNNING for item in statuses) == 2
        assert sum(item.state is EnrollmentJobState.QUEUED for item in statuses) == 1
        stats.release.set()
        for job in jobs:
            await _wait_terminal(service, job.job_id)
        for _ in range(10):
            if len(await service.list()) == 2:
                break
            await asyncio.sleep(0)
        assert stats.maximum == 2
        assert len(await service.list()) == 2
        with pytest.raises(EnrollmentJobNotFound):
            await service.get_status(jobs[0].job_id)
        assert all(not bundle.exists() for bundle in bundles)
        await service.shutdown()

    asyncio.run(scenario())


def test_concurrent_probe_diagnostics_are_correlated_to_job_local_instances(
    tmp_path: Path,
) -> None:
    class SharedBarrier:
        def __init__(self) -> None:
            self.active = 0
            self.two_running = asyncio.Event()
            self.release = asyncio.Event()

    class DiagnosticProbe:
        def __init__(self, barrier: SharedBarrier) -> None:
            self.barrier = barrier
            self.last_failure_code: str | None = None
            self.last_cleanup_succeeded = False

        async def __call__(self, context: ProfileProbeContext) -> bool:
            self.barrier.active += 1
            if self.barrier.active == 2:
                self.barrier.two_running.set()
            try:
                await self.barrier.release.wait()
                self.last_failure_code = (
                    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
                    if context.account_id == ACCOUNT_ONE
                    else "restarted_profile_probe_empty_output"
                )
                self.last_cleanup_succeeded = True
                return False
            finally:
                self.barrier.active -= 1

    async def scenario() -> None:
        barrier = SharedBarrier()
        probes: list[DiagnosticProbe] = []

        def probe_factory() -> DiagnosticProbe:
            probe = DiagnosticProbe(barrier)
            probes.append(probe)
            return probe

        service, _store, codec = _service(
            tmp_path,
            probe_factory=probe_factory,
            max_concurrency=2,
        )
        bundles = {
            account_id: _make_bundle(
                tmp_path,
                codec,
                account_id=account_id,
                name=f"diagnostic-{index}",
                build_readiness=(
                    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
                ),
            )
            for index, account_id in enumerate((ACCOUNT_ONE, ACCOUNT_TWO))
        }
        jobs = {
            account_id: await service.submit(account_id, bundle)
            for account_id, bundle in bundles.items()
        }

        await asyncio.wait_for(barrier.two_running.wait(), timeout=3)
        assert len(probes) == 2
        assert probes[0] is not probes[1]
        barrier.release.set()
        completed = {
            account_id: await _wait_terminal(service, job.job_id)
            for account_id, job in jobs.items()
        }

        assert completed[ACCOUNT_ONE].error_code is EnrollmentErrorCode.PROBE_FAILED
        assert completed[ACCOUNT_ONE].error_detail_code is (
            EnrollmentErrorDetailCode.RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        )
        assert completed[ACCOUNT_TWO].error_code is EnrollmentErrorCode.PROBE_FAILED
        assert completed[ACCOUNT_TWO].error_detail_code is None
        assert service._probe_instances_in_use == set()
        assert all(not bundle.exists() for bundle in bundles.values())
        await service.shutdown()

    asyncio.run(scenario())


def test_probe_factory_reusing_an_active_instance_fails_closed_per_job(
    tmp_path: Path,
) -> None:
    class SharedProbe:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def __call__(self, _context: ProfileProbeContext) -> bool:
            self.started.set()
            await self.release.wait()
            return True

    async def scenario() -> None:
        shared = SharedProbe()
        service, _store, codec = _service(
            tmp_path,
            probe_factory=lambda: shared,
            max_concurrency=3,
        )
        accounts = (
            ACCOUNT_ONE,
            ACCOUNT_TWO,
            "acc_" + ("3" * 64),
        )
        jobs = [
            await service.submit(
                account_id,
                _make_bundle(
                    tmp_path,
                    codec,
                    account_id=account_id,
                    name=f"shared-probe-{index}",
                ),
            )
            for index, account_id in enumerate(accounts)
        ]

        await asyncio.wait_for(shared.started.wait(), timeout=3)
        async def wait_for_rejections():
            while True:
                statuses = [
                    await service.get_status(job.job_id)
                    for job in jobs
                ]
                rejected = [
                    item
                    for item in statuses
                    if item.state is EnrollmentJobState.FAILED
                ]
                if len(rejected) == 2:
                    return rejected
                await asyncio.sleep(0)

        rejected = await asyncio.wait_for(wait_for_rejections(), timeout=3)
        assert all(
            item.error_code is EnrollmentErrorCode.PROBE_FAILED
            for item in rejected
        )
        assert service._probe_instances_in_use == {id(shared)}

        shared.release.set()
        completed = [
            await _wait_terminal(service, job.job_id)
            for job in jobs
        ]
        assert sum(
            item.state is EnrollmentJobState.SUCCEEDED
            for item in completed
        ) == 1
        assert service._probe_instances_in_use == set()
        await service.shutdown()

    asyncio.run(scenario())


def test_injected_capacity_gate_is_shared_instead_of_creating_a_private_gate(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        shared_gate = asyncio.Semaphore(1)
        await shared_gate.acquire()
        probe = _TwoRoundProbe()
        service, _store, codec = _service(
            tmp_path,
            probe,
            max_concurrency=5,
            capacity_gate=shared_gate,
        )
        bundle = _make_bundle(tmp_path, codec, name="shared-capacity")
        submitted = await service.submit(ACCOUNT_ONE, bundle)
        await asyncio.sleep(0)
        queued = await service.get_status(submitted.job_id)
        assert queued.state is EnrollmentJobState.QUEUED
        assert probe.contexts == []

        shared_gate.release()
        completed = await _wait_terminal(service, submitted.job_id)
        assert completed.state is EnrollmentJobState.SUCCEEDED
        assert len(probe.contexts) == 1
        assert service.max_concurrency == 5
        await service.shutdown()

    asyncio.run(scenario())
