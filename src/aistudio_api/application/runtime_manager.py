"""Own account-scoped clients and their per-runtime proxy forwarders.

``RuntimePool`` deliberately owns scheduling, not construction.  This module
bridges the active generation metadata in ``AccountStore`` to independent
``AIStudioClient`` instances and keeps every auxiliary proxy alive for exactly
as long as its client slot.

Resolved proxy URLs are transient values: the manager neither writes them to
disk nor includes them in public representations or error messages.
"""

from __future__ import annotations

import asyncio
import ipaddress
import inspect
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Protocol, TypeAlias, TypeVar, cast
from urllib.parse import urlsplit

from aistudio_api.application.profile_probe import (
    DEFAULT_PROFILE_PROBE_MAX_TOKENS,
    DEFAULT_PROFILE_PROBE_MODEL,
    PROFILE_READINESS_PROMPT,
)
from aistudio_api.application.runtime_pool import (
    RuntimePool,
    RuntimeSlot,
    RuntimeState,
)
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.browser.proxy_forwarder import (
    AuthenticatedProxyForwarder,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioContent,
    AistudioPart,
)


ClientT = TypeVar("ClientT")
ProxyResolverResult: TypeAlias = str | None | Awaitable[str | None]
ProxyResolver: TypeAlias = Callable[[str], ProxyResolverResult]


class RuntimeManagerError(RuntimeError):
    """Base class for sanitized runtime construction/lifecycle errors."""


class RuntimeManagerClosed(RuntimeManagerError):
    """Raised when new runtimes are requested after shutdown."""


class RuntimeUnavailable(RuntimeManagerError):
    """An account does not currently expose a usable active generation."""


class RuntimeNotReady(RuntimeManagerError):
    """A constructed runtime failed its readiness probe."""


class RuntimeResourceCloseError(RuntimeManagerError):
    """At least one owned resource could not be closed cleanly."""


@dataclass(frozen=True, slots=True)
class RuntimeSpec:
    """Non-secret generation inputs supplied to a client factory.

    Filesystem and proxy fields are hidden from ``repr`` so an incidental log
    cannot disclose local profile layout or a resolver's transient endpoint.
    """

    account_id: str
    generation: str
    auth_path: Path = field(repr=False)
    profile_path: Path = field(repr=False)
    fingerprint_key: str | None = field(default=None, repr=False)
    proxy_ref: str | None = field(default=None, repr=False)
    proxy_url: str | None = field(default=None, repr=False)


class Forwarder(Protocol):
    """Narrow surface required from an authenticated-proxy forwarder."""

    @property
    def browser_proxy_url(self) -> str: ...

    def start(self) -> object | Awaitable[object]: ...

    def close(self) -> object | Awaitable[object]: ...


ClientFactoryResult: TypeAlias = ClientT | Awaitable[ClientT]
ClientFactory: TypeAlias = Callable[[RuntimeSpec], ClientFactoryResult[ClientT]]
ReadinessResult: TypeAlias = bool | None | Awaitable[bool | None]
ReadinessProbe: TypeAlias = Callable[[ClientT, RuntimeSpec], ReadinessResult]
ForwarderFactoryResult: TypeAlias = Forwarder | Awaitable[Forwarder]
ForwarderFactory: TypeAlias = Callable[[str], ForwarderFactoryResult]


@dataclass(slots=True)
class _OwnedRuntime(Generic[ClientT]):
    client: ClientT
    forwarder: Forwarder | None = None


async def _await_if_needed(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _default_client_factory(spec: RuntimeSpec) -> AIStudioClient:
    # BrowserSession derives ``profile/`` from the generation auth path.  Refuse
    # inconsistent metadata before a browser process is created.
    expected_profile = spec.auth_path.parent / "profile"
    if spec.profile_path.resolve() != expected_profile.resolve():
        raise RuntimeUnavailable("active generation paths are inconsistent")
    return AIStudioClient(
        auth_file=str(spec.auth_path),
        stable_fingerprint_key=spec.fingerprint_key,
        proxy_url=spec.proxy_url,
    )


def _proxy_requires_forwarder(proxy_url: str) -> bool:
    """Validate a resolved proxy and decide whether to hide its credentials.

    Only the exact schemes understood by the browser/forwarder boundary are
    accepted.  In particular, ``socks`` and ``socks5h`` are not treated as
    aliases for ``socks5`` because their DNS and authentication semantics are
    ambiguous across browser backends.
    """

    if any(
        character.isspace()
        or ord(character) < 0x20
        or ord(character) == 0x7F
        for character in proxy_url
    ):
        raise RuntimeUnavailable("proxy resolver returned an invalid endpoint")
    try:
        parsed = urlsplit(proxy_url)
        hostname = parsed.hostname
        # Accessing ``port`` also rejects malformed bracket/port syntax.
        port = parsed.port
    except (TypeError, ValueError, UnicodeError):
        raise RuntimeUnavailable(
            "proxy resolver returned an invalid endpoint"
        ) from None

    scheme = parsed.scheme.lower()
    if scheme in {"socks", "socks5h"}:
        raise RuntimeUnavailable(
            "proxy resolver returned an unsupported SOCKS endpoint"
        )
    if (
        scheme not in {"http", "https", "socks5"}
        or not parsed.netloc
        or not hostname
        or port == 0
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeUnavailable("proxy resolver returned an invalid endpoint")

    has_credentials = parsed.username is not None or parsed.password is not None
    if scheme == "https" and has_credentials:
        # The loopback forwarder intentionally does not implement TLS to an
        # HTTPS proxy.  Passing this URL through would expose credentials to the
        # browser backend, so reject it before client construction.
        raise RuntimeUnavailable("authenticated HTTPS proxy is not supported")
    return has_credentials and scheme in {"http", "socks5"}


def _validate_browser_proxy_url(proxy_url: object) -> str:
    """Accept only a credential-free HTTP listener on the local machine."""

    if not isinstance(proxy_url, str) or any(
        character.isspace()
        or ord(character) < 0x20
        or ord(character) == 0x7F
        for character in proxy_url
    ):
        raise RuntimeUnavailable(
            "proxy forwarder returned an invalid local endpoint"
        )
    try:
        parsed = urlsplit(proxy_url)
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError, UnicodeError):
        raise RuntimeUnavailable(
            "proxy forwarder returned an invalid local endpoint"
        ) from None
    if (
        parsed.scheme.lower() != "http"
        or not parsed.netloc
        or not hostname
        or port is None
        or not 1 <= port <= 65535
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or "%" in hostname
    ):
        raise RuntimeUnavailable(
            "proxy forwarder returned an invalid local endpoint"
        )
    if hostname.lower() != "localhost":
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            raise RuntimeUnavailable(
                "proxy forwarder returned an invalid local endpoint"
            ) from None
        if not address.is_loopback:
            raise RuntimeUnavailable(
                "proxy forwarder returned an invalid local endpoint"
            )
    return proxy_url


class RuntimeManager(Generic[ClientT]):
    """Construct, admit, and close independent active-generation runtimes."""

    def __init__(
        self,
        account_store: AccountStore,
        *,
        proxy_resolver: ProxyResolver | None = None,
        client_factory: ClientFactory[ClientT] | None = None,
        readiness_probe: ReadinessProbe[ClientT] | None = None,
        forwarder_factory: ForwarderFactory = AuthenticatedProxyForwarder,
    ) -> None:
        self._store = account_store
        self._proxy_resolver = proxy_resolver
        self._client_factory = client_factory or cast(
            ClientFactory[ClientT], _default_client_factory
        )
        self._readiness_probe = readiness_probe
        self._forwarder_factory = forwarder_factory
        self._owned: dict[tuple[str, str], _OwnedRuntime[ClientT]] = {}
        # One opaque active-generation marker per account survives removal of
        # its failed slot.  No failure reason, path, proxy, or credential is
        # retained here.
        self._unavailable_generations: dict[str, str] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._closed = False
        self._pool: RuntimePool[ClientT] = RuntimePool(
            shutdown_hook=self._close_slot
        )

    @property
    def pool(self) -> RuntimePool[ClientT]:
        return self._pool

    @property
    def owned_count(self) -> int:
        return len(self._owned)

    @property
    def is_closed(self) -> bool:
        return self._closed

    def is_generation_unavailable(
        self,
        account_id: str,
        generation: str,
    ) -> bool:
        """Report a known-unavailable active generation without exposing why."""

        if not account_id or not generation:
            return False
        try:
            active_generation = self._read_active_generation(account_id)
        except Exception:
            return False
        if active_generation != generation:
            return False

        try:
            slot = self._pool.get_slot(account_id, generation)
        except Exception:
            slot = None
        if slot is not None:
            if slot.state is RuntimeState.FAILED:
                self._unavailable_generations[account_id] = generation
                return True
            if slot.state is RuntimeState.HEALTHY:
                self._clear_generation_unavailable(account_id, generation)
                return False
        return self._unavailable_generations.get(account_id) == generation

    async def __aenter__(self) -> RuntimeManager[ClientT]:
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        await self.shutdown()
        return False

    async def start(self, target: int) -> tuple[RuntimeSlot[ClientT], ...]:
        """Load up to ``target`` usable active generations.

        Unavailable metadata and per-account construction/probe failures are
        isolated: the manager cleans that account's resources and continues
        through the inventory until the requested healthy capacity is reached.
        Temporarily cooling runtimes do not satisfy ready capacity.  When a
        different cold account is available, an idle cooling slot is retired
        before its replacement browser is constructed so the configured
        runtime/license ceiling is not exceeded by cooldown replenishment.  A
        superseded healthy runtime remains a fallback until its replacement
        passes the real probe; admission then atomically drains the old
        generation.
        """

        if target < 0:
            raise ValueError("target must be non-negative")

        async with self._lifecycle_lock:
            self._ensure_open()
            retired_keys = await self._retire_idle_failed_slots()
            retired_keys.update(await self._retire_idle_draining_slots())
            accounts = tuple(self._store.list_accounts())
            for account in accounts:
                account_id = getattr(account, "id", None)
                if not isinstance(account_id, str) or not account_id:
                    continue
                try:
                    self._read_active_generation(account_id)
                except Exception:
                    # Inventory errors remain isolated per account and are
                    # retried by the next supervisor cycle.
                    continue
            if target == 0:
                await self._prune_generations_best_effort(
                    account.id
                    for account in accounts
                    if isinstance(getattr(account, "id", None), str)
                )
                return ()

            loaded: list[RuntimeSlot[ClientT]] = []
            attempted_accounts: set[str] = set()

            # Reconcile active pointers before considering target capacity.
            # Otherwise a full pool would permanently mask a newly activated
            # generation for an already-owned account.
            for account in accounts:
                account_id = getattr(account, "id", None)
                if not isinstance(account_id, str) or not account_id:
                    continue
                if account_id in attempted_accounts:
                    continue
                if not any(
                    owned_account == account_id
                    for owned_account, _ in self._owned
                ):
                    continue
                attempted_accounts.add(account_id)

                try:
                    active_generation = self._read_active_generation(account_id)
                    if not active_generation:
                        continue
                    if (account_id, active_generation) in retired_keys:
                        continue
                    if (account_id, active_generation) in self._owned:
                        continue

                    slot = await self._build_active_slot(account_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Batch startup must keep searching for another usable
                    # account.  Individual errors are intentionally not logged:
                    # resolver/client exceptions can contain credentials.
                    continue
                if slot is None:
                    continue

                loaded.append(slot)

            # Successful replacements leave busy old generations draining and
            # retire idle ones without waiting.  A later cycle reaps any old
            # generation whose request was still in flight here.
            await self._retire_idle_draining_slots()

            ready_owned = self._ready_owned_count()
            if ready_owned >= target:
                await self._prune_generations_best_effort(
                    account.id
                    for account in accounts
                    if isinstance(getattr(account, "id", None), str)
                )
                return tuple(loaded)

            # Fill missing capacity from accounts not already reconciled.  The
            # exact generation retired at the start of this cycle is skipped so
            # one bad active profile cannot spin in a tight probe loop.
            for account in accounts:
                if ready_owned >= target:
                    break
                account_id = getattr(account, "id", None)
                if not isinstance(account_id, str) or not account_id:
                    continue
                if account_id in attempted_accounts:
                    continue
                attempted_accounts.add(account_id)

                try:
                    active_generation = self._read_active_generation(account_id)
                    if not active_generation:
                        continue
                    if (account_id, active_generation) in retired_keys:
                        continue
                    if (account_id, active_generation) in self._owned:
                        continue
                    if any(
                        owned_account == account_id
                        for owned_account, _ in self._owned
                    ):
                        continue

                    # A short cooldown may have expired while inventory was
                    # inspected.  Re-check before retiring or constructing any
                    # browser so recovered capacity cannot cause an overshoot.
                    ready_owned = self._ready_owned_count()
                    if ready_owned >= target:
                        break

                    has_room = await self._make_room_for_cold_candidate(
                        target=target,
                        retired_keys=retired_keys,
                        attempted_accounts=attempted_accounts,
                    )
                    if not has_room:
                        break

                    slot = await self._build_active_slot(account_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Resolver/client exceptions may contain credentials.
                    continue
                if slot is None:
                    continue

                loaded.append(slot)
                ready_owned = self._ready_owned_count()

            await self._retire_idle_draining_slots()
            await self._prune_generations_best_effort(
                account.id
                for account in accounts
                if isinstance(getattr(account, "id", None), str)
            )
            return tuple(loaded)

    async def _retire_idle_failed_slots(self) -> set[tuple[str, str]]:
        """Retire failed runtimes without waiting for in-flight requests.

        ``RuntimePool.retire_slot`` owns the exactly-once shutdown claim.  A
        resource close error is already sanitized by this manager; suppressing
        it here lets the supervisor replenish serving capacity while both the
        client and forwarder have still been attempted.  Cancellation remains
        observable after the pool finishes its protected cleanup.
        """

        retired: set[tuple[str, str]] = set()
        for key in tuple(self._owned):
            try:
                slot = self._pool.get_slot(*key)
            except Exception:
                # Preserve ownership when pool state is unexpectedly missing;
                # silently dropping it here could leak its external resources.
                continue
            if slot.state is not RuntimeState.FAILED:
                continue
            # Persist the availability fact before the pool removes the slot.
            # Busy failures are marked now but are still retired only after the
            # request releases its lease.
            self._mark_generation_unavailable_if_active(*key)
            if slot.busy:
                continue

            retired.add(key)
            try:
                await self._pool.retire_slot(*key, timeout=0)
            except asyncio.CancelledError:
                raise
            except Exception:
                # No exception details are logged or propagated: close hooks
                # can contain upstream proxy credentials in their root cause.
                continue
        return retired

    async def _retire_idle_draining_slots(self) -> set[tuple[str, str]]:
        """Reap already-draining slots without waiting for active leases."""

        retired: set[tuple[str, str]] = set()
        for key in tuple(self._owned):
            try:
                slot = self._pool.get_slot(*key)
            except Exception:
                continue
            if slot.state is not RuntimeState.DRAINING or slot.busy:
                continue

            retired.add(key)
            try:
                await self._pool.retire_slot(*key, timeout=0)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The pool claims exactly-once cleanup before invoking the
                # hook.  Never disclose its root cause or block admission.
                continue
        return retired

    async def _make_room_for_cold_candidate(
        self,
        *,
        target: int,
        retired_keys: set[tuple[str, str]],
        attempted_accounts: set[str],
    ) -> bool:
        """Retire one idle active cooling slot before opening a cold runtime.

        Callers invoke this only after identifying a different unowned account
        with an active generation.  A busy cooling slot is left untouched and
        blocks cold construction until a later supervisor cycle.  Close errors
        also fail closed because the browser/license may not have been released.
        """

        if self._pool.size < target:
            return True

        now = time.monotonic()
        cooling_slots: list[RuntimeSlot[ClientT]] = []
        active_generations: dict[str, str | None] = {}
        for account_id, generation in tuple(self._owned):
            if account_id not in active_generations:
                try:
                    active_generations[account_id] = (
                        self._read_active_generation(account_id)
                    )
                except Exception:
                    active_generations[account_id] = None
            if active_generations[account_id] != generation:
                continue
            try:
                slot = self._pool.get_slot(account_id, generation)
            except Exception:
                continue
            if (
                slot.state is RuntimeState.HEALTHY
                and slot.available_at > now
            ):
                cooling_slots.append(slot)

        if not cooling_slots:
            return self._ready_owned_count() < target

        slot = next((item for item in cooling_slots if not item.busy), None)
        if slot is None:
            return False
        if slot.available_at <= time.monotonic():
            return False

        # Record the skip before cleanup: the pool may have claimed/removing the
        # slot even when a sanitized resource-close error is reported.
        retired_keys.add(slot.key)
        attempted_accounts.add(slot.account_id)
        try:
            await self._pool.retire_slot(*slot.key, timeout=0)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

        self._clear_generation_unavailable(*slot.key)
        return self._pool.size < target

    def _ready_owned_count(self) -> int:
        """Count ready slots that still match the store active pointer.

        Cooling slots and older healthy zero-gap fallbacks do not satisfy the
        target, so the supervisor can replenish actual admission capacity.
        """

        count = 0
        now = time.monotonic()
        active_generations: dict[str, str | None] = {}
        for account_id, generation in self._owned:
            if account_id not in active_generations:
                try:
                    active_generations[account_id] = (
                        self._read_active_generation(account_id)
                    )
                except Exception:
                    active_generations[account_id] = None
            if active_generations[account_id] != generation:
                continue
            try:
                slot = self._pool.get_slot(account_id, generation)
            except Exception:
                continue
            if slot.state is RuntimeState.HEALTHY:
                self._clear_generation_unavailable(account_id, generation)
                if slot.available_at <= now:
                    count += 1
        return count

    async def load_active(self, account_id: str) -> RuntimeSlot[ClientT] | None:
        """Load one account's active generation, surfacing sanitized failures."""

        if not account_id:
            raise ValueError("account_id must not be empty")
        async with self._lifecycle_lock:
            self._ensure_open()
            slot = await self._build_active_slot(account_id)
            await self._retire_idle_draining_slots()
            await self._prune_generations_best_effort((account_id,))
            return slot

    async def retire(
        self,
        account_id: str,
        generation: str,
        *,
        timeout: float | None = None,
    ) -> RuntimeSlot[ClientT]:
        """Drain one slot and close its client followed by its forwarder."""

        async with self._lifecycle_lock:
            self._ensure_open()
            current = self._pool.get_slot(account_id, generation)
            was_failed = current.state is RuntimeState.FAILED
            if was_failed:
                self._mark_generation_unavailable_if_active(
                    account_id,
                    generation,
                )
            slot = await self._pool.retire_slot(
                account_id,
                generation,
                timeout=timeout,
            )
            if not was_failed:
                self._clear_generation_unavailable(account_id, generation)
            await self._prune_generations_best_effort((account_id,))
            return slot

    async def shutdown(self, *, timeout: float | None = None) -> None:
        """Drain the pool and close all per-slot resources exactly once."""

        async with self._lifecycle_lock:
            if self._closed:
                return
            try:
                await self._pool.shutdown(timeout=timeout)
            finally:
                self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeManagerClosed("runtime manager is closed")

    def _read_active_generation(self, account_id: str) -> str | None:
        state = self._store.get_generation_state(account_id)
        generation = (
            state.active_generation_id
            if state is not None
            else None
        )
        self._synchronize_unavailable_generation(account_id, generation)
        return generation

    def _synchronize_unavailable_generation(
        self,
        account_id: str,
        active_generation: str | None,
    ) -> None:
        marked = self._unavailable_generations.get(account_id)
        if marked is not None and marked != active_generation:
            self._unavailable_generations.pop(account_id, None)

    def _mark_generation_unavailable_if_active(
        self,
        account_id: str,
        generation: str,
    ) -> None:
        try:
            active_generation = self._read_active_generation(account_id)
        except Exception:
            return
        if active_generation == generation:
            self._unavailable_generations[account_id] = generation

    def _clear_generation_unavailable(
        self,
        account_id: str,
        generation: str,
    ) -> None:
        if self._unavailable_generations.get(account_id) == generation:
            self._unavailable_generations.pop(account_id, None)

    async def _prune_generations_best_effort(
        self,
        account_ids: Iterable[str],
    ) -> None:
        """Reclaim verified orphan profiles without risking live runtimes.

        ``AccountStore.prune_generations`` is deliberately an explicit API:
        the store cannot know which generations are still serving or draining.
        This manager is the authoritative single-process owner in the deployed
        topology, so it supplies every currently owned generation as a
        protection set.  The store adds active/previous/candidate pointers and
        enforces a revision CAS under its cross-process lock.

        Cleanup is maintenance, never an availability gate.  A concurrent
        enrollment, malformed orphan, filesystem error, or stale revision is
        therefore ignored and retried by a later supervisor cycle.  Directory
        removal runs in a worker thread so a large Chromium profile cannot
        block ASGI request processing.
        """

        prune = getattr(self._store, "prune_generations", None)
        if not callable(prune):
            return

        seen: set[str] = set()
        for account_id in account_ids:
            if not isinstance(account_id, str) or not account_id:
                continue
            if account_id in seen:
                continue
            seen.add(account_id)
            try:
                state = self._store.get_generation_state(account_id)
                revision = getattr(state, "activation_revision", None)
                if (
                    state is None
                    or isinstance(revision, bool)
                    or not isinstance(revision, int)
                    or revision < 0
                ):
                    continue
                protected = tuple(
                    generation
                    for owned_account, generation in self._owned
                    if owned_account == account_id
                )
                await asyncio.to_thread(
                    prune,
                    account_id,
                    protected_generation_ids=protected,
                    expected_revision=revision,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # Paths, proxy metadata, and low-level errors are intentionally
                # not logged or propagated from best-effort maintenance.
                continue

    async def _build_active_slot(
        self,
        account_id: str,
    ) -> RuntimeSlot[ClientT] | None:
        generation = self._read_active_generation(account_id)
        if not generation:
            return None

        key = (account_id, generation)
        existing = self._owned.get(key)
        if existing is not None:
            slot = self._pool.get_slot(account_id, generation)
            if slot.state is RuntimeState.FAILED:
                self._mark_generation_unavailable_if_active(*key)
            elif slot.state is RuntimeState.HEALTHY:
                self._clear_generation_unavailable(*key)
            return slot
        replacing_account = any(
            owned_account == account_id
            for owned_account, _ in self._owned
        )

        try:
            meta = self._store.get_generation(account_id, generation)
            meta_is_valid = bool(
                meta is not None
                and meta.account_id == account_id
                and meta.generation_id == generation
            )
        except Exception:
            self._mark_generation_unavailable_if_active(*key)
            raise RuntimeUnavailable(
                "active generation metadata is unavailable"
            ) from None
        if not meta_is_valid or meta is None:
            self._mark_generation_unavailable_if_active(*key)
            return None

        try:
            auth_path = self._store.get_generation_auth_path(
                account_id,
                generation,
                require_exists=True,
            )
            profile_path = self._store.get_generation_profile_path(
                account_id,
                generation,
            )
            paths_are_ready = bool(
                auth_path is not None
                and profile_path is not None
                and Path(auth_path).is_file()
                and Path(profile_path).is_dir()
            )
        except Exception:
            self._mark_generation_unavailable_if_active(*key)
            raise RuntimeUnavailable(
                "active generation paths are unavailable"
            ) from None
        if not paths_are_ready or auth_path is None or profile_path is None:
            self._mark_generation_unavailable_if_active(*key)
            return None

        forwarder: Forwarder | None = None
        client: ClientT | None = None
        candidate_verified = False
        try:
            browser_proxy_url, forwarder = await self._resolve_proxy(meta.proxy_ref)
            spec = RuntimeSpec(
                account_id=account_id,
                generation=generation,
                auth_path=Path(auth_path),
                profile_path=Path(profile_path),
                fingerprint_key=meta.fingerprint_key,
                proxy_ref=meta.proxy_ref,
                proxy_url=browser_proxy_url,
            )
            client = await _await_if_needed(self._client_factory(spec))
            if client is None:
                raise RuntimeUnavailable("client factory returned no runtime")

            await self._probe(client, spec)
            if not self._is_still_active(account_id, generation):
                raise RuntimeUnavailable("active generation changed during startup")

            slot = RuntimeSlot(
                account_id=account_id,
                generation=generation,
                client=client,
            )
            candidate_verified = True
            self._owned[key] = _OwnedRuntime(client=client, forwarder=forwarder)
            try:
                if replacing_account:
                    await self._pool.replace_account_slot(slot)
                else:
                    await self._pool.add_slot(slot)
            except BaseException:
                self._owned.pop(key, None)
                raise
            self._clear_generation_unavailable(*key)
            return slot
        except asyncio.CancelledError:
            await self._close_pair(client, forwarder)
            raise
        except RuntimeManagerError:
            if not candidate_verified:
                self._mark_generation_unavailable_if_active(*key)
            await self._close_pair(client, forwarder)
            raise
        except Exception:
            if not candidate_verified:
                self._mark_generation_unavailable_if_active(*key)
            await self._close_pair(client, forwarder)
            raise RuntimeUnavailable("active runtime construction failed") from None

    async def _resolve_proxy(
        self,
        proxy_ref: str | None,
    ) -> tuple[str | None, Forwarder | None]:
        if proxy_ref is None:
            return None, None
        if self._proxy_resolver is None:
            raise RuntimeUnavailable("active generation proxy is unavailable")

        try:
            resolved = await _await_if_needed(self._proxy_resolver(proxy_ref))
        except asyncio.CancelledError:
            raise
        except Exception:
            raise RuntimeUnavailable("active generation proxy is unavailable") from None
        if not isinstance(resolved, str) or not resolved.strip():
            raise RuntimeUnavailable("active generation proxy is unavailable")
        proxy_url = resolved.strip()

        if not _proxy_requires_forwarder(proxy_url):
            return proxy_url, None

        forwarder: Forwarder | None = None
        try:
            forwarder = await _await_if_needed(self._forwarder_factory(proxy_url))
            if forwarder is None:
                raise RuntimeUnavailable("proxy forwarder could not be created")
            await _await_if_needed(forwarder.start())
            browser_proxy_url = _validate_browser_proxy_url(
                forwarder.browser_proxy_url
            )
            return browser_proxy_url, forwarder
        except asyncio.CancelledError:
            if forwarder is not None:
                await self._close_pair(None, forwarder)
            raise
        except RuntimeManagerError:
            if forwarder is not None:
                await self._close_pair(None, forwarder)
            raise
        except Exception:
            if forwarder is not None:
                await self._close_pair(None, forwarder)
            raise RuntimeUnavailable("proxy forwarder could not be started") from None

    async def _probe(self, client: ClientT, spec: RuntimeSpec) -> None:
        try:
            if self._readiness_probe is None:
                warmup = getattr(client, "warmup", None)
                generate_content = getattr(client, "generate_content", None)
                if warmup is None or generate_content is None:
                    raise RuntimeNotReady("runtime has no readiness operation")
                await _await_if_needed(warmup())
                output = await _await_if_needed(
                    generate_content(
                        model=DEFAULT_PROFILE_PROBE_MODEL,
                        capture_prompt=PROFILE_READINESS_PROMPT,
                        contents=[
                            AistudioContent(
                                role="user",
                                parts=[AistudioPart(text=PROFILE_READINESS_PROMPT)],
                            )
                        ],
                        temperature=0.0,
                        max_tokens=DEFAULT_PROFILE_PROBE_MAX_TOKENS,
                    )
                )
                text = getattr(output, "text", None)
                result = isinstance(text, str) and bool(text.strip())
            else:
                result = await _await_if_needed(
                    self._readiness_probe(client, spec)
                )
        except asyncio.CancelledError:
            raise
        except RuntimeManagerError:
            raise
        except Exception:
            raise RuntimeNotReady("runtime readiness probe failed") from None
        if result is False:
            raise RuntimeNotReady("runtime readiness probe failed")

    def _is_still_active(self, account_id: str, generation: str) -> bool:
        return self._read_active_generation(account_id) == generation

    async def _close_slot(self, slot: RuntimeSlot[ClientT]) -> None:
        owned = self._owned.pop(slot.key, None)
        if owned is None:
            await self._close_pair(slot.client, None)
            return
        await self._close_pair(owned.client, owned.forwarder)

    async def _close_pair(
        self,
        client: ClientT | None,
        forwarder: Forwarder | None,
    ) -> None:
        errors: list[BaseException] = []
        if client is not None:
            try:
                await self._close_object(client)
            except BaseException as exc:
                errors.append(exc)
        if forwarder is not None:
            try:
                await self._close_object(forwarder)
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise RuntimeResourceCloseError("runtime resource close failed") from None

    @staticmethod
    async def _close_object(resource: object) -> None:
        close = getattr(resource, "close", None)
        if close is None:
            close = getattr(resource, "aclose", None)
        if close is None:
            return
        await _await_if_needed(close())


__all__ = [
    "ClientFactory",
    "ProxyResolver",
    "ReadinessProbe",
    "RuntimeManager",
    "RuntimeManagerClosed",
    "RuntimeManagerError",
    "RuntimeNotReady",
    "RuntimeResourceCloseError",
    "RuntimeSpec",
    "RuntimeUnavailable",
]
