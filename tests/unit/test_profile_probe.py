import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aistudio_api.application.profile_probe import (
    DEFAULT_PROFILE_PROBE_CLOSE_TIMEOUT,
    DEFAULT_PROFILE_PROBE_MAX_TOKENS,
    DEFAULT_PROFILE_PROBE_MODEL,
    DEFAULT_PROFILE_PROBE_ROUND_TIMEOUT,
    PROFILE_PROBE_FAILURE_CODES,
    PROFILE_READINESS_PROMPT,
    RestartedProfileProbe,
    _close_client_bounded,
)
from aistudio_api.application.profile_provisioner import ProfileProbeContext
from aistudio_api.domain.errors import AuthError, RequestError, UsageLimitExceeded


def _context(tmp_path: Path) -> ProfileProbeContext:
    generation_dir = tmp_path / "generation"
    profile_dir = generation_dir / "profile"
    profile_dir.mkdir(parents=True)
    auth_file = generation_dir / "auth.json"
    auth_file.write_text("{}", encoding="utf-8")
    return ProfileProbeContext(
        account_id="acc_test",
        generation_id="gen_test",
        profile_dir=profile_dir,
        auth_file=auth_file,
        stable_fingerprint_key="SENSITIVE_FINGERPRINT_SENTINEL",
        proxy_url="http://SENSITIVE_PROXY_SENTINEL.invalid:8080",
    )


class FakeClient:
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        text: str = "OK",
        warmup_error: Exception | None = None,
        generate_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.name = name
        self.events = events
        self.text = text
        self.warmup_error = warmup_error
        self.generate_error = generate_error
        self.close_error = close_error
        self.generate_kwargs: dict[str, Any] | None = None

    async def warmup(self) -> None:
        self.events.append(f"warmup:{self.name}")
        if self.warmup_error is not None:
            raise self.warmup_error

    async def generate_content(self, **kwargs: Any) -> SimpleNamespace:
        self.events.append(f"generate:{self.name}")
        self.generate_kwargs = kwargs
        if self.generate_error is not None:
            raise self.generate_error
        return SimpleNamespace(text=self.text)

    async def close(self) -> None:
        self.events.append(f"close:{self.name}")
        if self.close_error is not None:
            raise self.close_error


class _UnreadableStatusRequestError(RequestError):
    def __init__(self) -> None:
        Exception.__init__(self, "SENSITIVE_STATUS_SENTINEL")

    @property
    def status(self) -> int:
        raise RuntimeError("SENSITIVE_STATUS_PROPERTY_SENTINEL")


class _DiagnosticReadGuard:
    def __init__(self, reads: list[str]) -> None:
        self._reads = reads

    def _fail(self, operation: str) -> None:
        self._reads.append(operation)
        raise AssertionError(f"diagnostic accessed {operation}")

    def __str__(self) -> str:
        self._fail("guard.__str__")

    def __repr__(self) -> str:
        self._fail("guard.__repr__")

    def __hash__(self) -> int:
        self._fail("guard.__hash__")

    def __eq__(self, _other: object) -> bool:
        self._fail("guard.__eq__")


class _UnreadableGenerateError(Exception):
    def __init__(self, reads: list[str]) -> None:
        self._reads = reads
        Exception.__init__(self, "SENSITIVE_GENERATE_EXCEPTION_SENTINEL")

    def _fail(self, operation: str) -> None:
        self._reads.append(operation)
        raise AssertionError(f"diagnostic accessed {operation}")

    @property
    def args(self) -> tuple[object, ...]:
        self._fail("exception.args")

    @property
    def __traceback__(self):
        self._fail("exception.__traceback__")

    @property
    def __cause__(self):
        self._fail("exception.__cause__")

    @property
    def __context__(self):
        self._fail("exception.__context__")

    def __str__(self) -> str:
        self._fail("exception.__str__")

    def __repr__(self) -> str:
        self._fail("exception.__repr__")


def _compiled_traceback_origin(
    *,
    source_name: str,
    function_name: str,
    module_guard: object,
):
    namespace = {"__name__": module_guard}
    source = (
        f"def {function_name}(error, local_guard):\n"
        "    guarded_local = local_guard\n"
        "    raise error\n"
    )
    exec(compile(source, source_name, "exec"), namespace)
    return namespace[function_name]


def _compiled_generate_entry(
    *,
    origin,
    error: Exception,
    local_guard: object,
    calls: list[dict[str, Any]],
    module_guard: object,
):
    namespace = {
        "__name__": module_guard,
        "_origin": origin,
        "_error": error,
        "_local_guard": local_guard,
        "_calls": calls,
    }
    exec(
        compile(
            "async def generate_content(**kwargs):\n"
            "    _calls.append(kwargs)\n"
            "    return _origin(_error, _local_guard)\n",
            "/diagnostic/client.py",
            "exec",
        ),
        namespace,
    )
    return namespace["generate_content"]


def test_default_two_rounds_use_distinct_clients_and_restart_in_order(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        events: list[str] = []
        clients: list[FakeClient] = []

        def factory(observed: ProfileProbeContext) -> FakeClient:
            assert observed is context
            client = FakeClient(str(len(clients) + 1), events)
            clients.append(client)
            events.append(f"factory:{client.name}")
            return client

        probe = RestartedProfileProbe(client_factory=factory)
        assert probe.last_cleanup_succeeded is False
        assert await probe(context) is True
        assert probe.last_failure_code is None
        assert probe.last_cleanup_succeeded is True
        assert len(clients) == 2
        assert clients[0] is not clients[1]
        assert events == [
            "factory:1",
            "warmup:1",
            "generate:1",
            "close:1",
            "factory:2",
            "warmup:2",
            "generate:2",
            "close:2",
        ]
        for client in clients:
            assert client.generate_kwargs is not None
            assert client.generate_kwargs["model"] == DEFAULT_PROFILE_PROBE_MODEL
            assert client.generate_kwargs["capture_prompt"] == PROFILE_READINESS_PROMPT
            assert client.generate_kwargs["max_tokens"] == DEFAULT_PROFILE_PROBE_MAX_TOKENS
            assert client.generate_kwargs["temperature"] == 0.0
            assert client.generate_kwargs["contents"][0].parts[0].text == PROFILE_READINESS_PROMPT

    asyncio.run(scenario())


def test_second_round_failure_still_closes_every_created_client(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        events: list[str] = []
        clients = [
            FakeClient("1", events),
            FakeClient(
                "2",
                events,
                generate_error=RuntimeError(
                    "SENSITIVE_UPSTREAM_SENTINEL must never escape"
                ),
            ),
        ]
        created = 0

        def factory(_context: ProfileProbeContext) -> FakeClient:
            nonlocal created
            client = clients[created]
            created += 1
            return client

        probe = RestartedProfileProbe(client_factory=factory)
        assert await probe(context) is False
        assert (
            probe.last_failure_code
            == "restarted_profile_probe_generate_client_other_failed"
        )
        assert probe.last_cleanup_succeeded is True
        assert events == [
            "warmup:1",
            "generate:1",
            "close:1",
            "warmup:2",
            "generate:2",
            "close:2",
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("factory_mode", ["raises", "returns_none"])
def test_client_factory_failures_have_fixed_code(
    tmp_path: Path,
    factory_mode: str,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)

        def factory(_context: ProfileProbeContext) -> Any:
            if factory_mode == "raises":
                raise RuntimeError("SENSITIVE_FACTORY_FAILURE_SENTINEL")
            return None

        probe = RestartedProfileProbe(rounds=1, client_factory=factory)

        assert await probe(context) is False
        assert (
            probe.last_failure_code
            == "restarted_profile_probe_client_factory_failed"
        )
        assert probe.last_cleanup_succeeded is False
        assert "SENSITIVE_FACTORY_FAILURE_SENTINEL" not in repr(probe)

    asyncio.run(scenario())


def test_warmup_failure_has_fixed_code_and_closes_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        client = FakeClient(
            "warmup-fails",
            events,
            warmup_error=RuntimeError("SENSITIVE_WARMUP_SENTINEL"),
        )
        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: client,
        )

        assert await probe(_context(tmp_path)) is False
        assert probe.last_failure_code == "restarted_profile_probe_warmup_failed"
        assert events == ["warmup:warmup-fails", "close:warmup-fails"]
        assert "SENSITIVE_WARMUP_SENTINEL" not in repr(probe)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (
            UsageLimitExceeded("SENSITIVE_RATE_SENTINEL"),
            "restarted_profile_probe_generate_rate_limited",
        ),
        (
            AuthError("SENSITIVE_AUTH_SENTINEL"),
            "restarted_profile_probe_generate_auth_failed",
        ),
        (
            RequestError(404, "SENSITIVE_REQUEST_SENTINEL"),
            "restarted_profile_probe_generate_request_4xx",
        ),
        (
            RequestError(503, "SENSITIVE_REQUEST_SENTINEL"),
            "restarted_profile_probe_generate_request_5xx",
        ),
        (
            RequestError(302, "SENSITIVE_REQUEST_SENTINEL"),
            "restarted_profile_probe_generate_request_other",
        ),
        (
            _UnreadableStatusRequestError(),
            "restarted_profile_probe_generate_request_other",
        ),
        (
            RuntimeError("SENSITIVE_GENERATE_SENTINEL"),
            "restarted_profile_probe_generate_client_other_failed",
        ),
    ],
)
def test_generate_failures_have_fixed_codes(
    tmp_path: Path,
    error: Exception,
    expected_code: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        events: list[str] = []
        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: FakeClient(
                "generate-fails",
                events,
                generate_error=error,
            ),
        )

        assert await probe(_context(tmp_path)) is False
        assert probe.last_failure_code == expected_code
        assert events == [
            "warmup:generate-fails",
            "generate:generate-fails",
            "close:generate-fails",
        ]
        assert "SENSITIVE" not in repr(probe)
        assert "SENSITIVE" not in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("source_name", "function_name", "expected_code"),
    [
        (
            "/diagnostic/session.py",
            "_ensure_botguard_service_sync",
            "restarted_profile_probe_generate_botguard_failed",
        ),
        (
            r"C:\diagnostic\session.py",
            "_capture_template_sync",
            "restarted_profile_probe_generate_template_capture_failed",
        ),
        (
            "/diagnostic/capture.py",
            "_ensure_template",
            "restarted_profile_probe_generate_template_capture_failed",
        ),
        (
            "/diagnostic/session.py",
            "_generate_snapshot_sync",
            "restarted_profile_probe_generate_snapshot_failed",
        ),
        (
            "/diagnostic/wire_codec.py",
            "modify_body",
            "restarted_profile_probe_generate_body_rewrite_failed",
        ),
        (
            "/diagnostic/models.py",
            "parse_text_output",
            "restarted_profile_probe_generate_response_parse_failed",
        ),
        (
            "/diagnostic/unrelated.py",
            "generate_content",
            "restarted_profile_probe_generate_client_other_failed",
        ),
        (
            "/diagnostic/not_session.py",
            "_ensure_botguard_service_sync",
            "restarted_profile_probe_generate_client_other_failed",
        ),
        (
            "/diagnostic/session.py",
            "ensure_botguard_service_sync",
            "restarted_profile_probe_generate_client_other_failed",
        ),
    ],
)
def test_generic_generate_traceback_uses_only_exact_static_origin_codes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    source_name: str,
    function_name: str,
    expected_code: str,
) -> None:
    async def scenario() -> None:
        reads: list[str] = []
        events: list[str] = []
        generate_calls: list[dict[str, Any]] = []
        module_guard = _DiagnosticReadGuard(reads)
        local_guard = _DiagnosticReadGuard(reads)
        error = _UnreadableGenerateError(reads)
        origin = _compiled_traceback_origin(
            source_name=source_name,
            function_name=function_name,
            module_guard=module_guard,
        )
        generate_content = _compiled_generate_entry(
            origin=origin,
            error=error,
            local_guard=local_guard,
            calls=generate_calls,
            module_guard=module_guard,
        )
        factory_calls = 0

        class OriginClient:
            async def warmup(self) -> None:
                events.append("warmup")

            async def close(self) -> None:
                events.append("close")

        client = OriginClient()
        client.generate_content = generate_content  # type: ignore[attr-defined]

        def factory(_context: ProfileProbeContext) -> OriginClient:
            nonlocal factory_calls
            factory_calls += 1
            return client

        probe = RestartedProfileProbe(rounds=2, client_factory=factory)

        assert await probe(_context(tmp_path)) is False
        assert probe.last_failure_code == expected_code
        assert factory_calls == 1
        assert len(generate_calls) == 1
        assert events == ["warmup", "close"]
        assert reads == []
        assert "SENSITIVE_GENERATE_EXCEPTION_SENTINEL" not in caplog.text

    asyncio.run(scenario())


def test_generate_traceback_requires_exact_client_entry_anchor(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        reads: list[str] = []
        origin = _compiled_traceback_origin(
            source_name="/diagnostic/session.py",
            function_name="_generate_snapshot_sync",
            module_guard=_DiagnosticReadGuard(reads),
        )
        error = _UnreadableGenerateError(reads)
        local_guard = _DiagnosticReadGuard(reads)

        class UnanchoredClient(FakeClient):
            async def generate_content(self, **kwargs: Any) -> SimpleNamespace:
                self.events.append(f"generate:{self.name}")
                self.generate_kwargs = kwargs
                return origin(error, local_guard)

        events: list[str] = []
        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: UnanchoredClient(
                "unanchored",
                events,
            ),
        )

        assert await probe(_context(tmp_path)) is False
        assert (
            probe.last_failure_code
            == "restarted_profile_probe_generate_client_other_failed"
        )
        assert events == [
            "warmup:unanchored",
            "generate:unanchored",
            "close:unanchored",
        ]
        assert reads == []

    asyncio.run(scenario())


def test_deepest_exact_generate_origin_wins(tmp_path: Path) -> None:
    async def scenario() -> None:
        reads: list[str] = []
        module_guard = _DiagnosticReadGuard(reads)
        namespace = {"__name__": module_guard}
        exec(
            compile(
                "def _ensure_botguard_service_sync(error, local_guard):\n"
                "    guarded_local = local_guard\n"
                "    raise error\n"
                "def _capture_template_sync(error, local_guard):\n"
                "    return _ensure_botguard_service_sync(error, local_guard)\n",
                "/diagnostic/session.py",
                "exec",
            ),
            namespace,
        )
        calls: list[dict[str, Any]] = []
        generate_content = _compiled_generate_entry(
            origin=namespace["_capture_template_sync"],
            error=_UnreadableGenerateError(reads),
            local_guard=_DiagnosticReadGuard(reads),
            calls=calls,
            module_guard=module_guard,
        )

        class Client:
            async def warmup(self) -> None:
                return None

            async def close(self) -> None:
                return None

        Client.generate_content = staticmethod(generate_content)  # type: ignore[attr-defined]

        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: Client(),
        )

        assert await probe(_context(tmp_path)) is False
        assert (
            probe.last_failure_code
            == "restarted_profile_probe_generate_botguard_failed"
        )
        assert len(calls) == 1
        assert reads == []

    asyncio.run(scenario())


def test_generate_traceback_rejects_traceback_like_objects_without_access() -> None:
    reads: list[str] = []

    class HostileTraceback:
        def __getattribute__(self, name: str):
            reads.append(name)
            raise AssertionError("traceback-like object was accessed")

    assert (
        RestartedProfileProbe._generate_traceback_failure_code(
            HostileTraceback()
        )
        == "restarted_profile_probe_generate_client_other_failed"
    )
    assert reads == []


def test_failure_code_resets_on_next_success_and_is_read_only(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        context = _context(tmp_path)
        clients = [
            FakeClient("empty", events, text=""),
            FakeClient("success", events),
        ]
        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: clients.pop(0),
        )

        assert await probe(context) is False
        assert probe.last_failure_code == "restarted_profile_probe_empty_output"
        assert probe.last_cleanup_succeeded is True
        assert await probe(context) is True
        assert probe.last_failure_code is None
        assert probe.last_cleanup_succeeded is True
        with pytest.raises(AttributeError):
            probe.last_failure_code = "SENSITIVE_OVERRIDE"  # type: ignore[misc]
        with pytest.raises(AttributeError):
            probe.last_cleanup_succeeded = True  # type: ignore[misc]

    asyncio.run(scenario())


def test_operation_failure_precedes_cleanup_failure_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: FakeClient(
                "double-failure",
                events,
                generate_error=RuntimeError("SENSITIVE_OPERATION_SENTINEL"),
                close_error=RuntimeError("SENSITIVE_CLEANUP_SENTINEL"),
            ),
        )

        assert await probe(_context(tmp_path)) is False
        assert (
            probe.last_failure_code
            == "restarted_profile_probe_generate_client_other_failed"
        )
        assert probe.last_cleanup_succeeded is False
        assert events.count("close:double-failure") == 1

    asyncio.run(scenario())


def test_empty_output_fails_and_closes_without_starting_another_round(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        events: list[str] = []
        calls = 0

        def factory(_context: ProfileProbeContext) -> FakeClient:
            nonlocal calls
            calls += 1
            return FakeClient("empty", events, text="   ")

        probe = RestartedProfileProbe(client_factory=factory)
        assert await probe(context) is False
        assert probe.last_failure_code == "restarted_profile_probe_empty_output"
        assert calls == 1
        assert events == ["warmup:empty", "generate:empty", "close:empty"]

    asyncio.run(scenario())


def test_close_failure_is_readiness_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        events: list[str] = []

        def factory(_context: ProfileProbeContext) -> FakeClient:
            return FakeClient(
                "close-fails",
                events,
                close_error=RuntimeError("SENSITIVE_CLOSE_SENTINEL"),
            )

        probe = RestartedProfileProbe(client_factory=factory)
        assert await probe(context) is False
        assert probe.last_failure_code == "restarted_profile_probe_cleanup_failed"
        assert probe.last_cleanup_succeeded is False
        assert events[-1] == "close:close-fails"

    asyncio.run(scenario())


def test_repr_excludes_factory_and_context_secrets(tmp_path: Path) -> None:
    class SecretFactory:
        def __repr__(self) -> str:
            return "SENSITIVE_FACTORY_SENTINEL"

        def __call__(self, _context: ProfileProbeContext) -> FakeClient:
            return FakeClient("unused", [])

    context = _context(tmp_path)
    probe = RestartedProfileProbe(client_factory=SecretFactory())
    rendered = f"{probe!r} {context!r}"

    for secret in (
        "SENSITIVE_FACTORY_SENTINEL",
        "SENSITIVE_FINGERPRINT_SENTINEL",
        "SENSITIVE_PROXY_SENTINEL",
        str(context.auth_file),
        str(context.profile_dir),
    ):
        assert secret not in rendered


def test_reusing_same_client_does_not_satisfy_restart_probe(tmp_path: Path) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        events: list[str] = []
        client = FakeClient("shared", events)

        probe = RestartedProfileProbe(client_factory=lambda _context: client)
        assert await probe(context) is False
        assert probe.last_failure_code == "restarted_profile_probe_duplicate_client"
        assert events.count("close:shared") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("hang_stage", ["warmup", "generate"])
def test_round_deadline_bounds_hanging_runtime_and_closes_once(
    tmp_path: Path,
    hang_stage: str,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        entered = asyncio.Event()
        never = asyncio.Event()
        close_calls = 0

        class HangingClient:
            async def warmup(self) -> None:
                if hang_stage == "warmup":
                    entered.set()
                    await never.wait()

            async def generate_content(self, **_kwargs: Any) -> SimpleNamespace:
                if hang_stage == "generate":
                    entered.set()
                    await never.wait()
                return SimpleNamespace(text="OK")

            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1

        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: HangingClient(),
            round_timeout=0.05,
            close_timeout=0.02,
        )
        started = asyncio.get_running_loop().time()
        assert await probe(context) is False
        assert probe.last_failure_code == "restarted_profile_probe_operation_timeout"
        assert asyncio.get_running_loop().time() - started < 0.2
        assert entered.is_set()
        assert close_calls == 1

    asyncio.run(scenario())


def test_close_deadline_is_part_of_round_bound_and_close_runs_once(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        close_started = asyncio.Event()
        never = asyncio.Event()
        close_calls = 0

        class HangingCloseClient(FakeClient):
            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1
                close_started.set()
                await never.wait()

        client = HangingCloseClient("hanging-close", [])
        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: client,
            round_timeout=0.05,
            close_timeout=0.02,
        )
        started = asyncio.get_running_loop().time()
        assert await probe(context) is False
        assert probe.last_failure_code == "restarted_profile_probe_cleanup_failed"
        assert asyncio.get_running_loop().time() - started < 0.2
        assert close_started.is_set()
        assert close_calls == 1

    asyncio.run(scenario())


def test_zero_close_budget_still_starts_exactly_one_close() -> None:
    async def scenario() -> None:
        close_calls = 0

        class Client:
            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1
                await asyncio.Event().wait()

        assert await _close_client_bounded(Client(), timeout=0.0) is False
        assert close_calls == 1

    asyncio.run(scenario())


def test_close_that_suppresses_cancellation_is_detached_at_deadline() -> None:
    async def scenario() -> None:
        close_calls = 0
        suppressed = asyncio.Event()
        never = asyncio.Event()

        class ResistantClient:
            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    suppressed.set()
                    # Suppress the deadline cancellation.  asyncio.run's final
                    # cancellation will still collect this detached test task.
                    await never.wait()

        started = asyncio.get_running_loop().time()
        assert (
            await _close_client_bounded(
                ResistantClient(),
                timeout=0.01,
            )
            is False
        )
        assert asyncio.get_running_loop().time() - started < 0.05
        assert close_calls == 1
        await asyncio.wait_for(suppressed.wait(), timeout=0.05)

    asyncio.run(scenario())


def test_caller_cancellation_propagates_after_single_bounded_close(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        warmup_started = asyncio.Event()
        never = asyncio.Event()
        close_calls = 0

        class CancelledClient:
            async def warmup(self) -> None:
                warmup_started.set()
                await never.wait()

            async def generate_content(self, **_kwargs: Any) -> SimpleNamespace:
                return SimpleNamespace(text="OK")

            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1

        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: CancelledClient(),
            round_timeout=1.0,
            close_timeout=0.1,
        )
        task = asyncio.create_task(probe(context))
        await asyncio.wait_for(warmup_started.wait(), timeout=0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert close_calls == 1

    asyncio.run(scenario())


def test_cancelled_call_resets_prior_failure_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        warmup_started = asyncio.Event()
        never = asyncio.Event()
        calls = 0

        class HangingClient(FakeClient):
            async def warmup(self) -> None:
                warmup_started.set()
                await never.wait()

        def factory(_context: ProfileProbeContext) -> FakeClient:
            nonlocal calls
            calls += 1
            if calls == 1:
                return FakeClient("empty", [], text="")
            return HangingClient("cancelled", [])

        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=factory,
            round_timeout=1.0,
            close_timeout=0.1,
        )
        assert await probe(context) is False
        assert probe.last_failure_code == "restarted_profile_probe_empty_output"
        assert probe.last_cleanup_succeeded is True

        task = asyncio.create_task(probe(context))
        await asyncio.wait_for(warmup_started.wait(), timeout=0.2)
        assert probe.last_failure_code is None
        assert probe.last_cleanup_succeeded is False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert probe.last_failure_code is None
        assert probe.last_cleanup_succeeded is False

    asyncio.run(scenario())


def test_repeated_caller_cancellation_during_close_waits_and_closes_once(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        context = _context(tmp_path)
        close_started = asyncio.Event()
        release_close = asyncio.Event()
        close_calls = 0

        class SlowCloseClient(FakeClient):
            async def close(self) -> None:
                nonlocal close_calls
                close_calls += 1
                close_started.set()
                await release_close.wait()

        probe = RestartedProfileProbe(
            rounds=1,
            client_factory=lambda _context: SlowCloseClient("slow-close", []),
            round_timeout=1.0,
            close_timeout=0.5,
        )
        task = asyncio.create_task(probe(context))
        await asyncio.wait_for(close_started.wait(), timeout=0.2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert close_calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("kwargs", "error_type"),
    [
        ({"round_timeout": 0}, ValueError),
        ({"round_timeout": float("inf")}, ValueError),
        ({"round_timeout": "120"}, TypeError),
        ({"close_timeout": False}, TypeError),
        ({"close_timeout": 120.0}, ValueError),
    ],
)
def test_probe_rejects_invalid_deadlines(kwargs, error_type) -> None:
    with pytest.raises(error_type):
        RestartedProfileProbe(**kwargs)


def test_probe_default_deadline_contract() -> None:
    probe = RestartedProfileProbe()

    assert probe._max_tokens == 128
    assert probe._round_timeout == DEFAULT_PROFILE_PROBE_ROUND_TIMEOUT
    assert probe._close_timeout == DEFAULT_PROFILE_PROBE_CLOSE_TIMEOUT


def test_probe_failure_code_allowlist_is_fixed_and_public_safe() -> None:
    assert PROFILE_PROBE_FAILURE_CODES == {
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
    assert all(
        code.isascii()
        and code.replace("_", "").isalnum()
        and code[0].isalpha()
        and code == code.casefold()
        and len(code) <= 64
        for code in PROFILE_PROBE_FAILURE_CODES
    )
