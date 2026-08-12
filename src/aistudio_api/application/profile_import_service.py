"""Coordinate encrypted persistent-profile imports without exposing secrets.

The import service is deliberately separate from credential-based enrollment.
It accepts an already-stopped, encrypted Linux CloakBrowser profile bundle,
authenticates and extracts it into an isolated directory, atomically installs
the verified tree into a new candidate generation, and only then performs the
same fresh-runtime readiness probe used by normal enrollment.

The caller transfers ownership of a newly accepted ``bundle_path`` to this
service.  The path is never retained in a public job record and the file is
removed before a terminal job state becomes observable.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import os
import secrets
import shutil
import stat
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeAlias

from aistudio_api.application.enrollment_service import (
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_MAX_HISTORY,
    MAX_ENROLLMENT_CONCURRENCY,
    EnrollmentConflict,
    EnrollmentErrorDetailCode,
    EnrollmentErrorCode,
    EnrollmentJobNotFound,
    EnrollmentJobState,
    EnrollmentJobView,
    EnrollmentResult,
    EnrollmentServiceClosed,
    InvalidEnrollmentRequest,
    _close_forwarder_cancellation_safe,
    _fingerprint_key,
    _proxy_ref,
    _requires_proxy_forwarder,
    _utc_now,
    _validate_browser_proxy_url,
    _validate_opaque_id,
)
from aistudio_api.application.profile_provisioner import (
    ProbeStatus,
    ProfileProbeContext,
    ProfileProjectAuthorizationRequired,
)
from aistudio_api.infrastructure.account.account_store import (
    AccountStore,
    GenerationConflictError,
    GenerationNotReadyError,
)
from aistudio_api.infrastructure.account.profile_bundle import (
    ExtractedProfileBundle,
    IncompatibleProfileBundle,
    InvalidProfileBundle,
    PROFILE_BUNDLE_SCHEMA,
    PROFILE_BUNDLE_BUILD_READINESS_PASSED,
    PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED,
    ProfileBundleCodec,
    ProfileRuntimeDescriptor,
)
from aistudio_api.infrastructure.account.proxy_vault import ProxyVault
from aistudio_api.infrastructure.browser.proxy_forwarder import (
    AuthenticatedProxyForwarder,
)


PROFILE_IMPORT_PRODUCER = "profile-bundle-import"

_TERMINAL_STATES: frozenset[EnrollmentJobState] = frozenset(
    {
        EnrollmentJobState.SUCCEEDED,
        EnrollmentJobState.FAILED,
        EnrollmentJobState.CANCELLED,
    }
)


class _Forwarder(Protocol):
    @property
    def browser_proxy_url(self) -> str: ...

    def start(self) -> object: ...

    def close(self) -> object: ...


ForwarderFactoryResult: TypeAlias = _Forwarder | Awaitable[_Forwarder]
ForwarderFactory: TypeAlias = Callable[[str], ForwarderFactoryResult]


class _Probe(Protocol):
    def __call__(self, context: ProfileProbeContext) -> Awaitable[object]: ...


ProbeFactory: TypeAlias = Callable[[], _Probe]


def _legacy_probe_factory(probe: _Probe) -> ProbeFactory:
    """Adapt the original probe-instance API without sharing diagnostics.

    Older callers supplied one callable probe instance.  A diagnostic-bearing
    probe cannot be shared by concurrent import jobs because its published
    failure/cleanup fields describe only its most recent invocation.  Preserve
    source compatibility by shallow-cloning those probes for every job; simple
    stateless/test callables may continue to be reused, while new production
    wiring should pass ``probe_factory`` explicitly.
    """

    has_call_diagnostics = any(
        hasattr(probe, attribute)
        for attribute in ("last_failure_code", "last_cleanup_succeeded")
    )
    if not has_call_diagnostics:
        return lambda: probe

    def create() -> _Probe:
        try:
            created = copy.copy(probe)
        except Exception:
            raise TypeError("diagnostic probe must support job-local cloning") from None
        if created is probe or not callable(created):
            raise TypeError("diagnostic probe must support job-local cloning")
        return created

    return create


def _safe_probe_error_detail(
    probe: _Probe | None,
) -> EnrollmentErrorDetailCode | None:
    """Return only the one authenticated, cleanup-complete probe diagnostic."""

    if probe is None:
        return None
    try:
        failure_code = getattr(probe, "last_failure_code")
        cleanup_succeeded = getattr(probe, "last_cleanup_succeeded")
    except Exception:
        return None
    if (
        type(failure_code) is str
        and failure_code
        == PROFILE_BUNDLE_BUILD_READINESS_RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        and cleanup_succeeded is True
    ):
        return (
            EnrollmentErrorDetailCode.RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
        )
    return None


@dataclass(slots=True)
class _ImportJobRecord:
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


@dataclass(frozen=True, slots=True)
class _PreparedCandidate:
    account_id: str
    generation_id: str
    candidate_revision: int
    profile_dir: Path = field(repr=False)
    auth_file: Path = field(repr=False)
    fingerprint_key: str = field(repr=False)
    source_readiness: str = field(repr=False)
    proxy_url: str | None = field(default=None, repr=False)


class _ImportFailure(RuntimeError):
    """Internal control flow carrying only a static public failure category."""

    def __init__(
        self,
        error_code: EnrollmentErrorCode,
        error_detail_code: EnrollmentErrorDetailCode | None = None,
    ) -> None:
        self.error_code = error_code
        self.error_detail_code = (
            error_detail_code
            if error_code is EnrollmentErrorCode.PROBE_FAILED
            and error_detail_code
            is EnrollmentErrorDetailCode.RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
            else None
        )
        super().__init__(error_code.value)


async def _run_blocking_cancellation_safe(
    function: Callable[..., Any],
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Let filesystem work finish before cancellation-driven cleanup starts."""

    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


def _validate_new_bundle_path(bundle_path: object) -> Path:
    """Accept ownership only for a concrete regular file, never a directory."""

    if not isinstance(bundle_path, Path):
        raise InvalidEnrollmentRequest("profile bundle path is invalid")
    try:
        info = bundle_path.lstat()
    except OSError:
        raise InvalidEnrollmentRequest("profile bundle path is invalid") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise InvalidEnrollmentRequest("profile bundle path is invalid")
    return bundle_path.absolute()


def _paths_match(first: Path, second: Path | None) -> bool:
    if second is None:
        return False
    try:
        return os.path.normcase(os.path.abspath(first)) == os.path.normcase(
            os.path.abspath(second)
        )
    except (OSError, TypeError, ValueError):
        return False


def _unlink_owned_bundle(bundle_path: Path) -> None:
    """Remove one owned regular file without ever recursing into a path."""

    try:
        bundle_path.unlink()
    except FileNotFoundError:
        return
    except PermissionError:
        try:
            os.chmod(bundle_path, 0o600, follow_symlinks=False)
            bundle_path.unlink()
        except FileNotFoundError:
            return


def _fsync_directory(path: Path) -> None:
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY)
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _remove_scratch_tree(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass


def _copy_regular_file(source: Path, destination: Path) -> None:
    source_info = source.lstat()
    if not stat.S_ISREG(source_info.st_mode):
        raise ValueError("profile contains unsupported entries")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(destination, flags, 0o600)
    try:
        with source.open("rb") as input_handle, os.fdopen(
            descriptor,
            "wb",
        ) as output_handle:
            descriptor = -1
            shutil.copyfileobj(input_handle, output_handle, 1024 * 1024)
            output_handle.flush()
            os.fsync(output_handle.fileno())
        os.chmod(destination, 0o600)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _atomic_copy_profile(source: Path, destination: Path) -> None:
    """Copy into a hidden sibling and atomically replace the empty candidate.

    ``AccountStore.create_generation`` publishes an empty candidate profile
    directory.  No browser can therefore observe a partially copied tree: the
    destination remains empty until one same-filesystem directory replacement
    publishes the fully fsynced staging tree.
    """

    if (
        not isinstance(source, Path)
        or source.is_symlink()
        or not source.is_dir()
        or not isinstance(destination, Path)
        or destination.is_symlink()
        or not destination.is_dir()
    ):
        raise ValueError("profile import paths are invalid")
    if any(destination.iterdir()):
        raise ValueError("candidate profile is not empty")

    staging = destination.parent / f".profile-import-{secrets.token_hex(12)}"
    staging.mkdir(mode=0o700)
    file_count = 0
    try:
        for source_path in sorted(
            source.rglob("*"),
            key=lambda item: item.relative_to(source).as_posix(),
        ):
            relative = source_path.relative_to(source)
            target_path = staging.joinpath(*relative.parts)
            info = source_path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("profile contains unsupported entries")
            if stat.S_ISDIR(info.st_mode):
                target_path.mkdir(mode=0o700)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("profile contains unsupported entries")
            target_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _copy_regular_file(source_path, target_path)
            file_count += 1

        if file_count == 0:
            raise ValueError("profile is empty")
        for directory in sorted(
            (path for path in staging.rglob("*") if path.is_dir()),
            key=lambda item: len(item.parts),
            reverse=True,
        ):
            os.chmod(directory, 0o700)
            _fsync_directory(directory)
        _fsync_directory(staging)

        # POSIX atomically replaces an existing empty directory on the same
        # filesystem.  There is intentionally no remove-then-rename fallback.
        os.replace(staging, destination)
        _fsync_directory(destination.parent)
    except BaseException:
        _remove_scratch_tree(staging)
        raise


class ProfileImportService:
    """Import encrypted profile bundles as verified candidate generations."""

    def __init__(
        self,
        store: AccountStore,
        bundle_codec: ProfileBundleCodec,
        probe: _Probe | None = None,
        *,
        expected_runtime: ProfileRuntimeDescriptor,
        probe_factory: ProbeFactory | None = None,
        proxy_vault: ProxyVault | None = None,
        forwarder_factory: ForwarderFactory = AuthenticatedProxyForwarder,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        max_history: int = DEFAULT_MAX_HISTORY,
        capacity_gate: asyncio.Semaphore | None = None,
    ) -> None:
        if not isinstance(store, AccountStore):
            raise TypeError("store must be an AccountStore")
        if not isinstance(bundle_codec, ProfileBundleCodec):
            raise TypeError("bundle_codec must be a ProfileBundleCodec")
        if probe_factory is not None:
            if probe is not None:
                raise TypeError("provide probe or probe_factory, not both")
            if not callable(probe_factory):
                raise TypeError("probe_factory must be callable")
            resolved_probe_factory = probe_factory
        else:
            if not callable(probe):
                raise TypeError("probe must be callable")
            resolved_probe_factory = _legacy_probe_factory(probe)
        if not isinstance(expected_runtime, ProfileRuntimeDescriptor):
            raise TypeError("expected_runtime must be a ProfileRuntimeDescriptor")
        if not callable(forwarder_factory):
            raise TypeError("forwarder_factory must be callable")
        if (
            isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or not 1 <= max_concurrency <= MAX_ENROLLMENT_CONCURRENCY
        ):
            raise ValueError("max_concurrency must be an integer between 1 and 5")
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
        self._bundle_codec = bundle_codec
        self._probe_factory = resolved_probe_factory
        self._expected_runtime = expected_runtime
        self._proxy_vault = proxy_vault
        self._forwarder_factory = forwarder_factory
        self._max_concurrency = max_concurrency
        self._max_history = max_history
        # App wiring may inject the same gate used by credential enrollment so
        # the two producers share one browser-admission budget.  The local
        # bound remains the standalone default and its validated value stays
        # visible through ``max_concurrency``.
        self._capacity_gate = capacity_gate or asyncio.Semaphore(max_concurrency)
        self._lock = asyncio.Lock()
        self._jobs: dict[str, _ImportJobRecord] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._active_by_account: dict[str, str] = {}
        self._idempotency: dict[str, _IdempotencyRecord] = {}
        self._idempotency_by_job: dict[str, str] = {}
        self._owned_bundle_paths: dict[str, Path] = {}
        self._probe_instances_in_use: set[int] = set()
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

    async def __aenter__(self) -> "ProfileImportService":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        await self.shutdown()
        return False

    async def submit(
        self,
        account_id: str,
        bundle_path: Path,
        *,
        idempotency_key: str | None = None,
    ) -> EnrollmentJobView:
        """Accept ownership of one bundle and queue an import job."""

        safe_account_id = _validate_opaque_id(account_id, kind="account_id")
        if not isinstance(bundle_path, Path):
            raise InvalidEnrollmentRequest("profile bundle path is invalid")
        if idempotency_key is not None:
            _validate_opaque_id(idempotency_key, kind="idempotency_key")

        duplicate: EnrollmentJobView | None = None
        duplicate_owned_path: Path | None = None
        duplicate_is_terminal = False
        async with self._lock:
            if self._closed:
                raise EnrollmentServiceClosed("profile import service is closed")

            if idempotency_key is not None:
                existing = self._idempotency.get(idempotency_key)
                if existing is not None:
                    if existing.account_id != safe_account_id:
                        raise EnrollmentConflict(
                            "idempotency key belongs to another profile import"
                        )
                    duplicate = self._jobs[existing.job_id].snapshot()
                    duplicate_is_terminal = duplicate.state in _TERMINAL_STATES
                    duplicate_owned_path = self._owned_bundle_paths.get(
                        existing.job_id
                    )

            if duplicate is None:
                active_job_id = self._active_by_account.get(safe_account_id)
                if active_job_id is not None:
                    active_job = self._jobs[active_job_id]
                    if active_job.state not in _TERMINAL_STATES:
                        raise EnrollmentConflict(
                            "a profile import is already active for this account"
                        )
                    self._active_by_account.pop(safe_account_id, None)

                owned_path = _validate_new_bundle_path(bundle_path)
                job_id = self._new_job_id()
                now = _utc_now()
                record = _ImportJobRecord(
                    account_id=safe_account_id,
                    job_id=job_id,
                    state=EnrollmentJobState.QUEUED,
                    created_at=now,
                    updated_at=now,
                )
                self._jobs[job_id] = record
                self._active_by_account[safe_account_id] = job_id
                self._owned_bundle_paths[job_id] = owned_path
                if idempotency_key is not None:
                    self._idempotency[idempotency_key] = _IdempotencyRecord(
                        account_id=safe_account_id,
                        job_id=job_id,
                    )
                    self._idempotency_by_job[job_id] = idempotency_key
                try:
                    task = asyncio.create_task(
                        self._run_job(
                            job_id=job_id,
                            account_id=safe_account_id,
                            bundle_path=owned_path,
                        ),
                        name=f"profile-import:{job_id}",
                    )
                except BaseException:
                    self._jobs.pop(job_id, None)
                    self._active_by_account.pop(safe_account_id, None)
                    self._owned_bundle_paths.pop(job_id, None)
                    if idempotency_key is not None:
                        self._idempotency.pop(idempotency_key, None)
                        self._idempotency_by_job.pop(job_id, None)
                    _unlink_owned_bundle(owned_path)
                    raise
                self._tasks[job_id] = task
                task.add_done_callback(
                    lambda completed, key=job_id: self._forget_task(
                        key,
                        completed,
                    )
                )
                self._prune_history_locked()
                return record.snapshot()

        # An idempotent replay may arrive with a newly uploaded duplicate.  The
        # existing job remains authoritative, while this redundant file is
        # disposed of immediately.  Reusing the exact already-owned path is a
        # no-op so an in-flight extraction cannot lose its source.
        if duplicate is None:
            raise RuntimeError("profile import admission invariant failed")
        if duplicate_is_terminal or not _paths_match(
            bundle_path,
            duplicate_owned_path,
        ):
            try:
                redundant_path = _validate_new_bundle_path(bundle_path)
            except InvalidEnrollmentRequest:
                if bundle_path.exists():
                    raise
            else:
                _unlink_owned_bundle(redundant_path)
        return duplicate

    async def get_status(self, job_id: str) -> EnrollmentJobView:
        _validate_opaque_id(job_id, kind="job_id")
        async with self._lock:
            return self._require_job(job_id).snapshot()

    async def status(self, job_id: str) -> EnrollmentJobView:
        return await self.get_status(job_id)

    async def list(self) -> tuple[EnrollmentJobView, ...]:
        async with self._lock:
            return tuple(record.snapshot() for record in self._jobs.values())

    async def list_jobs(self) -> tuple[EnrollmentJobView, ...]:
        """Compatibility alias matching ``EnrollmentService``."""

        return await self.list()

    async def cancel(self, job_id: str) -> EnrollmentJobView:
        _validate_opaque_id(job_id, kind="job_id")
        async with self._lock:
            record = self._require_job(job_id)
            if record.state in _TERMINAL_STATES:
                return record.snapshot()
            task = self._tasks.get(job_id)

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
        if self._shutdown_task is None:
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
        bundle_path: Path,
    ) -> None:
        terminal_state = EnrollmentJobState.FAILED
        terminal_result: EnrollmentResult | None = None
        terminal_error: EnrollmentErrorCode | None = EnrollmentErrorCode.INTERNAL_ERROR
        terminal_error_detail: EnrollmentErrorDetailCode | None = None
        was_cancelled = False
        prepared: _PreparedCandidate | None = None
        try:
            async with self._capacity_gate:
                if not await self._mark_running(job_id):
                    raise asyncio.CancelledError
                prepared = await self._prepare_candidate(
                    account_id=account_id,
                    bundle_path=bundle_path,
                )
                probe_passed = await self._probe_candidate(prepared)
                if (
                    probe_passed
                    and prepared.source_readiness
                    != PROFILE_BUNDLE_BUILD_READINESS_PASSED
                ):
                    raise _ImportFailure(
                        EnrollmentErrorCode.SOURCE_READINESS_BLOCKED
                    )
                terminal_result = self._activate_candidate(prepared)
            terminal_state = EnrollmentJobState.SUCCEEDED
            terminal_error = None
        except asyncio.CancelledError:
            terminal_state = EnrollmentJobState.CANCELLED
            terminal_result = None
            terminal_error = None
            terminal_error_detail = None
            was_cancelled = True
        except _ImportFailure as exc:
            terminal_state = EnrollmentJobState.FAILED
            terminal_result = None
            terminal_error = exc.error_code
            terminal_error_detail = exc.error_detail_code
        except (InvalidProfileBundle, IncompatibleProfileBundle):
            terminal_state = EnrollmentJobState.FAILED
            terminal_result = None
            terminal_error = EnrollmentErrorCode.INVALID_PROVISION_REQUEST
            terminal_error_detail = None
        except ProfileProjectAuthorizationRequired:
            terminal_state = EnrollmentJobState.FAILED
            terminal_result = None
            terminal_error = EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED
            terminal_error_detail = None
        except Exception:
            terminal_state = EnrollmentJobState.FAILED
            terminal_result = None
            terminal_error = EnrollmentErrorCode.PROVISION_FAILED
            terminal_error_detail = None
        finally:
            # A prepared candidate carries the plaintext proxy in a repr-hidden
            # field.  Drop the last job-frame reference before publishing any
            # terminal view, on success, failure, cancellation, and shutdown.
            prepared = None
            # Deletion is synchronous and bounded to one already-validated
            # regular file.  It therefore completes before terminal state is
            # published, including cancellation and shutdown paths.
            try:
                _unlink_owned_bundle(bundle_path)
            except Exception:
                terminal_state = EnrollmentJobState.FAILED
                terminal_result = None
                terminal_error = EnrollmentErrorCode.INTERNAL_ERROR
                terminal_error_detail = None
                was_cancelled = False
            self._owned_bundle_paths.pop(job_id, None)
            bundle_path = None  # type: ignore[assignment]

        await self._finish_cancellation_safe(
            job_id,
            state=terminal_state,
            result=terminal_result,
            error_code=terminal_error,
            error_detail_code=terminal_error_detail,
        )
        if was_cancelled:
            raise asyncio.CancelledError

    async def _prepare_candidate(
        self,
        *,
        account_id: str,
        bundle_path: Path,
    ) -> _PreparedCandidate:
        fingerprint_key = _fingerprint_key(account_id)
        scratch = Path(
            tempfile.mkdtemp(
                prefix=".profile-import-",
                dir=self._store.accounts_dir,
            )
        )
        os.chmod(scratch, 0o700)
        extraction_root = scratch / "extracted"
        extracted: ExtractedProfileBundle | None = None
        try:
            extracted = await _run_blocking_cancellation_safe(
                self._bundle_codec.extract,
                bundle_path,
                extraction_root,
                expected_account_id=account_id,
                expected_fingerprint_key=fingerprint_key,
                expected_runtime=self._expected_runtime,
            )
            if not isinstance(extracted, ExtractedProfileBundle):
                raise InvalidProfileBundle("profile bundle result is invalid")
            if extracted.manifest.schema != PROFILE_BUNDLE_SCHEMA:
                # The codec remains able to read legacy schema-1 bundles for
                # offline migration, but the schema-2 management capability
                # never accepts a downgrade that could discard readiness.
                raise InvalidProfileBundle("profile bundle schema is unsupported")
            expected_profile_dir = extraction_root / "profile"
            if (
                extracted.profile_dir.absolute() != expected_profile_dir.absolute()
                or extracted.profile_dir.is_symlink()
                or not extracted.profile_dir.is_dir()
            ):
                raise InvalidProfileBundle("profile bundle result is invalid")

            proxy_url = extracted.manifest.proxy_url
            source_readiness = extracted.manifest.build_readiness
            self._ensure_anonymous_account(account_id)
            proxy_ref = self._prepare_proxy(account_id, proxy_url)
            try:
                generation = self._store.create_generation(
                    account_id,
                    auth_state={},
                    fingerprint_key=fingerprint_key,
                    proxy_ref=proxy_ref,
                    producer=PROFILE_IMPORT_PRODUCER,
                    source_readiness=source_readiness,
                )
                state = self._store.get_generation_state(account_id)
                profile_dir = self._store.get_generation_profile_path(
                    account_id,
                    generation.generation_id,
                )
                auth_file = self._store.get_generation_auth_path(
                    account_id,
                    generation.generation_id,
                    require_exists=True,
                )
            except Exception:
                raise _ImportFailure(EnrollmentErrorCode.PROVISION_FAILED) from None
            if (
                state is None
                or state.candidate_generation_id != generation.generation_id
                or profile_dir is None
                or auth_file is None
            ):
                raise _ImportFailure(EnrollmentErrorCode.ACTIVATION_CONFLICT)

            try:
                await _run_blocking_cancellation_safe(
                    _atomic_copy_profile,
                    extracted.profile_dir,
                    profile_dir,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                raise _ImportFailure(EnrollmentErrorCode.PROVISION_FAILED) from None

            return _PreparedCandidate(
                account_id=account_id,
                generation_id=generation.generation_id,
                candidate_revision=state.activation_revision,
                profile_dir=profile_dir,
                auth_file=auth_file,
                fingerprint_key=fingerprint_key,
                source_readiness=source_readiness,
                proxy_url=proxy_url,
            )
        finally:
            extracted = None
            cleanup = asyncio.create_task(
                _run_blocking_cancellation_safe(
                    _remove_scratch_tree,
                    scratch,
                )
            )
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.gather(cleanup, return_exceptions=True)
                raise

    async def _probe_candidate(self, prepared: _PreparedCandidate) -> bool:
        forwarder: _Forwarder | None = None
        probe: _Probe | None = None
        probe_identity: int | None = None
        browser_proxy_url = prepared.proxy_url
        try:
            requires_forwarder = False
            if prepared.proxy_url is not None:
                try:
                    requires_forwarder = _requires_proxy_forwarder(
                        prepared.proxy_url
                    )
                except Exception:
                    raise _ImportFailure(
                        EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED
                    ) from None
            if requires_forwarder:
                try:
                    created = self._forwarder_factory(prepared.proxy_url)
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
                    raise _ImportFailure(
                        EnrollmentErrorCode.PROXY_FORWARDER_SETUP_FAILED
                    ) from None

            context = ProfileProbeContext(
                account_id=prepared.account_id,
                generation_id=prepared.generation_id,
                profile_dir=prepared.profile_dir,
                auth_file=prepared.auth_file,
                stable_fingerprint_key=prepared.fingerprint_key,
                proxy_url=browser_proxy_url,
            )
            try:
                probe = self._probe_factory()
                if inspect.isawaitable(probe) or not callable(probe):
                    if inspect.iscoroutine(probe):
                        probe.close()
                    raise TypeError("profile probe factory returned an invalid probe")
                candidate_probe_identity = id(probe)
                if candidate_probe_identity in self._probe_instances_in_use:
                    raise TypeError("profile probe factory reused an active probe")
                self._probe_instances_in_use.add(candidate_probe_identity)
                probe_identity = candidate_probe_identity
                probe_result = probe(context)
                if not inspect.isawaitable(probe_result):
                    raise TypeError("profile probe must be asynchronous")
                probe_result = await probe_result
            except asyncio.CancelledError:
                raise
            except ProfileProjectAuthorizationRequired:
                raise _ImportFailure(
                    EnrollmentErrorCode.PROJECT_API_KEY_REQUIRED
                ) from None
            except _ImportFailure:
                raise
            except Exception:
                raise _ImportFailure(
                    EnrollmentErrorCode.PROBE_FAILED,
                    _safe_probe_error_detail(probe),
                ) from None
            if probe_result is True or probe_result is ProbeStatus.PASSED:
                return True
            raise _ImportFailure(
                EnrollmentErrorCode.PROBE_FAILED,
                _safe_probe_error_detail(probe),
            )
        finally:
            browser_proxy_url = None
            if probe_identity is not None:
                self._probe_instances_in_use.discard(probe_identity)
            probe = None
            if forwarder is not None:
                try:
                    await _close_forwarder_cancellation_safe(forwarder)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise _ImportFailure(
                        EnrollmentErrorCode.PROXY_FORWARDER_CLOSE_FAILED
                    ) from None
                finally:
                    forwarder = None

    def _activate_candidate(
        self,
        prepared: _PreparedCandidate,
    ) -> EnrollmentResult:
        try:
            activated = self._store.activate_generation(
                prepared.account_id,
                prepared.generation_id,
                expected_revision=prepared.candidate_revision,
            )
        except GenerationConflictError:
            raise _ImportFailure(EnrollmentErrorCode.ACTIVATION_CONFLICT) from None
        except GenerationNotReadyError:
            raise _ImportFailure(
                EnrollmentErrorCode.SOURCE_READINESS_BLOCKED
            ) from None
        except Exception:
            raise _ImportFailure(EnrollmentErrorCode.PROVISION_FAILED) from None
        return EnrollmentResult(
            generation_id=prepared.generation_id,
            revision=activated.activation_revision,
        )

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
            try:
                if self._store.get_account(account_id) is not None:
                    return
            except Exception:
                pass
            raise _ImportFailure(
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
            raise _ImportFailure(EnrollmentErrorCode.PROXY_VAULT_UNAVAILABLE)
        try:
            proxy_ref = _proxy_ref(account_id, proxy_url)
            self._proxy_vault.put(proxy_ref, proxy_url)
            return proxy_ref
        except Exception:
            raise _ImportFailure(EnrollmentErrorCode.PROXY_STORAGE_FAILED) from None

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
            if record is None or record.state in _TERMINAL_STATES:
                return
            record.state = state
            record.updated_at = _utc_now()
            record.result = result
            record.error_code = error_code
            record.error_detail_code = (
                error_detail_code
                if state is EnrollmentJobState.FAILED
                and error_code is EnrollmentErrorCode.PROBE_FAILED
                and error_detail_code
                is EnrollmentErrorDetailCode.RESTARTED_PROFILE_PROBE_GENERATE_BOTGUARD_FAILED
                else None
            )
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
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await self._finish(job_id, state=EnrollmentJobState.CANCELLED)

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
            await self._finish(job_id, state=EnrollmentJobState.CANCELLED)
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
            self._owned_bundle_paths.pop(victim_id, None)
            idempotency_key = self._idempotency_by_job.pop(victim_id, None)
            if idempotency_key is not None:
                mapped = self._idempotency.get(idempotency_key)
                if mapped is not None and mapped.job_id == victim_id:
                    self._idempotency.pop(idempotency_key, None)

    def _require_job(self, job_id: str) -> _ImportJobRecord:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise EnrollmentJobNotFound(
                "profile import job was not found"
            ) from None


__all__ = [
    "PROFILE_IMPORT_PRODUCER",
    "ProfileImportService",
]
