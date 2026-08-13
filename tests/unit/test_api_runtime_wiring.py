import asyncio
import base64
from dataclasses import dataclass

import pytest
from fastapi import Depends, FastAPI, Response
from fastapi.testclient import TestClient

from aistudio_api.api import app as app_module
from aistudio_api.api.dependencies import get_client, require_api_key
from aistudio_api.api.request_runtime import RequestRuntimeMiddleware
from aistudio_api.api.routes_system import health, readiness
from aistudio_api.api.state import runtime_state
from aistudio_api.application.runtime_pool import RuntimePool, RuntimeSlot
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.profile_bundle import ProfileRuntimeDescriptor
from aistudio_api.config import (
    MAX_RUNTIME_TARGET,
    Settings,
    _load_identity_key,
    _load_management_key,
    _load_profile_bundle_key,
    _load_proxy_vault_key,
    settings,
)


@dataclass
class _PoolStatus:
    ready_count: int = 0
    size: int = 0
    in_flight: int = 0


class _BlockingManager:
    def __init__(self, *, admit_first: bool = False) -> None:
        self.pool = _PoolStatus()
        self.is_closed = False
        self.admit_first = admit_first
        self.started = asyncio.Event()
        self.release_start = asyncio.Event()
        self.start_calls: list[int] = []
        self.shutdown_calls: list[float | None] = []
        self.start_cancelled = False

    async def start(self, target: int):
        self.start_calls.append(target)
        if self.admit_first:
            self.pool.ready_count = 1
            self.pool.size = 1
        self.started.set()
        try:
            await self.release_start.wait()
        except asyncio.CancelledError:
            self.start_cancelled = True
            raise
        return ()

    async def shutdown(self, *, timeout: float | None = None) -> None:
        self.shutdown_calls.append(timeout)
        self.is_closed = True


class _ImmediateManager(_BlockingManager):
    async def start(self, target: int):
        self.start_calls.append(target)
        self.pool.ready_count = target
        self.pool.size = target
        self.started.set()
        return ()


class _EnrollmentStub:
    def __init__(self) -> None:
        self.is_closed = False
        self.shutdown_calls = 0

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.is_closed = True


def _resources(manager):
    return manager, None, object(), _EnrollmentStub(), None


def _set_runtime_settings(monkeypatch, *, target: int = 1) -> None:
    monkeypatch.setattr(settings, "runtime_target", target)
    monkeypatch.setattr(settings, "runtime_min_ready", 1)
    monkeypatch.setattr(settings, "runtime_shutdown_timeout", 0.25)


def test_lifespan_yields_before_slow_probe_and_shutdown_cancels_then_closes(
    monkeypatch,
):
    async def scenario() -> None:
        manager = _BlockingManager()
        _set_runtime_settings(monkeypatch, target=10)
        monkeypatch.setattr(
            app_module,
            "_build_runtime_resources",
            lambda: _resources(manager),
        )

        context = app_module.lifespan(FastAPI())
        await asyncio.wait_for(context.__aenter__(), timeout=0.1)
        await asyncio.wait_for(manager.started.wait(), timeout=0.1)

        assert runtime_state.runtime_manager is manager
        assert runtime_state.bootstrap_task is not None
        assert manager.start_calls == [10]
        assert runtime_state.client is None
        assert runtime_state.busy_lock is not None
        assert runtime_state.rotator is None

        await context.__aexit__(None, None, None)

        assert manager.start_cancelled
        assert manager.shutdown_calls == [0.25]
        assert runtime_state.runtime_manager is None
        assert runtime_state.enrollment_service is None
        assert runtime_state.profile_import_service is None
        assert runtime_state.bootstrap_task is None
        assert runtime_state.bootstrap_phase == "stopped"

    asyncio.run(scenario())


def test_first_admitted_slot_is_ready_while_remaining_probes_are_blocked(
    monkeypatch,
):
    async def scenario() -> None:
        manager = _BlockingManager(admit_first=True)
        _set_runtime_settings(monkeypatch, target=10)
        monkeypatch.setattr(
            app_module,
            "_build_runtime_resources",
            lambda: _resources(manager),
        )

        async with app_module.lifespan(FastAPI()):
            await asyncio.wait_for(manager.started.wait(), timeout=0.1)

            live = await health()
            response = Response()
            ready = await readiness(response)

            assert live.status == "ok"
            assert response.status_code == 200
            assert ready.status == "ready"
            assert ready.ready_runtimes == 1
            assert ready.managed_runtimes == 1
            assert ready.target_runtimes == 10
            assert manager.start_calls == [10]

    asyncio.run(scenario())


def test_zero_slot_readiness_is_503_but_liveness_stays_200(monkeypatch):
    async def scenario() -> None:
        manager = _BlockingManager()
        _set_runtime_settings(monkeypatch)
        monkeypatch.setattr(
            app_module,
            "_build_runtime_resources",
            lambda: _resources(manager),
        )

        async with app_module.lifespan(FastAPI()):
            await asyncio.wait_for(manager.started.wait(), timeout=0.1)
            live = await health()
            response = Response()
            ready = await readiness(response)

            assert live.model_dump() == {"status": "ok", "busy": False}
            assert response.status_code == 503
            assert ready.status == "not_ready"
            assert ready.ready_runtimes == 0
            assert ready.in_flight == 0

    asyncio.run(scenario())


def test_liveness_busy_matches_full_runtime_capacity():
    async def scenario() -> None:
        pool = RuntimePool(
            [RuntimeSlot("account", "generation", _ServingClient())]
        )
        lease = await pool.acquire(timeout=0)
        runtime_state.runtime_manager = _ServingManager(pool)
        try:
            live = await health()
            assert live.model_dump() == {"status": "ok", "busy": True}
        finally:
            runtime_state.runtime_manager = None
            await lease.release()
            await pool.shutdown()

    asyncio.run(scenario())


def test_consecutive_lifespans_never_reuse_a_closed_manager(monkeypatch):
    async def scenario() -> None:
        managers = [_ImmediateManager(), _ImmediateManager()]
        built: list[_ImmediateManager] = []
        _set_runtime_settings(monkeypatch)

        def build():
            manager = managers[len(built)]
            built.append(manager)
            return _resources(manager)

        monkeypatch.setattr(app_module, "_build_runtime_resources", build)

        async with app_module.lifespan(FastAPI()):
            assert runtime_state.runtime_manager is managers[0]
            await asyncio.wait_for(managers[0].started.wait(), timeout=0.1)
        assert managers[0].is_closed

        async with app_module.lifespan(FastAPI()):
            assert runtime_state.runtime_manager is managers[1]
            assert runtime_state.runtime_manager is not managers[0]
            await asyncio.wait_for(managers[1].started.wait(), timeout=0.1)
        assert managers[1].is_closed
        assert len(built) == 2

    asyncio.run(scenario())


def test_lifespan_shutdown_orders_import_enrollment_then_runtime(monkeypatch):
    async def scenario() -> None:
        events: list[str] = []

        class Manager(_BlockingManager):
            async def shutdown(self, *, timeout: float | None = None) -> None:
                events.append("runtime")
                await super().shutdown(timeout=timeout)

        class Service(_EnrollmentStub):
            def __init__(self, name: str) -> None:
                super().__init__()
                self.name = name

            async def shutdown(self) -> None:
                events.append(self.name)
                await super().shutdown()

        manager = Manager()
        enrollment = Service("enrollment")
        profile_import = Service("profile_import")
        _set_runtime_settings(monkeypatch)
        monkeypatch.setattr(
            app_module,
            "_build_runtime_resources",
            lambda: (manager, None, object(), enrollment, profile_import),
        )

        async with app_module.lifespan(FastAPI()):
            await asyncio.wait_for(manager.started.wait(), timeout=0.1)

        assert events == ["profile_import", "enrollment", "runtime"]
        assert profile_import.shutdown_calls == 1
        assert enrollment.shutdown_calls == 1
        assert runtime_state.profile_import_service is None

    asyncio.run(scenario())


def test_runtime_supervisor_keeps_reconciling_after_initial_readiness(
    monkeypatch,
):
    async def scenario() -> None:
        manager = _ImmediateManager()
        second_cycle = asyncio.Event()

        async def start(target: int):
            manager.start_calls.append(target)
            manager.pool.ready_count = target
            manager.pool.size = target
            manager.started.set()
            if len(manager.start_calls) >= 2:
                second_cycle.set()
            return ()

        manager.start = start  # type: ignore[method-assign]
        monkeypatch.setattr(app_module, "_RUNTIME_RETRY_SECONDS", 0.01)

        task = asyncio.create_task(app_module._runtime_supervisor(manager, 1))
        await asyncio.wait_for(second_cycle.wait(), timeout=0.2)
        assert not task.done()
        assert manager.start_calls[:2] == [1, 1]
        assert runtime_state.bootstrap_phase == "ready"

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        runtime_state.bootstrap_phase = "stopped"

    asyncio.run(scenario())


class _ServingClient:
    async def identity(self) -> str:
        return "managed"


class _ServingManager:
    def __init__(self, pool) -> None:
        self.pool = pool
        self.is_closed = False


def _runtime_test_app(pool: RuntimePool, *, protected: bool = False) -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(
        RequestRuntimeMiddleware,
        pool_provider=lambda: pool,
        acquire_timeout=0,
    )

    route_dependencies = [Depends(require_api_key)] if protected else None

    @test_app.get("/infer", dependencies=route_dependencies)
    async def infer(client=Depends(get_client)):
        return {"client": await client.identity()}

    return test_app


def test_dependency_uses_only_request_pool_and_releases_after_response():
    pool = RuntimePool(
        [RuntimeSlot("account", "generation", _ServingClient())]
    )
    manager = _ServingManager(pool)
    runtime_state.runtime_manager = manager
    try:
        with TestClient(_runtime_test_app(pool)) as client:
            response = client.get("/infer")
        assert response.status_code == 200
        assert response.json() == {"client": "managed"}
        assert pool.in_flight == 0
        assert runtime_state.client is None
    finally:
        runtime_state.runtime_manager = None
        asyncio.run(pool.shutdown())


def test_dependency_maps_zero_ready_to_503_and_saturation_to_429():
    empty_pool = RuntimePool()
    runtime_state.runtime_manager = _ServingManager(empty_pool)
    try:
        with TestClient(_runtime_test_app(empty_pool)) as client:
            response = client.get("/infer")
        assert response.status_code == 503
        assert response.json()["detail"]["type"] == "service_unavailable"
    finally:
        asyncio.run(empty_pool.shutdown())

    async def saturated_request() -> tuple[int, dict]:
        pool = RuntimePool(
            [RuntimeSlot("account", "generation", _ServingClient())]
        )
        lease = await pool.acquire(timeout=0)
        runtime_state.runtime_manager = _ServingManager(pool)
        try:
            with TestClient(_runtime_test_app(pool)) as client:
                response = client.get("/infer")
            return response.status_code, response.json()
        finally:
            await lease.release()
            await pool.shutdown()

    try:
        status_code, body = asyncio.run(saturated_request())
        assert status_code == 429
        assert body["detail"] == {
            "message": "Server is busy",
            "type": "rate_limit_exceeded",
        }
    finally:
        runtime_state.runtime_manager = None


def test_management_request_is_lazy_and_unauthorized_request_does_not_acquire(
    monkeypatch,
):
    pool = RuntimePool(
        [RuntimeSlot("account", "generation", _ServingClient())]
    )
    provider_calls = 0

    def provider():
        nonlocal provider_calls
        provider_calls += 1
        return pool

    test_app = FastAPI()
    test_app.add_middleware(
        RequestRuntimeMiddleware,
        pool_provider=provider,
        acquire_timeout=0,
    )

    @test_app.get("/management")
    async def management():
        return {"ok": True}

    @test_app.get("/protected", dependencies=[Depends(require_api_key)])
    async def protected(client=Depends(get_client)):
        return {"client": await client.identity()}

    monkeypatch.setattr(settings, "api_keys", frozenset({"expected-key"}))
    runtime_state.runtime_manager = _ServingManager(pool)
    try:
        with TestClient(test_app) as client:
            management_response = client.get("/management")
            unauthorized = client.get("/protected")

        assert management_response.status_code == 200
        assert unauthorized.status_code == 401
        assert provider_calls == 0
        assert pool.in_flight == 0
    finally:
        runtime_state.runtime_manager = None
        asyncio.run(pool.shutdown())


def test_runtime_resource_factory_wires_vault_resolver_only_when_key_exists(
    monkeypatch,
    tmp_path,
):
    class FakeStore:
        def __init__(self):
            self.accounts_dir = tmp_path / "accounts"
            self.accounts_dir.mkdir(exist_ok=True)

        def list_accounts(self):
            return []

    class FakeVault:
        def __init__(self, path, *, master_key):
            self.path = path
            self.master_key = master_key

        def resolve(self, proxy_ref):
            raise AssertionError("factory must not resolve a proxy eagerly")

    class FakeManager:
        def __init__(self, store, *, proxy_resolver):
            self.store = store
            self.proxy_resolver = proxy_resolver

    monkeypatch.setattr(app_module, "AccountStore", FakeStore)
    monkeypatch.setattr(app_module, "ProxyVault", FakeVault)
    monkeypatch.setattr(app_module, "RuntimeManager", FakeManager)
    monkeypatch.setattr(settings, "proxy_vault_path", "/safe/vault")

    key = b"k" * 32
    monkeypatch.setattr(settings, "proxy_vault_key", key)
    manager, vault, store, enrollment, profile_import = (
        app_module._build_runtime_resources()
    )
    assert vault is not None
    assert manager.proxy_resolver == vault.resolve
    assert vault.master_key == key
    assert manager.store is store
    assert enrollment._store is store
    assert profile_import is None

    monkeypatch.setattr(settings, "proxy_vault_key", None)
    manager, vault, store, enrollment, profile_import = (
        app_module._build_runtime_resources()
    )
    assert vault is None
    assert manager.proxy_resolver is None
    assert manager.store is store
    assert enrollment._store is store
    assert profile_import is None


def test_management_enrollment_requires_shared_identity_key(monkeypatch):
    monkeypatch.setattr(settings, "management_key", "m" * 40)
    monkeypatch.setattr(settings, "identity_key", None)

    with pytest.raises(
        RuntimeError,
        match="managed enrollment requires an account identity key",
    ):
        app_module._build_runtime_resources()


def test_profile_import_and_enrollment_share_management_capacity_gate(
    monkeypatch,
    tmp_path,
):
    store = AccountStore(tmp_path / "accounts")
    monkeypatch.setattr(app_module, "AccountStore", lambda: store)
    monkeypatch.setattr(settings, "management_key", None)
    monkeypatch.setattr(settings, "identity_key", None)
    monkeypatch.setattr(settings, "proxy_vault_key", None)
    monkeypatch.setattr(settings, "profile_bundle_key", b"b" * 32)
    monkeypatch.setattr(settings, "profile_bundle_max_bytes", 1024 * 1024)
    monkeypatch.setattr(settings, "enrollment_concurrency", 1)
    monkeypatch.setattr(
        app_module,
        "current_cloak_runtime_descriptor",
        lambda: ProfileRuntimeDescriptor(
            "linux-amd64",
            "146.0.7680.177.5",
            "0.5.6",
        ),
    )

    manager, vault, built_store, enrollment, profile_import = (
        app_module._build_runtime_resources()
    )

    assert manager is not None
    assert vault is None
    assert built_store is store
    assert profile_import is not None
    assert enrollment._semaphore is profile_import._capacity_gate


def test_profile_import_is_disabled_for_non_chromium_runtime(
    monkeypatch,
    tmp_path,
):
    store = AccountStore(tmp_path / "accounts")
    monkeypatch.setattr(app_module, "AccountStore", lambda: store)
    monkeypatch.setattr(settings, "management_key", None)
    monkeypatch.setattr(settings, "identity_key", None)
    monkeypatch.setattr(settings, "proxy_vault_key", None)
    monkeypatch.setattr(settings, "profile_bundle_key", b"b" * 32)
    monkeypatch.setattr(settings, "browser_engine", "camoufox")
    monkeypatch.setattr(
        app_module,
        "current_cloak_runtime_descriptor",
        lambda: (_ for _ in ()).throw(
            AssertionError("unsupported engine must not inspect CloakBrowser")
        ),
    )

    _manager, _vault, _store, _enrollment, profile_import = (
        app_module._build_runtime_resources()
    )

    assert profile_import is None


def test_runtime_configuration_is_strict_and_vault_key_is_hidden(monkeypatch):
    monkeypatch.delenv("AISTUDIO_PROXY_VAULT_KEY", raising=False)
    assert _load_proxy_vault_key() is None

    key = b"s" * 32
    encoded = base64.b64encode(key).decode("ascii")
    monkeypatch.setenv("AISTUDIO_PROXY_VAULT_KEY", encoded)
    assert _load_proxy_vault_key() == key

    configured = Settings(
        runtime_target=2,
        runtime_min_ready=1,
        proxy_vault_key=key,
    )
    assert encoded not in repr(configured)
    assert repr(key) not in repr(configured)
    assert "proxy_vault_key" not in repr(configured)

    monkeypatch.setenv("AISTUDIO_PROFILE_BUNDLE_KEY", encoded)
    assert _load_profile_bundle_key() == key
    bundled = Settings(profile_bundle_key=key)
    assert encoded not in repr(bundled)
    assert repr(key) not in repr(bundled)
    assert "profile_bundle_key=" not in repr(bundled)

    monkeypatch.setenv("AISTUDIO_IDENTITY_KEY", encoded)
    assert _load_identity_key() == key
    identified = Settings(identity_key=key)
    assert encoded not in repr(identified)
    assert repr(key) not in repr(identified)
    assert "identity_key=" not in repr(identified)

    management_key = "s" * 40
    monkeypatch.setenv("AISTUDIO_MANAGEMENT_KEY", management_key)
    assert _load_management_key() == management_key
    managed = Settings(management_key=management_key)
    assert management_key not in repr(managed)
    assert "management_key" not in repr(managed)

    monkeypatch.setenv("AISTUDIO_MANAGEMENT_KEY", "too-short")
    with pytest.raises(ValueError) as management_error:
        _load_management_key()
    assert "too-short" not in str(management_error.value)
    monkeypatch.delenv("AISTUDIO_MANAGEMENT_KEY")

    monkeypatch.setenv("AISTUDIO_PROXY_VAULT_KEY", "not-base64")
    with pytest.raises(ValueError) as exc:
        _load_proxy_vault_key()
    assert "not-base64" not in str(exc.value)

    monkeypatch.setenv("AISTUDIO_IDENTITY_KEY", "not-base64")
    with pytest.raises(ValueError) as identity_error:
        _load_identity_key()
    assert "not-base64" not in str(identity_error.value)

    monkeypatch.setenv("AISTUDIO_PROFILE_BUNDLE_KEY", "not-base64")
    with pytest.raises(ValueError) as bundle_error:
        _load_profile_bundle_key()
    assert "not-base64" not in str(bundle_error.value)
    monkeypatch.delenv("AISTUDIO_PROFILE_BUNDLE_KEY")

    monkeypatch.setenv("AISTUDIO_RUNTIME_TARGET", "0")
    with pytest.raises(ValueError, match=f"between 1 and {MAX_RUNTIME_TARGET}"):
        Settings()


def test_runtime_min_ready_cannot_exceed_target():
    with pytest.raises(ValueError, match="must not exceed"):
        Settings(runtime_target=1, runtime_min_ready=2)


def test_runtime_target_accepts_the_whole_supported_range(monkeypatch):
    """Raising the pool beyond ten must not need another code change."""

    for target in ("1", "20", str(MAX_RUNTIME_TARGET)):
        monkeypatch.setenv("AISTUDIO_RUNTIME_TARGET", target)
        monkeypatch.setenv("AISTUDIO_RUNTIME_MIN_READY", "1")
        assert Settings().runtime_target == int(target)

    monkeypatch.setenv("AISTUDIO_RUNTIME_TARGET", str(MAX_RUNTIME_TARGET + 1))
    with pytest.raises(ValueError, match=f"between 1 and {MAX_RUNTIME_TARGET}"):
        Settings()
