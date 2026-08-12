"""Restart-aware readiness probe for a persistent AI Studio profile.

The probe intentionally turns every runtime failure into ``False``.  In
particular, it never interpolates the profile path, authentication file,
fingerprint key, proxy URL, or an upstream exception into a public error.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Final, Protocol, TypeAlias

from aistudio_api.application.profile_provisioner import ProfileProbeContext
from aistudio_api.config import PLAYGROUND_BOOTSTRAP_MODEL
from aistudio_api.domain.errors import AuthError, RequestError, UsageLimitExceeded
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.wire_types import (
    AistudioContent,
    AistudioPart,
)


PROFILE_READINESS_PROMPT = "Reply with exactly OK."
DEFAULT_PROFILE_PROBE_MAX_TOKENS = 128
DEFAULT_PROFILE_PROBE_MODEL = PLAYGROUND_BOOTSTRAP_MODEL
DEFAULT_PROFILE_PROBE_ROUND_TIMEOUT = 120.0
DEFAULT_PROFILE_PROBE_CLOSE_TIMEOUT = 10.0
PROFILE_PROBE_FAILURE_CODES: Final = frozenset(
    {
        "restarted_profile_probe_client_factory_failed",
        "restarted_profile_probe_duplicate_client",
        "restarted_profile_probe_warmup_failed",
        "restarted_profile_probe_generate_rate_limited",
        "restarted_profile_probe_generate_auth_failed",
        "restarted_profile_probe_generate_request_4xx",
        "restarted_profile_probe_generate_request_5xx",
        "restarted_profile_probe_generate_request_other",
        "restarted_profile_probe_generate_failed",
        "restarted_profile_probe_generate_botguard_failed",
        "restarted_profile_probe_generate_template_capture_failed",
        "restarted_profile_probe_generate_snapshot_failed",
        "restarted_profile_probe_generate_body_rewrite_failed",
        "restarted_profile_probe_generate_response_parse_failed",
        "restarted_profile_probe_generate_client_other_failed",
        "restarted_profile_probe_empty_output",
        "restarted_profile_probe_operation_timeout",
        "restarted_profile_probe_cleanup_failed",
    }
)

_GENERATE_TRACEBACK_CLIENT_ANCHOR: Final = ("client.py", "generate_content")
_GENERATE_TRACEBACK_ORIGINS: Final = (
    (
        "session.py",
        "_ensure_botguard_service_sync",
        "restarted_profile_probe_generate_botguard_failed",
    ),
    (
        "session.py",
        "_capture_template_sync",
        "restarted_profile_probe_generate_template_capture_failed",
    ),
    (
        "capture.py",
        "_ensure_template",
        "restarted_profile_probe_generate_template_capture_failed",
    ),
    (
        "session.py",
        "_generate_snapshot_sync",
        "restarted_profile_probe_generate_snapshot_failed",
    ),
    (
        "wire_codec.py",
        "modify_body",
        "restarted_profile_probe_generate_body_rewrite_failed",
    ),
    (
        "models.py",
        "parse_text_output",
        "restarted_profile_probe_generate_response_parse_failed",
    ),
)
_GENERATE_TRACEBACK_MAX_FRAMES: Final = 128
_GENERATE_TRACEBACK_OTHER_CODE: Final = (
    "restarted_profile_probe_generate_client_other_failed"
)

logger = logging.getLogger("aistudio.profile_probe")


class ProbeClient(Protocol):
    """The narrow client surface needed by the readiness probe."""

    async def warmup(self) -> None: ...

    async def generate_content(self, **kwargs: Any) -> object: ...

    async def close(self) -> None: ...


ClientFactoryResult: TypeAlias = ProbeClient | Awaitable[ProbeClient]
ClientFactory: TypeAlias = Callable[[ProfileProbeContext], ClientFactoryResult]
_DETACHED_CLOSE_TASKS: set[asyncio.Task[Any]] = set()


@dataclass(frozen=True, slots=True)
class _ProbeAttemptResult:
    passed: bool = False
    close_passed: bool = True
    failure_code: str | None = None


def _default_client_factory(context: ProfileProbeContext) -> AIStudioClient:
    """Build a fresh client bound to the candidate generation.

    ``BrowserSession`` derives its persistent profile directory from the auth
    file's parent.  Verify that this matches the provisioner's explicit
    profile directory before launching anything, but keep the failure text
    free of paths.
    """

    expected_profile_dir = context.auth_file.resolve().parent / "profile"
    if context.profile_dir.resolve() != expected_profile_dir:
        raise ValueError("profile probe context is inconsistent")
    return AIStudioClient(
        auth_file=str(context.auth_file),
        stable_fingerprint_key=context.stable_fingerprint_key,
        proxy_url=context.proxy_url,
    )


async def _await_if_needed(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _positive_finite_timeout(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive finite number")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return timeout


async def _close_client_bounded(client: ProbeClient, *, timeout: float) -> bool:
    """Close once without allowing a broken runtime to hold the probe forever."""

    close_started = asyncio.Event()

    async def invoke() -> None:
        close_started.set()
        await _await_if_needed(client.close())

    close_task = asyncio.create_task(invoke())
    deadline = asyncio.get_running_loop().time() + timeout
    caller_cancelled = False
    close_passed = False
    timed_out = False

    # Give the task one scheduling turn before enforcing even a zero remaining
    # budget.  ``invoke`` sets the event and calls ``client.close()`` in the same
    # turn, preserving the exactly-once close contract.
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
            # Repeated caller cancellation cannot skip the one close attempt.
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
        # A third-party close coroutine can suppress CancelledError.  Waiting for
        # it after the deadline would recreate the original unbounded enrollment
        # hang, so retain and observe it without blocking the caller.
        _DETACHED_CLOSE_TASKS.add(close_task)

        def consume(completed: asyncio.Task[Any]) -> None:
            _DETACHED_CLOSE_TASKS.discard(completed)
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


class RestartedProfileProbe:
    """Verify a profile through consecutive, freshly-created runtimes.

    Each round warms a new client, executes a low-token real model request,
    requires non-empty text, and closes the client before the next round is
    created.  Two rounds by default prove that readiness survives a complete
    browser-runtime restart.
    """

    def __init__(
        self,
        *,
        rounds: int = 2,
        model: str = DEFAULT_PROFILE_PROBE_MODEL,
        max_tokens: int = DEFAULT_PROFILE_PROBE_MAX_TOKENS,
        client_factory: ClientFactory | None = None,
        round_timeout: float = DEFAULT_PROFILE_PROBE_ROUND_TIMEOUT,
        close_timeout: float = DEFAULT_PROFILE_PROBE_CLOSE_TIMEOUT,
    ) -> None:
        if rounds < 1:
            raise ValueError("rounds must be positive")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        validated_round_timeout = _positive_finite_timeout(
            round_timeout,
            name="round_timeout",
        )
        validated_close_timeout = _positive_finite_timeout(
            close_timeout,
            name="close_timeout",
        )
        if validated_close_timeout >= validated_round_timeout:
            raise ValueError("close_timeout must be shorter than round_timeout")
        self._rounds = rounds
        self._model = model
        self._max_tokens = max_tokens
        self._client_factory = client_factory or _default_client_factory
        self._round_timeout = validated_round_timeout
        self._close_timeout = validated_close_timeout
        self._last_failure_code: str | None = None
        self._last_cleanup_succeeded = False

    def __repr__(self) -> str:
        return f"{type(self).__name__}(rounds={self._rounds})"

    @property
    def last_failure_code(self) -> str | None:
        """Fixed diagnostic for the most recently invoked probe call.

        Consumers that correlate this value with a result must use a job-local
        probe instance; the normal provisioning/import paths ignore it.
        """

        return self._last_failure_code

    @property
    def last_cleanup_succeeded(self) -> bool:
        """Whether every client acquired by the last call closed safely.

        The value is reset before a call starts and is published only after
        that call reaches a normal boolean result.  Consumers must use a
        job-local probe instance when correlating it with ``last_failure_code``
        and the returned result.
        """

        return self._last_cleanup_succeeded

    def _publish_failure_code(self, code: str | None) -> None:
        self._last_failure_code = code

    def _publish_cleanup_succeeded(self, succeeded: bool) -> None:
        self._last_cleanup_succeeded = succeeded

    async def _run_attempt(
        self,
        context: ProfileProbeContext,
        contents: list[AistudioContent],
        clients: list[ProbeClient],
        *,
        round_deadline: float,
    ) -> _ProbeAttemptResult:
        """Run and close one fresh client inside a caller-owned round budget."""

        loop = asyncio.get_running_loop()
        operation_deadline = round_deadline - self._close_timeout
        client: ProbeClient | None = None
        owns_client = False
        passed = False
        close_passed = True
        failure_code: str | None = None
        stage = "client_factory"
        operation_timeout = asyncio.timeout_at(operation_deadline)
        try:
            async with operation_timeout:
                created = self._client_factory(context)
                client = await _await_if_needed(created)
                if client is None:
                    failure_code = (
                        "restarted_profile_probe_client_factory_failed"
                    )
                elif any(client is prior for prior in clients):
                    failure_code = "restarted_profile_probe_duplicate_client"
                else:
                    clients.append(client)
                    owns_client = True
                    stage = "warmup"
                    await _await_if_needed(client.warmup())
                    stage = "generate"
                    output = await _await_if_needed(
                        client.generate_content(
                            model=self._model,
                            capture_prompt=PROFILE_READINESS_PROMPT,
                            contents=contents,
                            temperature=0.0,
                            max_tokens=self._max_tokens,
                        )
                    )
                    text = getattr(output, "text", None)
                    passed = isinstance(text, str) and bool(text.strip())
                    if not passed:
                        failure_code = "restarted_profile_probe_empty_output"
                        logger.warning("Profile probe returned empty model output")
        except UsageLimitExceeded:
            if stage == "generate":
                failure_code = (
                    "restarted_profile_probe_generate_rate_limited"
                )
                logger.warning("Profile probe was rate limited")
            else:
                failure_code = self._operation_failure_code(stage)
                logger.warning("Profile probe runtime failed")
            passed = False
        except AuthError:
            if stage == "generate":
                failure_code = "restarted_profile_probe_generate_auth_failed"
                logger.warning("Profile probe request was unauthorized")
            else:
                failure_code = self._operation_failure_code(stage)
                logger.warning("Profile probe runtime failed")
            passed = False
        except RequestError as exc:
            if stage == "generate":
                try:
                    status = exc.status
                except Exception:
                    status = None
                failure_code = self._request_failure_code(status)
                logger.warning("Profile probe request failed")
            else:
                failure_code = self._operation_failure_code(stage)
                logger.warning("Profile probe runtime failed")
            passed = False
        except TimeoutError:
            if operation_timeout.expired():
                failure_code = "restarted_profile_probe_operation_timeout"
            else:
                failure_code = self._operation_failure_code(stage)
            logger.warning("Profile probe runtime failed")
            passed = False
        except Exception:
            failure_code = self._operation_failure_code(stage)
            if stage == "generate":
                failure_code = self._generate_traceback_failure_code(
                    sys.exc_info()[2]
                )
            logger.warning("Profile probe runtime failed")
            passed = False
        finally:
            if client is not None and owns_client:
                remaining = max(0.0, round_deadline - loop.time())
                close_passed = await _close_client_bounded(
                    client,
                    timeout=min(self._close_timeout, remaining),
                )
                if not close_passed:
                    # Preserve an earlier operation diagnosis; cleanup is the
                    # primary failure only when the runtime work itself passed.
                    if failure_code is None:
                        failure_code = "restarted_profile_probe_cleanup_failed"
                    logger.warning("Profile probe runtime cleanup failed")

        return _ProbeAttemptResult(
            passed=passed,
            close_passed=close_passed,
            failure_code=failure_code,
        )

    @staticmethod
    def _operation_failure_code(stage: str) -> str:
        if stage == "warmup":
            return "restarted_profile_probe_warmup_failed"
        if stage == "generate":
            return "restarted_profile_probe_generate_failed"
        return "restarted_profile_probe_client_factory_failed"

    @staticmethod
    def _request_failure_code(status: object) -> str:
        if type(status) is int:
            if 400 <= status <= 499:
                return "restarted_profile_probe_generate_request_4xx"
            if 500 <= status <= 599:
                return "restarted_profile_probe_generate_request_5xx"
        return "restarted_profile_probe_generate_request_other"

    @staticmethod
    def _generate_traceback_failure_code(traceback: object) -> str:
        """Classify a generic generate failure from safe code metadata only.

        This deliberately does not inspect the exception object, traceback
        locals, module globals, full source paths, line text, or chained
        exceptions.  Only a source basename and code function name are used,
        and an origin is trusted only when the traceback also passed through
        the real ``AIStudioClient.generate_content`` entry point.
        """

        matched_code = _GENERATE_TRACEBACK_OTHER_CODE
        client_anchored = False
        seen: set[int] = set()
        current = traceback

        for _index in range(_GENERATE_TRACEBACK_MAX_FRAMES):
            if current is None:
                if client_anchored:
                    return matched_code
                return _GENERATE_TRACEBACK_OTHER_CODE
            if type(current) is not TracebackType or id(current) in seen:
                return _GENERATE_TRACEBACK_OTHER_CODE
            seen.add(id(current))

            try:
                code = current.tb_frame.f_code
                source_name = code.co_filename
                function_name = code.co_name
                next_traceback = current.tb_next
            except Exception:
                return _GENERATE_TRACEBACK_OTHER_CODE
            if type(source_name) is not str or type(function_name) is not str:
                return _GENERATE_TRACEBACK_OTHER_CODE

            source_basename = source_name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            origin = (source_basename, function_name)
            if origin == _GENERATE_TRACEBACK_CLIENT_ANCHOR:
                client_anchored = True
            for allowed_source, allowed_function, failure_code in (
                _GENERATE_TRACEBACK_ORIGINS
            ):
                if origin == (allowed_source, allowed_function):
                    # Tracebacks run outer-to-inner.  Overwriting makes the
                    # deepest exact phase win (for example BotGuard inside a
                    # template capture).
                    matched_code = failure_code
                    break
            current = next_traceback

        return _GENERATE_TRACEBACK_OTHER_CODE

    async def __call__(self, context: ProfileProbeContext) -> bool:
        self._publish_failure_code(None)
        self._publish_cleanup_succeeded(False)
        clients: list[ProbeClient] = []
        contents = [
            AistudioContent(
                role="user",
                parts=[AistudioPart(text=PROFILE_READINESS_PROMPT)],
            )
        ]

        for round_index in range(self._rounds):
            loop = asyncio.get_running_loop()
            round_deadline = loop.time() + self._round_timeout
            result = await self._run_attempt(
                context,
                contents,
                clients,
                round_deadline=round_deadline,
            )

            if not result.passed or not result.close_passed:
                self._publish_failure_code(
                    result.failure_code
                    or "restarted_profile_probe_generate_failed"
                )
                self._publish_cleanup_succeeded(
                    bool(clients) and result.close_passed
                )
                return False

        self._publish_failure_code(None)
        self._publish_cleanup_succeeded(bool(clients))
        return True


__all__ = [
    "DEFAULT_PROFILE_PROBE_MAX_TOKENS",
    "DEFAULT_PROFILE_PROBE_MODEL",
    "DEFAULT_PROFILE_PROBE_CLOSE_TIMEOUT",
    "DEFAULT_PROFILE_PROBE_ROUND_TIMEOUT",
    "PROFILE_PROBE_FAILURE_CODES",
    "PROFILE_READINESS_PROMPT",
    "ClientFactory",
    "ProbeClient",
    "RestartedProfileProbe",
]
