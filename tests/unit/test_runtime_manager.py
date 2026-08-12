import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from aistudio_api.application.runtime_manager import (
    RuntimeManager,
    RuntimeSpec,
    RuntimeUnavailable,
)
from aistudio_api.application.runtime_pool import RuntimePoolError, RuntimeState
from aistudio_api.application.profile_probe import (
    DEFAULT_PROFILE_PROBE_MAX_TOKENS,
    DEFAULT_PROFILE_PROBE_MODEL,
    PROFILE_READINESS_PROMPT,
)
from aistudio_api.infrastructure.account.account_store import GenerationMeta


@dataclass
class _FakeGeneration:
    account_id: str
    generation: str
    auth_path: Path
    profile_path: Path
    fingerprint_key: str
    proxy_ref: str | None


class _FakeAccountStore:
    def __init__(self, generations: list[_FakeGeneration]) -> None:
        self.generations = {item.account_id: item for item in generations}
        self.accounts = [SimpleNamespace(id=item.account_id) for item in generations]
        self.inactive_accounts: list[str] = []
        self.generation_reads: list[tuple[str, str]] = []
        self.revisions = {item.account_id: 0 for item in generations}
        self.prune_calls: list[tuple[str, frozenset[str], int]] = []

    def add_inactive(self, account_id: str) -> None:
        self.inactive_accounts.append(account_id)
        self.accounts.insert(0, SimpleNamespace(id=account_id))

    def activate(self, generation: _FakeGeneration) -> None:
        if generation.account_id not in {
            account.id for account in self.accounts
        }:
            self.accounts.append(SimpleNamespace(id=generation.account_id))
        self.generations[generation.account_id] = generation
        self.revisions[generation.account_id] = (
            self.revisions.get(generation.account_id, 0) + 1
        )

    def list_accounts(self):
        return list(self.accounts)

    def get_generation_state(self, account_id: str):
        item = self.generations.get(account_id)
        return SimpleNamespace(
            active_generation_id=item.generation if item is not None else None,
            activation_revision=self.revisions.get(account_id, 0),
        )

    def prune_generations(
        self,
        account_id: str,
        *,
        protected_generation_ids,
        expected_revision: int,
    ):
        protected = frozenset(protected_generation_ids)
        self.prune_calls.append((account_id, protected, expected_revision))
        return ()

    def get_generation(self, account_id: str, generation: str):
        self.generation_reads.append((account_id, generation))
        item = self.generations.get(account_id)
        if item is None or item.generation != generation:
            return None
        return GenerationMeta(
            generation_id=item.generation,
            account_id=item.account_id,
            created_at="2026-08-10T00:00:00+00:00",
            fingerprint_key=item.fingerprint_key,
            proxy_ref=item.proxy_ref,
            producer="unit-fake",
        )

    def get_generation_auth_path(
        self,
        account_id: str,
        generation: str,
        *,
        require_exists: bool = False,
    ):
        item = self.generations.get(account_id)
        if item is None or item.generation != generation:
            return None
        if require_exists and not item.auth_path.is_file():
            return None
        return item.auth_path

    def get_generation_profile_path(self, account_id: str, generation: str):
        item = self.generations.get(account_id)
        if item is None or item.generation != generation:
            return None
        return item.profile_path


class _FakeForwarder:
    def __init__(self, identity: int, events: list[str]) -> None:
        self.identity = identity
        self.events = events
        self.started = False
        self.closed = False
        self.close_calls = 0
        self._browser_proxy_url = f"http://127.0.0.1:{30000 + identity}"

    @property
    def browser_proxy_url(self) -> str:
        assert self.started
        return self._browser_proxy_url

    async def start(self):
        self.started = True
        self.events.append(f"forwarder-start:{self.identity}")
        return self

    async def close(self):
        self.close_calls += 1
        self.closed = True
        self.events.append(f"forwarder-close:{self.identity}")


class _FakeForwarderFactory:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.instances: list[_FakeForwarder] = []
        self.upstreams: list[str] = []

    def __call__(self, upstream_url: str):
        identity = len(self.instances)
        forwarder = _FakeForwarder(identity, self.events)
        self.instances.append(forwarder)
        self.upstreams.append(upstream_url)
        return forwarder


class _FakeClient:
    def __init__(
        self,
        identity: int,
        spec: RuntimeSpec,
        events: list[str],
        *,
        fail_close: bool = False,
        probe_text: str = "OK",
    ) -> None:
        self.identity = identity
        self.spec = spec
        self.events = events
        self.fail_close = fail_close
        self.probe_text = probe_text
        self.closed = False
        self.close_calls = 0
        self.warmup_calls = 0
        self.generate_calls: list[dict] = []

    async def warmup(self):
        self.warmup_calls += 1

    async def generate_content(self, **kwargs):
        self.generate_calls.append(kwargs)
        return SimpleNamespace(text=self.probe_text)

    async def close(self):
        self.close_calls += 1
        self.closed = True
        self.events.append(f"client-close:{self.identity}")
        if self.fail_close:
            raise RuntimeError("fake close failure")


class _FakeClientFactory:
    def __init__(
        self,
        events: list[str],
        *,
        fail_close_for: set[int] | None = None,
        probe_text: str = "OK",
    ):
        self.events = events
        self.fail_close_for = fail_close_for or set()
        self.probe_text = probe_text
        self.clients: list[_FakeClient] = []
        self.specs: list[RuntimeSpec] = []

    def __call__(self, spec: RuntimeSpec):
        identity = len(self.clients)
        client = _FakeClient(
            identity,
            spec,
            self.events,
            fail_close=identity in self.fail_close_for,
            probe_text=self.probe_text,
        )
        self.clients.append(client)
        self.specs.append(spec)
        return client


def _generation(
    tmp_path: Path,
    index: int,
    *,
    proxy_ref: str | None = None,
    account_id: str | None = None,
    generation: str | None = None,
) -> _FakeGeneration:
    resolved_account_id = account_id or f"account-{index}"
    resolved_generation = generation or f"generation-{index}"
    generation_dir = tmp_path / resolved_account_id / resolved_generation
    profile_path = generation_dir / "profile"
    profile_path.mkdir(parents=True)
    auth_path = generation_dir / "auth.json"
    auth_path.write_text("{}", encoding="utf-8")
    return _FakeGeneration(
        account_id=resolved_account_id,
        generation=resolved_generation,
        auth_path=auth_path,
        profile_path=profile_path,
        fingerprint_key=f"fingerprint-{index}",
        proxy_ref=proxy_ref,
    )


def test_start_owns_ten_distinct_clients_and_authenticated_proxy_forwarders(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        generations = [
            _generation(tmp_path, index, proxy_ref=f"proxy-ref-{index}")
            for index in range(10)
        ]
        store = _FakeAccountStore(generations)
        forwarders = _FakeForwarderFactory(events)
        clients = _FakeClientFactory(events)
        resolved_refs: list[str] = []

        async def resolve(proxy_ref: str) -> str:
            resolved_refs.append(proxy_ref)
            index = proxy_ref.rsplit("-", 1)[1]
            return f"http://user-{index}:password-{index}@proxy.test:8080"

        probed: list[tuple[_FakeClient, RuntimeSpec]] = []

        async def probe(client: _FakeClient, spec: RuntimeSpec) -> bool:
            probed.append((client, spec))
            return True

        manager = RuntimeManager(
            store,
            proxy_resolver=resolve,
            client_factory=clients,
            readiness_probe=probe,
            forwarder_factory=forwarders,
        )

        loaded = await manager.start(10)

        assert len(loaded) == 10
        assert manager.pool.size == 10
        assert manager.owned_count == 10
        assert len({id(client) for client in clients.clients}) == 10
        assert len({id(item) for item in forwarders.instances}) == 10
        assert resolved_refs == [f"proxy-ref-{index}" for index in range(10)]
        assert len(probed) == 10

        for index, spec in enumerate(clients.specs):
            generation = generations[index]
            assert spec.account_id == generation.account_id
            assert spec.generation == generation.generation
            assert spec.auth_path == generation.auth_path
            assert spec.profile_path == generation.profile_path
            assert spec.fingerprint_key == generation.fingerprint_key
            assert spec.proxy_ref == generation.proxy_ref
            assert spec.proxy_url == forwarders.instances[index].browser_proxy_url
            assert manager.pool.get_slot(
                generation.account_id,
                generation.generation,
            ).client is clients.clients[index]

        await manager.shutdown()

        assert manager.is_closed
        assert manager.owned_count == 0
        assert all(client.closed for client in clients.clients)
        assert all(item.closed for item in forwarders.instances)
        for index in range(10):
            assert events.index(f"client-close:{index}") < events.index(
                f"forwarder-close:{index}"
            )

    asyncio.run(scenario())


def test_start_skips_inactive_metadata_and_cleans_failed_probe_before_fallback(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        failed = _generation(tmp_path, 1, proxy_ref="proxy-ref-failed")
        healthy = _generation(tmp_path, 2, proxy_ref="proxy-ref-healthy")
        store = _FakeAccountStore([failed, healthy])
        store.add_inactive("inactive-account")
        forwarders = _FakeForwarderFactory(events)
        clients = _FakeClientFactory(events)

        def resolve(proxy_ref: str) -> str:
            return f"http://user:password@{proxy_ref}.test:8080"

        async def probe(client: _FakeClient, spec: RuntimeSpec) -> bool:
            return spec.account_id == healthy.account_id

        manager = RuntimeManager(
            store,
            proxy_resolver=resolve,
            client_factory=clients,
            readiness_probe=probe,
            forwarder_factory=forwarders,
        )

        loaded = await manager.start(1)

        assert len(loaded) == 1
        assert loaded[0].account_id == healthy.account_id
        assert len(clients.clients) == 2
        assert clients.clients[0].closed
        assert forwarders.instances[0].closed
        assert events.index("client-close:0") < events.index("forwarder-close:0")
        assert not clients.clients[1].closed
        assert not forwarders.instances[1].closed
        assert (healthy.account_id, healthy.generation) in store.generation_reads
        assert manager.is_generation_unavailable(
            failed.account_id,
            failed.generation,
        )

        await manager.shutdown()

    asyncio.run(scenario())


def test_unresolved_or_incomplete_active_generation_never_creates_a_client(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        missing_auth = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        missing_auth.auth_path.unlink()
        store = _FakeAccountStore([missing_auth])
        clients = _FakeClientFactory(events)
        forwarders = _FakeForwarderFactory(events)
        resolver_calls: list[str] = []

        def resolve(proxy_ref: str) -> str:
            resolver_calls.append(proxy_ref)
            return "http://user:password@proxy.test:8080"

        manager = RuntimeManager(
            store,
            proxy_resolver=resolve,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=forwarders,
        )

        assert not manager.is_generation_unavailable(
            missing_auth.account_id,
            missing_auth.generation,
        )
        assert await manager.start(1) == ()
        assert manager.is_generation_unavailable(
            missing_auth.account_id,
            missing_auth.generation,
        )
        assert manager.pool.size == 0
        assert clients.clients == []
        assert forwarders.instances == []
        assert resolver_calls == []
        await manager.shutdown()

    asyncio.run(scenario())


def test_active_pointer_change_clears_old_unavailable_marker(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "pointer-marker-account"
        unavailable = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        unavailable.auth_path.unlink()
        replacement = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        store = _FakeAccountStore([unavailable])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert await manager.start(1) == ()
        assert manager.is_generation_unavailable(
            account_id,
            unavailable.generation,
        )

        store.activate(replacement)
        assert not manager.is_generation_unavailable(
            account_id,
            unavailable.generation,
        )
        assert not manager.is_generation_unavailable(
            account_id,
            replacement.generation,
        )

        loaded = await manager.start(1)
        assert [slot.generation for slot in loaded] == [replacement.generation]
        assert not manager.is_generation_unavailable(
            account_id,
            replacement.generation,
        )
        await manager.shutdown()

    asyncio.run(scenario())


def test_shutdown_attempts_forwarder_close_after_client_close_exception(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        store = _FakeAccountStore([generation])
        clients = _FakeClientFactory(events, fail_close_for={0})
        forwarders = _FakeForwarderFactory(events)

        manager = RuntimeManager(
            store,
            proxy_resolver=lambda _ref: "http://user:password@proxy.test:8080",
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=forwarders,
        )
        assert len(await manager.start(1)) == 1

        with pytest.raises(RuntimePoolError, match="shutdown hook"):
            await manager.shutdown()

        assert manager.is_closed
        assert manager.owned_count == 0
        assert clients.clients[0].close_calls == 1
        assert forwarders.instances[0].close_calls == 1
        assert events.index("client-close:0") < events.index("forwarder-close:0")

        # Both manager and pool shutdown are idempotent after the reported error.
        await manager.shutdown()
        assert clients.clients[0].close_calls == 1
        assert forwarders.instances[0].close_calls == 1

    asyncio.run(scenario())


def test_default_readiness_runs_real_low_token_generation_before_admission(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0)
        clients = _FakeClientFactory(events, probe_text="OK")
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            client_factory=clients,
        )

        loaded = await manager.start(1)

        assert len(loaded) == 1
        client = clients.clients[0]
        assert client.warmup_calls == 1
        assert len(client.generate_calls) == 1
        call = client.generate_calls[0]
        assert call["model"] == DEFAULT_PROFILE_PROBE_MODEL
        assert call["capture_prompt"] == PROFILE_READINESS_PROMPT
        assert call["temperature"] == 0.0
        assert call["max_tokens"] == DEFAULT_PROFILE_PROBE_MAX_TOKENS
        assert len(call["contents"]) == 1
        assert call["contents"][0].role == "user"
        assert call["contents"][0].parts[0].text == PROFILE_READINESS_PROMPT

        await manager.shutdown()

    asyncio.run(scenario())


def test_default_readiness_rejects_empty_generation_and_cleans_resources(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        clients = _FakeClientFactory(events, probe_text="  ")
        forwarders = _FakeForwarderFactory(events)
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            proxy_resolver=lambda _ref: "http://user:password@proxy.test:8080",
            client_factory=clients,
            forwarder_factory=forwarders,
        )

        assert await manager.start(1) == ()
        assert manager.pool.size == 0
        assert clients.clients[0].warmup_calls == 1
        assert len(clients.clients[0].generate_calls) == 1
        assert clients.clients[0].closed
        assert forwarders.instances[0].closed
        assert events.index("client-close:0") < events.index("forwarder-close:0")
        await manager.shutdown()

    asyncio.run(scenario())


def test_authenticated_socks5_proxy_uses_credential_free_loopback(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        clients = _FakeClientFactory(events)
        forwarders = _FakeForwarderFactory(events)
        proxy_url = "socks5://socks-user:socks-password@proxy.test:1080"
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            proxy_resolver=lambda _ref: proxy_url,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=forwarders,
        )

        slot = await manager.load_active(generation.account_id)

        assert slot is not None
        assert manager.pool.size == 1
        assert forwarders.upstreams == [proxy_url]
        assert len(forwarders.instances) == 1
        assert forwarders.instances[0].started
        assert clients.specs[0].proxy_url == forwarders.instances[0].browser_proxy_url
        exposed = repr(manager) + repr(clients.specs[0])
        assert "socks-user" not in exposed
        assert "socks-password" not in exposed
        assert "proxy.test" not in exposed

        await manager.shutdown()
        await manager.shutdown()
        assert clients.clients[0].close_calls == 1
        assert forwarders.instances[0].close_calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://proxy.test:8080",
        "https://proxy.test:8443",
        "socks5://proxy.test:1080",
    ],
)
def test_uncredentialed_supported_proxy_is_passed_directly(tmp_path, proxy_url):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        clients = _FakeClientFactory(events)
        forwarders = _FakeForwarderFactory(events)
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            proxy_resolver=lambda _ref: proxy_url,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=forwarders,
        )

        assert await manager.load_active(generation.account_id) is not None
        assert clients.specs[0].proxy_url == proxy_url
        assert forwarders.instances == []
        await manager.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "proxy_url",
    [
        "socks://proxy.test:1080",
        "socks://alias-user:alias-password@proxy.test:1080",
        "socks5h://proxy.test:1080",
        "socks5h://alias-user:alias-password@proxy.test:1080",
    ],
)
def test_ambiguous_socks_aliases_fail_closed_before_client_creation(
    tmp_path,
    proxy_url,
):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        clients = _FakeClientFactory(events)
        forwarders = _FakeForwarderFactory(events)
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            proxy_resolver=lambda _ref: proxy_url,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=forwarders,
        )

        with pytest.raises(RuntimeUnavailable, match="SOCKS") as caught:
            await manager.load_active(generation.account_id)
        message = str(caught.value)
        assert "alias-user" not in message
        assert "alias-password" not in message
        assert "proxy.test" not in message
        assert manager.pool.size == 0
        assert clients.clients == []
        assert forwarders.instances == []
        await manager.shutdown()

    asyncio.run(scenario())


def test_authenticated_https_proxy_fails_closed_without_secret_disclosure(
    tmp_path,
    caplog,
):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        clients = _FakeClientFactory(events)
        forwarders = _FakeForwarderFactory(events)
        proxy_url = "https://https-user:https-password@private-proxy.test:8443"
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            proxy_resolver=lambda _ref: proxy_url,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=forwarders,
        )

        with pytest.raises(RuntimeUnavailable, match="HTTPS") as caught:
            await manager.load_active(generation.account_id)
        exposed = str(caught.value) + repr(manager) + caplog.text
        assert "https-user" not in exposed
        assert "https-password" not in exposed
        assert "private-proxy" not in exposed
        assert clients.clients == []
        assert forwarders.instances == []
        await manager.shutdown()

    asyncio.run(scenario())


def test_failed_socks5_forwarder_start_is_sanitized_and_closed_once(
    tmp_path,
    caplog,
):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        clients = _FakeClientFactory(events)
        forwarder = _FakeForwarder(0, events)
        secret_marker = "must-not-leak-forwarder-start-secret"
        upstreams: list[str] = []

        async def fail_start():
            forwarder.started = True
            events.append("forwarder-start:0")
            raise RuntimeError(secret_marker)

        forwarder.start = fail_start  # type: ignore[method-assign]

        def create_forwarder(upstream_url: str):
            upstreams.append(upstream_url)
            return forwarder

        proxy_url = "socks5://start-user:start-password@proxy.test:1080"
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            proxy_resolver=lambda _ref: proxy_url,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=create_forwarder,
        )

        with pytest.raises(
            RuntimeUnavailable,
            match="could not be started",
        ) as caught:
            await manager.load_active(generation.account_id)
        exposed = str(caught.value) + repr(manager) + caplog.text
        assert secret_marker not in exposed
        assert "start-user" not in exposed
        assert "start-password" not in exposed
        assert "proxy.test" not in exposed
        assert upstreams == [proxy_url]
        assert clients.clients == []
        assert forwarder.close_calls == 1

        await manager.shutdown()
        await manager.shutdown()
        assert forwarder.close_calls == 1

    asyncio.run(scenario())


def test_forwarder_must_return_credential_free_loopback_and_closes_once(
    tmp_path,
    caplog,
):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        clients = _FakeClientFactory(events)
        forwarder = _FakeForwarder(0, events)
        forwarder._browser_proxy_url = (
            "http://loop-user:loop-password@non-loopback.invalid:30000"
        )
        upstream_url = "socks5://up-user:up-password@proxy.test:1080"
        manager = RuntimeManager(
            _FakeAccountStore([generation]),
            proxy_resolver=lambda _ref: upstream_url,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=lambda _url: forwarder,
        )

        with pytest.raises(
            RuntimeUnavailable,
            match="invalid local endpoint",
        ) as caught:
            await manager.load_active(generation.account_id)
        exposed = str(caught.value) + repr(manager) + caplog.text
        for secret in (
            "loop-user",
            "loop-password",
            "non-loopback",
            "up-user",
            "up-password",
            "proxy.test",
        ):
            assert secret not in exposed
        assert clients.clients == []
        assert forwarder.started
        assert forwarder.close_calls == 1

        await manager.shutdown()
        await manager.shutdown()
        assert forwarder.close_calls == 1

    asyncio.run(scenario())


def test_start_retires_idle_failed_slot_and_uses_next_account_this_cycle(
    tmp_path,
):
    async def scenario() -> None:
        events: list[str] = []
        first = _generation(tmp_path, 0)
        second = _generation(tmp_path, 1)
        store = _FakeAccountStore([first, second])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        initial = await manager.start(1)
        assert [slot.key for slot in initial] == [
            (first.account_id, first.generation)
        ]
        await manager.pool.mark_failed(first.account_id, first.generation)

        replacement = await manager.start(1)

        assert [slot.key for slot in replacement] == [
            (second.account_id, second.generation)
        ]
        assert manager.pool.size == 1
        assert manager.owned_count == 1
        assert clients.clients[0].close_calls == 1
        assert clients.clients[0].closed
        assert clients.clients[1].close_calls == 0
        # The just-retired active generation was not re-probed this cycle.
        assert store.generation_reads.count(
            (first.account_id, first.generation)
        ) == 1

        await manager.shutdown()
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 1

    asyncio.run(scenario())


def test_just_retired_generation_can_be_reprobed_on_next_start_cycle(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        generation = _generation(tmp_path, 0)
        store = _FakeAccountStore([generation])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        await manager.pool.mark_failed(
            generation.account_id,
            generation.generation,
        )

        assert await manager.start(1) == ()
        assert manager.pool.size == 0
        assert manager.owned_count == 0
        assert manager.is_generation_unavailable(
            generation.account_id,
            generation.generation,
        )
        assert len(clients.clients) == 1
        assert clients.clients[0].close_calls == 1

        reprobed = await manager.start(1)
        assert len(reprobed) == 1
        assert reprobed[0].key == (generation.account_id, generation.generation)
        assert not manager.is_generation_unavailable(
            generation.account_id,
            generation.generation,
        )
        assert len(clients.clients) == 2
        assert store.generation_reads.count(
            (generation.account_id, generation.generation)
        ) == 2

        await manager.shutdown()

    asyncio.run(scenario())


def test_start_does_not_wait_for_busy_failed_slot_and_defers_its_retirement(
    tmp_path,
):
    async def scenario() -> None:
        events: list[str] = []
        first = _generation(tmp_path, 0)
        second = _generation(tmp_path, 1)
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            _FakeAccountStore([first, second]),
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        lease = await manager.pool.acquire(
            timeout=0,
            account_id=first.account_id,
            generation=first.generation,
        )
        await manager.pool.mark_failed(first.account_id, first.generation)

        replacement = await asyncio.wait_for(manager.start(1), timeout=0.2)

        assert [slot.key for slot in replacement] == [
            (second.account_id, second.generation)
        ]
        assert manager.pool.size == 2
        assert manager.owned_count == 2
        assert clients.clients[0].close_calls == 0
        assert manager.is_generation_unavailable(
            first.account_id,
            first.generation,
        )

        await lease.release()
        assert clients.clients[0].close_calls == 0

        # The next supervisor cycle observes the now-idle failed slot and
        # retires it without disturbing the healthy replacement.
        assert await manager.start(1) == ()
        assert manager.pool.size == 1
        assert manager.owned_count == 1
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 0

        await manager.shutdown()
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 1

    asyncio.run(scenario())


def test_start_keeps_cooling_slot_when_no_spare_account_exists(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        first = _generation(tmp_path, 0)
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            _FakeAccountStore([first]),
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        await manager.pool.cooldown(first.account_id, first.generation, 60)
        slot = manager.pool.get_slot(first.account_id, first.generation)
        assert slot.state is RuntimeState.HEALTHY
        assert slot.available_at > 0
        assert manager.pool.ready_count == 0

        assert await manager.start(1) == ()
        assert len(clients.clients) == 1
        assert clients.clients[0].close_calls == 0
        assert manager.pool.size == 1
        assert manager.owned_count == 1

        await manager.shutdown()

    asyncio.run(scenario())


def test_start_replaces_idle_cooling_slot_without_exceeding_target_one(
    tmp_path,
):
    async def scenario() -> None:
        events: list[str] = []
        first = _generation(tmp_path, 0)
        spare = _generation(tmp_path, 1)
        store = _FakeAccountStore([first, spare])
        clients = _FakeClientFactory(events)
        live_client_peaks: list[int] = []

        def tracked_factory(spec: RuntimeSpec):
            client = clients(spec)
            live_client_peaks.append(
                sum(not item.closed for item in clients.clients)
            )
            return client

        manager = RuntimeManager(
            store,
            client_factory=tracked_factory,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        await manager.pool.cooldown(first.account_id, first.generation, 60)

        replacement = await manager.start(1)

        assert [slot.key for slot in replacement] == [
            (spare.account_id, spare.generation)
        ]
        assert manager.pool.size == 1
        assert manager.pool.ready_count == 1
        assert manager.owned_count == 1
        assert max(live_client_peaks) == 1
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 0
        assert store.generation_reads.count(
            (first.account_id, first.generation)
        ) == 1
        assert not manager.is_generation_unavailable(
            first.account_id,
            first.generation,
        )
        await manager.shutdown()

    asyncio.run(scenario())


def test_start_replenishes_two_cooling_slots_at_target_ten_without_peak(
    tmp_path,
):
    async def scenario() -> None:
        events: list[str] = []
        generations = [_generation(tmp_path, index) for index in range(12)]
        clients = _FakeClientFactory(events)
        live_client_peaks: list[int] = []

        def tracked_factory(spec: RuntimeSpec):
            client = clients(spec)
            live_client_peaks.append(
                sum(not item.closed for item in clients.clients)
            )
            return client

        manager = RuntimeManager(
            _FakeAccountStore(generations),
            client_factory=tracked_factory,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(10)) == 10
        for generation in generations[:2]:
            await manager.pool.cooldown(
                generation.account_id,
                generation.generation,
                60,
            )
        assert manager.pool.ready_count == 8

        replacements = await manager.start(10)

        assert [slot.key for slot in replacements] == [
            (item.account_id, item.generation) for item in generations[10:]
        ]
        assert manager.pool.size == 10
        assert manager.pool.ready_count == 10
        assert manager.owned_count == 10
        assert max(live_client_peaks) == 10
        assert all(client.closed for client in clients.clients[:2])
        await manager.shutdown()

    asyncio.run(scenario())


def test_start_defers_busy_cooling_replacement_until_next_cycle(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        first = _generation(tmp_path, 0)
        spare = _generation(tmp_path, 1)
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            _FakeAccountStore([first, spare]),
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        lease = await manager.pool.acquire(timeout=0)
        await manager.pool.cooldown(first.account_id, first.generation, 60)

        assert await manager.start(1) == ()
        assert manager.pool.size == 1
        assert manager.owned_count == 1
        assert len(clients.clients) == 1
        assert clients.clients[0].close_calls == 0

        await lease.release()
        replacement = await manager.start(1)
        assert [slot.key for slot in replacement] == [
            (spare.account_id, spare.generation)
        ]
        assert manager.pool.size == 1
        assert manager.pool.ready_count == 1
        assert clients.clients[0].close_calls == 1
        await manager.shutdown()

    asyncio.run(scenario())


def test_failed_cold_probe_allows_other_candidate_on_next_cycle(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        first = _generation(tmp_path, 0)
        failed_spare = _generation(tmp_path, 1)
        healthy_spare = _generation(tmp_path, 2)
        store = _FakeAccountStore([first, failed_spare])
        clients = _FakeClientFactory(events)

        async def probe(_client: _FakeClient, spec: RuntimeSpec) -> bool:
            return spec.account_id != failed_spare.account_id

        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=probe,
        )

        assert len(await manager.start(1)) == 1
        await manager.pool.cooldown(first.account_id, first.generation, 60)

        assert await manager.start(1) == ()
        assert manager.pool.size == 0
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 1
        assert store.generation_reads.count(
            (first.account_id, first.generation)
        ) == 1
        assert not manager.is_generation_unavailable(
            first.account_id,
            first.generation,
        )

        store.generations.pop(first.account_id)
        store.activate(healthy_spare)
        replacement = await manager.start(1)

        assert [slot.key for slot in replacement] == [
            (healthy_spare.account_id, healthy_spare.generation)
        ]
        assert manager.pool.size == 1
        assert manager.pool.ready_count == 1
        assert clients.clients[-1].spec.account_id == healthy_spare.account_id
        await manager.shutdown()

    asyncio.run(scenario())


def test_failed_slot_close_error_is_sanitized_and_does_not_block_replacement(
    tmp_path,
    caplog,
):
    async def scenario() -> None:
        events: list[str] = []
        first = _generation(tmp_path, 0, proxy_ref="proxy-ref-0")
        second = _generation(tmp_path, 1, proxy_ref="proxy-ref-1")
        clients = _FakeClientFactory(events)
        forwarders = _FakeForwarderFactory(events)
        manager = RuntimeManager(
            _FakeAccountStore([first, second]),
            proxy_resolver=lambda _ref: (
                "http://user:password@proxy.test:8080"
            ),
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
            forwarder_factory=forwarders,
        )

        assert len(await manager.start(1)) == 1
        old_client = clients.clients[0]
        secret_marker = "must-not-leak-close-root-cause"

        async def close_with_secret() -> None:
            old_client.close_calls += 1
            old_client.closed = True
            events.append(f"client-close:{old_client.identity}")
            raise RuntimeError(secret_marker)

        old_client.close = close_with_secret  # type: ignore[method-assign]
        await manager.pool.mark_failed(first.account_id, first.generation)

        replacement = await manager.start(1)

        assert [slot.key for slot in replacement] == [
            (second.account_id, second.generation)
        ]
        assert old_client.close_calls == 1
        assert forwarders.instances[0].close_calls == 1
        assert events.index("client-close:0") < events.index("forwarder-close:0")
        assert secret_marker not in caplog.text
        assert manager.pool.size == 1
        assert manager.owned_count == 1

        await manager.shutdown()
        assert old_client.close_calls == 1
        assert forwarders.instances[0].close_calls == 1
        assert clients.clients[1].close_calls == 1
        assert forwarders.instances[1].close_calls == 1

    asyncio.run(scenario())


def test_start_hot_replaces_idle_superseded_generation(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "hot-account"
        first = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        second = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        store = _FakeAccountStore([first])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert [slot.key for slot in await manager.start(1)] == [
            (account_id, first.generation)
        ]
        store.activate(second)

        replacement = await manager.start(1)

        assert [slot.key for slot in replacement] == [
            (account_id, second.generation)
        ]
        assert manager.pool.size == 1
        assert manager.owned_count == 1
        assert manager.pool.get_slot(
            account_id,
            second.generation,
        ).state is RuntimeState.HEALTHY
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 0

        await manager.shutdown()
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 1

    asyncio.run(scenario())


def test_start_hot_replaces_busy_generation_without_waiting(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "busy-hot-account"
        first = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        second = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        store = _FakeAccountStore([first])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        old_lease = await manager.pool.acquire(
            timeout=0,
            account_id=account_id,
            generation=first.generation,
        )
        store.activate(second)

        replacement = await asyncio.wait_for(manager.start(1), timeout=0.2)

        assert [slot.key for slot in replacement] == [
            (account_id, second.generation)
        ]
        assert manager.pool.get_slot(
            account_id,
            first.generation,
        ).state is RuntimeState.DRAINING
        assert manager.pool.get_slot(
            account_id,
            second.generation,
        ).state is RuntimeState.HEALTHY
        assert clients.clients[0].close_calls == 0
        assert manager.pool.size == 2
        assert any(
            account == account_id
            and {first.generation, second.generation}.issubset(protected)
            for account, protected, _revision in store.prune_calls
        )

        new_lease = await manager.pool.acquire(timeout=0)
        assert new_lease.generation == second.generation
        await new_lease.release()
        await old_lease.release()

        assert await manager.start(1) == ()
        assert manager.pool.size == 1
        assert manager.owned_count == 1
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 0
        assert any(
            account == account_id
            and protected == frozenset({second.generation})
            for account, protected, _revision in store.prune_calls
        )

        await manager.shutdown()

    asyncio.run(scenario())


def test_superseded_cooling_generation_does_not_mask_active_replacement(
    tmp_path,
):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "cooling-hot-account"
        first = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        second = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        store = _FakeAccountStore([first])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        await manager.pool.cooldown(account_id, first.generation, 60)
        assert manager.pool.ready_count == 0
        store.activate(second)

        replacement = await manager.start(1)

        assert [slot.generation for slot in replacement] == [second.generation]
        assert manager.pool.size == 1
        assert manager.pool.ready_count == 1
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 0
        await manager.shutdown()

    asyncio.run(scenario())


def test_failed_replacement_probe_keeps_old_generation_serving(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "probe-fallback-account"
        first = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        second = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        store = _FakeAccountStore([first])
        clients = _FakeClientFactory(events)

        async def probe(_client: _FakeClient, spec: RuntimeSpec) -> bool:
            return spec.generation != second.generation

        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=probe,
        )

        assert len(await manager.start(1)) == 1
        store.activate(second)

        assert await manager.start(1) == ()
        assert len(clients.clients) == 2
        assert clients.clients[0].close_calls == 0
        assert clients.clients[1].close_calls == 1
        assert manager.pool.size == 1
        old_slot = manager.pool.get_slot(account_id, first.generation)
        assert old_slot.state is RuntimeState.HEALTHY
        assert manager.is_generation_unavailable(
            account_id,
            second.generation,
        )
        assert not manager.is_generation_unavailable(
            account_id,
            first.generation,
        )

        fallback_lease = await manager.pool.acquire(timeout=0)
        assert fallback_lease.generation == first.generation
        await fallback_lease.release()
        await manager.shutdown()

    asyncio.run(scenario())


def test_continuous_active_changes_drain_each_busy_predecessor(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "continuous-hot-account"
        first = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        second = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        third = _generation(
            tmp_path,
            2,
            account_id=account_id,
            generation="generation-c",
        )
        store = _FakeAccountStore([first])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        first_lease = await manager.pool.acquire(
            timeout=0,
            account_id=account_id,
            generation=first.generation,
        )

        store.activate(second)
        assert [slot.generation for slot in await manager.start(1)] == [
            second.generation
        ]
        second_lease = await manager.pool.acquire(
            timeout=0,
            account_id=account_id,
            generation=second.generation,
        )

        store.activate(third)
        assert [slot.generation for slot in await manager.start(1)] == [
            third.generation
        ]
        assert manager.pool.size == 3
        assert manager.pool.get_slot(
            account_id,
            first.generation,
        ).state is RuntimeState.DRAINING
        assert manager.pool.get_slot(
            account_id,
            second.generation,
        ).state is RuntimeState.DRAINING
        assert manager.pool.get_slot(
            account_id,
            third.generation,
        ).state is RuntimeState.HEALTHY

        await first_lease.release()
        await second_lease.release()
        assert await manager.start(1) == ()
        assert manager.pool.size == 1
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 1
        assert clients.clients[2].close_calls == 0

        await manager.shutdown()

    asyncio.run(scenario())


def test_cancelled_replacement_probe_closes_candidate_and_preserves_old(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "cancel-hot-account"
        first = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        second = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        store = _FakeAccountStore([first])
        clients = _FakeClientFactory(events)
        replacement_probe_started = asyncio.Event()
        keep_probe_running = asyncio.Event()

        async def probe(_client: _FakeClient, spec: RuntimeSpec) -> bool:
            if spec.generation == second.generation:
                replacement_probe_started.set()
                await keep_probe_running.wait()
            return True

        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=probe,
        )

        assert len(await manager.start(1)) == 1
        store.activate(second)
        replacement_task = asyncio.create_task(manager.start(1))
        await replacement_probe_started.wait()
        replacement_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await replacement_task

        assert manager.pool.size == 1
        assert manager.owned_count == 1
        assert manager.pool.get_slot(
            account_id,
            first.generation,
        ).state is RuntimeState.HEALTHY
        assert clients.clients[0].close_calls == 0
        assert clients.clients[1].close_calls == 1
        assert not manager.is_generation_unavailable(
            account_id,
            second.generation,
        )

        await manager.shutdown()
        assert clients.clients[0].close_calls == 1
        assert clients.clients[1].close_calls == 1

    asyncio.run(scenario())


def test_shutdown_racing_busy_hot_replacement_closes_each_runtime_once(tmp_path):
    async def scenario() -> None:
        events: list[str] = []
        account_id = "shutdown-hot-account"
        first = _generation(
            tmp_path,
            0,
            account_id=account_id,
            generation="generation-a",
        )
        second = _generation(
            tmp_path,
            1,
            account_id=account_id,
            generation="generation-b",
        )
        store = _FakeAccountStore([first])
        clients = _FakeClientFactory(events)
        manager = RuntimeManager(
            store,
            client_factory=clients,
            readiness_probe=lambda _client, _spec: True,
        )

        assert len(await manager.start(1)) == 1
        old_lease = await manager.pool.acquire(
            timeout=0,
            account_id=account_id,
            generation=first.generation,
        )
        store.activate(second)
        assert len(await manager.start(1)) == 1

        shutdown_task = asyncio.create_task(manager.shutdown())
        await asyncio.sleep(0)
        assert not shutdown_task.done()
        await old_lease.release()
        await asyncio.wait_for(shutdown_task, timeout=0.2)

        assert manager.is_closed
        assert manager.owned_count == 0
        assert [client.close_calls for client in clients.clients] == [1, 1]
        await manager.shutdown()
        assert [client.close_calls for client in clients.clients] == [1, 1]

    asyncio.run(scenario())
