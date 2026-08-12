import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

_SCRIPT_PATH = (
    Path(__file__).parents[1] / "acceptance" / "verify_remote_concurrency.py"
)
_SPEC = importlib.util.spec_from_file_location(
    "verify_remote_concurrency_for_tests", _SCRIPT_PATH
)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MODULE
_SPEC.loader.exec_module(_MODULE)

AcceptanceError = _MODULE.AcceptanceError
ReadinessSample = _MODULE.ReadinessSample
RequestResult = _MODULE.RequestResult
RoundReport = _MODULE.RoundReport
VerifierConfig = _MODULE.VerifierConfig
build_config = _MODULE.build_config
main = _MODULE.main
normalize_base_url = _MODULE.normalize_base_url
run_round = _MODULE.run_round


class FakeRuntimeService:
    """Offline transport exposing the same sanitized readiness counters."""

    def __init__(
        self,
        *,
        ready: int,
        request_capacity: int,
        response_text: str = "TOP-SECRET-RESPONSE-BODY",
    ) -> None:
        self.ready = ready
        self.request_capacity = request_capacity
        self.response_text = response_text
        self.active = 0
        self.peak = 0
        self.posts = 0
        self._semaphore = asyncio.Semaphore(request_capacity)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ready":
            return httpx.Response(
                200 if self.ready else 503,
                json={
                    "status": "ready" if self.ready else "not_ready",
                    "phase": "ready" if self.ready else "not_ready",
                    "ready_runtimes": self.ready,
                    "managed_runtimes": self.ready,
                    "target_runtimes": self.ready,
                    "in_flight": self.active,
                },
            )
        if request.url.path != "/v1/chat/completions":
            return httpx.Response(404)

        self.posts += 1
        async with self._semaphore:
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                # Long enough for several independent /ready samples while all
                # fake leases are held, but still fast for offline unit tests.
                await asyncio.sleep(0.08)
            finally:
                self.active -= 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": self.response_text,
                        }
                    }
                ]
            },
        )


def _config(*, concurrency: int, api_key: str = "unit-test-api-key") -> VerifierConfig:
    return VerifierConfig(
        base_url="https://example.test",
        api_key=api_key,
        model="unit-test-model",
        concurrency=concurrency,
        timeout=2.0,
        poll_interval=0.005,
        rounds=1,
    )


async def _run_fake(service: FakeRuntimeService, *, concurrency: int):
    transport = httpx.MockTransport(service)
    async with (
        httpx.AsyncClient(transport=transport, timeout=2) as inference_client,
        httpx.AsyncClient(transport=transport, timeout=2) as telemetry_client,
    ):
        return await run_round(
            _config(concurrency=concurrency),
            round_number=1,
            inference_client=inference_client,
            telemetry_client=telemetry_client,
        )


def test_real_overlap_report_requires_server_peak_equal_to_n() -> None:
    async def scenario() -> None:
        service = FakeRuntimeService(ready=4, request_capacity=4)
        report = await _run_fake(service, concurrency=4)
        safe = report.safe_dict()

        assert safe["status"] == "passed"
        assert service.peak == 4
        assert safe["evidence"]["barrier_armed_workers"] == 4
        assert safe["evidence"]["client_common_overlap_ms"] > 0
        assert safe["evidence"]["server_peak_in_flight"] == 4
        assert (
            safe["evidence"][
                "server_full_concurrency_samples_during_common_overlap"
            ]
            >= 1
        )
        assert safe["evidence"]["independent_runtime_evidence"] is True
        assert all(item["result"] == "valid_completion" for item in safe["requests"])

    asyncio.run(scenario())


def test_sequential_server_cannot_pass_even_when_all_client_intervals_overlap() -> None:
    async def scenario() -> None:
        service = FakeRuntimeService(ready=4, request_capacity=1)
        report = await _run_fake(service, concurrency=4)
        safe = report.safe_dict()

        assert service.posts == 4
        assert all(item["http_status"] == 200 for item in safe["requests"])
        # All client timers begin after the synchronized barrier, so queued
        # requests overlap from the client's perspective.  Server telemetry is
        # what prevents this ordinary sequential success from being accepted.
        assert safe["evidence"]["client_common_overlap_ms"] > 0
        assert safe["evidence"]["server_peak_in_flight"] == 1
        assert safe["evidence"]["independent_runtime_evidence"] is False
        assert "server_peak_in_flight_mismatch" in safe["failure_codes"]
        assert safe["status"] == "failed"

    asyncio.run(scenario())


def test_unrelated_peak_outside_request_intersection_is_not_attributed() -> None:
    idle_before = ReadinessSample(0.0, 200, 2, 2, 2, 0)
    idle_after = ReadinessSample(4.0, 200, 2, 2, 2, 0)
    results = (
        RequestResult(1, 1.0, 2.0, 200, "valid_completion"),
        RequestResult(2, 1.1, 2.1, 200, "valid_completion"),
    )
    report = RoundReport(
        round_number=1,
        concurrency=2,
        preflight=idle_before,
        postflight=idle_after,
        results=results,
        telemetry_samples=(
            ReadinessSample(1.5, 200, 2, 2, 2, 1),
            # This full peak happened only after the common request interval;
            # it can represent unrelated traffic and must not prove this run.
            ReadinessSample(3.0, 200, 2, 2, 2, 2),
            idle_after,
        ),
        telemetry_errors=(),
        armed_workers=2,
    )

    safe = report.safe_dict()
    assert safe["evidence"]["server_peak_in_flight"] == 2
    assert safe["evidence"]["client_common_overlap_ms"] > 0
    assert (
        safe["evidence"][
            "server_full_concurrency_samples_during_common_overlap"
        ]
        == 0
    )
    assert safe["evidence"]["independent_runtime_evidence"] is False
    assert "no_server_full_sample_during_common_overlap" in safe["failure_codes"]
    assert safe["status"] == "failed"


def test_preflight_rejects_insufficient_ready_capacity_without_posting() -> None:
    async def scenario() -> None:
        service = FakeRuntimeService(ready=3, request_capacity=3)
        with pytest.raises(AcceptanceError, match="ready_runtimes_below_required"):
            await _run_fake(service, concurrency=4)
        assert service.posts == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "value",
    [
        "http://example.com",
        "https://user:password@example.com",
        "https://example.com?token=secret",
        "ftp://example.com",
    ],
)
def test_base_url_rejects_unsafe_remote_forms(value: str) -> None:
    with pytest.raises(AcceptanceError):
        normalize_base_url(value)


def test_base_url_allows_https_and_loopback_http() -> None:
    assert normalize_base_url("https://example.com/") == "https://example.com"
    assert normalize_base_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"
    assert normalize_base_url("http://[::1]:8080/") == "http://[::1]:8080"


def test_config_requires_environment_values_and_hides_key_from_repr() -> None:
    with pytest.raises(AcceptanceError, match="missing_base_url_environment"):
        build_config(
            base_url=None,
            api_key="secret",
            model="model",
            concurrency=10,
            timeout=30,
            poll_interval=0.05,
            rounds=1,
        )
    with pytest.raises(AcceptanceError, match="missing_api_key_environment"):
        build_config(
            base_url="https://example.com",
            api_key=None,
            model="model",
            concurrency=10,
            timeout=30,
            poll_interval=0.05,
            rounds=1,
        )

    config = build_config(
        base_url="https://example.com/",
        api_key="do-not-print-this-key",
        model="model",
        concurrency=10,
        timeout=30,
        poll_interval=0.05,
        rounds=1,
    )
    assert "do-not-print-this-key" not in repr(config)


def test_safe_report_contains_neither_key_nor_response_body() -> None:
    async def scenario() -> None:
        secret_key = "API-KEY-MUST-NOT-APPEAR"
        secret_body = "RESPONSE-BODY-MUST-NOT-APPEAR"
        service = FakeRuntimeService(
            ready=2,
            request_capacity=2,
            response_text=secret_body,
        )
        transport = httpx.MockTransport(service)
        config = _config(concurrency=2, api_key=secret_key)
        async with (
            httpx.AsyncClient(transport=transport, timeout=2) as inference_client,
            httpx.AsyncClient(transport=transport, timeout=2) as telemetry_client,
        ):
            report = await run_round(
                config,
                round_number=1,
                inference_client=inference_client,
                telemetry_client=telemetry_client,
            )

        serialized = json.dumps(report.safe_dict(), sort_keys=True)
        assert secret_key not in serialized
        assert secret_body not in serialized

    asyncio.run(scenario())


def test_total_request_safety_limit_is_enforced() -> None:
    with pytest.raises(AcceptanceError, match="total_request_limit_exceeded"):
        build_config(
            base_url="https://example.com",
            api_key="secret",
            model="model",
            concurrency=11,
            timeout=30,
            poll_interval=0.05,
            rounds=10,
        )


def test_cli_configuration_failure_is_body_free_and_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AISPLAYGROUND_BASE_URL", raising=False)
    monkeypatch.setenv("AISPLAYGROUND_API_KEY", "CLI-KEY-MUST-NOT-APPEAR")

    assert main([]) == 2
    output = capsys.readouterr().out
    assert "missing_base_url_environment" in output
    assert "CLI-KEY-MUST-NOT-APPEAR" not in output
