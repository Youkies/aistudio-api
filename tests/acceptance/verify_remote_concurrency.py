#!/usr/bin/env python3
"""Opt-in acceptance test for real, independent remote Playground runtimes.

The verifier deliberately does not run as part of the ordinary test suite.  It
uses a local start barrier to dispatch N low-cost OpenAI-compatible requests,
while independently polling the public ``/ready`` endpoint.  A run passes only
when all requests have a common client-observed lifetime *and* the server
reports exactly N simultaneous runtime leases.  ``RuntimePool`` grants at most
one lease per runtime, so the latter is the evidence that N distinct runtimes
were serving at the same instant; client-side overlap by itself is not enough.

Required environment variables:

* ``AISPLAYGROUND_BASE_URL``
* ``AISPLAYGROUND_API_KEY``

The API key and response bodies are never included in the report or errors.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

import httpx


BASE_URL_ENV = "AISPLAYGROUND_BASE_URL"
API_KEY_ENV = "AISPLAYGROUND_API_KEY"
MODEL_ENV = "AISPLAYGROUND_MODEL"
DEFAULT_MODEL = "gemini-3-flash-preview"
DEFAULT_CONCURRENCY = 10
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.05
MAX_CONCURRENCY = 100
MAX_ROUNDS = 100
MAX_TOTAL_REQUESTS = 100


class AcceptanceError(RuntimeError):
    """Expected, safely reportable verifier failure."""

    def __init__(self, code: str, **safe_details: int | float | str) -> None:
        super().__init__(code)
        self.code = code
        self.safe_details = safe_details


@dataclass(frozen=True, slots=True)
class VerifierConfig:
    base_url: str
    api_key: str = field(repr=False)
    model: str = DEFAULT_MODEL
    concurrency: int = DEFAULT_CONCURRENCY
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS
    rounds: int = 1


@dataclass(frozen=True, slots=True)
class ReadinessSample:
    observed_at: float
    http_status: int
    ready_runtimes: int
    managed_runtimes: int
    target_runtimes: int
    in_flight: int


@dataclass(frozen=True, slots=True)
class RequestResult:
    request_number: int
    started_at: float
    ended_at: float
    http_status: int | None
    result: str

    @property
    def passed(self) -> bool:
        return self.http_status == 200 and self.result == "valid_completion"

    def safe_dict(self) -> dict[str, int | float | str | None]:
        return {
            "request": self.request_number,
            "http_status": self.http_status,
            "duration_ms": _milliseconds(self.ended_at - self.started_at),
            "result": self.result,
        }


@dataclass(frozen=True, slots=True)
class RoundReport:
    round_number: int
    concurrency: int
    preflight: ReadinessSample
    postflight: ReadinessSample
    results: tuple[RequestResult, ...]
    telemetry_samples: tuple[ReadinessSample, ...]
    telemetry_errors: tuple[str, ...]
    armed_workers: int

    def safe_dict(self) -> dict[str, Any]:
        starts = [result.started_at for result in self.results]
        ends = [result.ended_at for result in self.results]
        common_overlap = (
            max(0.0, min(ends) - max(starts)) if starts and ends else 0.0
        )
        common_start = max(starts) if starts else 0.0
        common_end = min(ends) if ends else 0.0
        dispatch_spread = max(starts) - min(starts) if starts else 0.0
        in_flight_values = [sample.in_flight for sample in self.telemetry_samples]
        peak_in_flight = max(in_flight_values, default=0)
        full_samples = [
            sample
            for sample in self.telemetry_samples
            if sample.in_flight == self.concurrency
        ]
        attributed_full_samples = [
            sample
            for sample in full_samples
            if common_start <= sample.observed_at <= common_end
        ]
        full_window = (
            attributed_full_samples[-1].observed_at
            - attributed_full_samples[0].observed_at
            if len(attributed_full_samples) > 1
            else 0.0
        )

        failure_codes: list[str] = []
        if self.armed_workers != self.concurrency:
            failure_codes.append("barrier_not_fully_armed")
        if len(self.results) != self.concurrency:
            failure_codes.append("request_count_mismatch")
        if any(not result.passed for result in self.results):
            failure_codes.append("request_failed_or_invalid")
        if common_overlap <= 0:
            failure_codes.append("no_common_client_overlap")
        if self.preflight.in_flight != 0:
            failure_codes.append("preflight_not_idle")
        if self.postflight.in_flight != 0:
            failure_codes.append("postflight_not_idle")
        if self.preflight.ready_runtimes < self.concurrency:
            failure_codes.append("preflight_capacity_below_required")
        if self.postflight.ready_runtimes < self.concurrency:
            failure_codes.append("postflight_capacity_below_required")
        # Exact equality is intentional.  A value below N proves queuing; a
        # value above N means unrelated traffic contaminated this quiet-window
        # acceptance run, so attribution to these N requests is ambiguous.
        if peak_in_flight != self.concurrency:
            failure_codes.append("server_peak_in_flight_mismatch")
        if not attributed_full_samples:
            failure_codes.append("no_server_full_sample_during_common_overlap")
        if self.telemetry_errors:
            failure_codes.append("readiness_telemetry_error")

        independent_runtime_evidence = (
            peak_in_flight == self.concurrency
            and self.preflight.in_flight == 0
            and self.postflight.in_flight == 0
            and bool(attributed_full_samples)
            and not self.telemetry_errors
        )
        passed = not failure_codes
        return {
            "round": self.round_number,
            "status": "passed" if passed else "failed",
            "concurrency": self.concurrency,
            "capacity": {
                "ready_before": self.preflight.ready_runtimes,
                "ready_after": self.postflight.ready_runtimes,
                "managed_before": self.preflight.managed_runtimes,
                "managed_after": self.postflight.managed_runtimes,
            },
            "requests": [result.safe_dict() for result in self.results],
            "evidence": {
                "barrier_armed_workers": self.armed_workers,
                "dispatch_spread_ms": _milliseconds(dispatch_spread),
                "client_common_overlap_ms": _milliseconds(common_overlap),
                "server_peak_in_flight": peak_in_flight,
                "server_full_concurrency_samples_total": len(full_samples),
                "server_full_concurrency_samples_during_common_overlap": len(
                    attributed_full_samples
                ),
                "server_full_concurrency_window_ms": _milliseconds(full_window),
                "server_telemetry_samples": len(self.telemetry_samples),
                "independent_runtime_evidence": independent_runtime_evidence,
                "basis": "server_in_flight_equals_n_and_one_lease_per_runtime",
            },
            "failure_codes": failure_codes,
        }


def _milliseconds(seconds: float) -> float:
    return round(max(0.0, seconds) * 1000.0, 3)


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_base_url(raw_value: str | None) -> str:
    """Validate a credential-free HTTPS origin (HTTP only for loopback)."""

    value = (raw_value or "").strip()
    if not value:
        raise AcceptanceError("missing_base_url_environment")

    try:
        parsed = urlsplit(value)
        # Accessing .port validates malformed and out-of-range ports.
        _ = parsed.port
    except ValueError:
        raise AcceptanceError("invalid_base_url") from None

    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AcceptanceError("invalid_base_url")
    if parsed.username is not None or parsed.password is not None:
        raise AcceptanceError("base_url_must_not_contain_credentials")
    if parsed.query or parsed.fragment:
        raise AcceptanceError("base_url_must_not_contain_query_or_fragment")
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        raise AcceptanceError("remote_base_url_requires_https")

    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def build_config(
    *,
    base_url: str | None,
    api_key: str | None,
    model: str,
    concurrency: int,
    timeout: float,
    poll_interval: float,
    rounds: int,
) -> VerifierConfig:
    normalized_url = normalize_base_url(base_url)
    normalized_key = (api_key or "").strip()
    if not normalized_key:
        raise AcceptanceError("missing_api_key_environment")
    if "\r" in normalized_key or "\n" in normalized_key:
        raise AcceptanceError("invalid_api_key_environment")

    normalized_model = model.strip()
    if not normalized_model:
        raise AcceptanceError("model_must_not_be_empty")
    if not 1 <= concurrency <= MAX_CONCURRENCY:
        raise AcceptanceError("concurrency_out_of_range")
    if not 1 <= rounds <= MAX_ROUNDS:
        raise AcceptanceError("rounds_out_of_range")
    if concurrency * rounds > MAX_TOTAL_REQUESTS:
        raise AcceptanceError(
            "total_request_limit_exceeded",
            maximum=MAX_TOTAL_REQUESTS,
        )
    if not 1.0 <= timeout <= 600.0:
        raise AcceptanceError("timeout_out_of_range")
    if not 0.005 <= poll_interval <= 1.0:
        raise AcceptanceError("poll_interval_out_of_range")

    return VerifierConfig(
        base_url=normalized_url,
        api_key=normalized_key,
        model=normalized_model,
        concurrency=concurrency,
        timeout=timeout,
        poll_interval=poll_interval,
        rounds=rounds,
    )


def _nonnegative_int(payload: Mapping[str, Any], name: str) -> int:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AcceptanceError("invalid_readiness_payload", field=name)
    return value


async def fetch_readiness(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    probe_id: str,
) -> ReadinessSample:
    """Fetch only sanitized capacity counters from the public endpoint."""

    try:
        response = await client.get(
            f"{base_url}/ready",
            params={"acceptance_probe": probe_id},
            headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise AcceptanceError(
            "readiness_transport_error",
            exception_type=type(exc).__name__,
        ) from None

    if response.status_code not in {200, 503}:
        # Never parse or report an unexpected response body.
        raise AcceptanceError(
            "unexpected_readiness_http_status",
            http_status=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError:
        raise AcceptanceError("invalid_readiness_json") from None
    if not isinstance(payload, Mapping):
        raise AcceptanceError("invalid_readiness_payload")

    return ReadinessSample(
        observed_at=time.monotonic(),
        http_status=response.status_code,
        ready_runtimes=_nonnegative_int(payload, "ready_runtimes"),
        managed_runtimes=_nonnegative_int(payload, "managed_runtimes"),
        target_runtimes=_nonnegative_int(payload, "target_runtimes"),
        in_flight=_nonnegative_int(payload, "in_flight"),
    )


def require_preflight(sample: ReadinessSample, concurrency: int) -> None:
    if sample.http_status != 200 or sample.ready_runtimes < concurrency:
        raise AcceptanceError(
            "ready_runtimes_below_required",
            required=concurrency,
            observed=sample.ready_runtimes,
        )
    if sample.managed_runtimes < concurrency:
        raise AcceptanceError(
            "managed_runtimes_below_required",
            required=concurrency,
            observed=sample.managed_runtimes,
        )
    if sample.in_flight != 0:
        raise AcceptanceError(
            "acceptance_requires_idle_preflight",
            observed_in_flight=sample.in_flight,
        )


def _completion_result(response: httpx.Response) -> str:
    if response.status_code != 200:
        return "http_error"
    try:
        payload = response.json()
    except ValueError:
        return "invalid_json"
    if not isinstance(payload, Mapping):
        return "invalid_completion_shape"
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return "invalid_completion_shape"
    first = choices[0]
    if not isinstance(first, Mapping):
        return "invalid_completion_shape"
    message = first.get("message")
    if not isinstance(message, Mapping):
        return "invalid_completion_shape"
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        return "empty_completion"
    return "valid_completion"


async def _send_request(
    request_number: int,
    client: httpx.AsyncClient,
    config: VerifierConfig,
) -> RequestResult:
    started_at = time.monotonic()
    status: int | None = None
    result = "transport_error"
    try:
        response = await client.post(
            f"{config.base_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": config.model,
                "messages": [{"role": "user", "content": "Reply only OK."}],
                "stream": False,
                "temperature": 0,
                # The upstream Playground can return HTTP 200 with an empty
                # text part at very small budgets.  Match the proven Profile
                # readiness budget so this verifier measures concurrency, not
                # a known 4-token empty-output edge.
                "max_tokens": 128,
            },
            follow_redirects=False,
        )
        status = response.status_code
        result = _completion_result(response)
    except httpx.TimeoutException:
        result = "request_timeout"
    except httpx.HTTPError:
        result = "transport_error"
    except Exception:
        # Keep the report body-free and URL/key-free even for an unexpected
        # client/transport implementation.
        result = "unexpected_client_error"
    ended_at = time.monotonic()
    return RequestResult(
        request_number=request_number,
        started_at=started_at,
        ended_at=ended_at,
        http_status=status,
        result=result,
    )


async def run_round(
    config: VerifierConfig,
    *,
    round_number: int,
    inference_client: httpx.AsyncClient,
    telemetry_client: httpx.AsyncClient,
) -> RoundReport:
    """Execute one synchronized remote acceptance round."""

    preflight = await fetch_readiness(
        telemetry_client,
        config.base_url,
        probe_id=f"round-{round_number}-pre-{time.monotonic_ns()}",
    )
    require_preflight(preflight, config.concurrency)

    release = asyncio.Event()
    all_armed = asyncio.Event()
    monitor_started = asyncio.Event()
    stop_monitor = asyncio.Event()
    armed_lock = asyncio.Lock()
    armed_workers = 0
    telemetry_samples: list[ReadinessSample] = []
    telemetry_errors: list[str] = []

    async def worker(request_number: int) -> RequestResult:
        nonlocal armed_workers
        async with armed_lock:
            armed_workers += 1
            if armed_workers == config.concurrency:
                all_armed.set()
        await release.wait()
        return await _send_request(request_number, inference_client, config)

    async def monitor() -> None:
        sample_number = 0
        while True:
            sample_number += 1
            try:
                sample = await fetch_readiness(
                    telemetry_client,
                    config.base_url,
                    probe_id=(
                        f"round-{round_number}-sample-{sample_number}-"
                        f"{time.monotonic_ns()}"
                    ),
                )
                telemetry_samples.append(sample)
            except AcceptanceError as exc:
                telemetry_errors.append(exc.code)
            finally:
                monitor_started.set()

            if stop_monitor.is_set():
                return
            try:
                await asyncio.wait_for(
                    stop_monitor.wait(), timeout=config.poll_interval
                )
            except asyncio.TimeoutError:
                pass

    workers = [
        asyncio.create_task(worker(index), name=f"acceptance-request-{index}")
        for index in range(1, config.concurrency + 1)
    ]
    monitor_task = asyncio.create_task(monitor(), name="acceptance-readiness-monitor")
    results: Sequence[RequestResult] = ()
    try:
        await asyncio.wait_for(all_armed.wait(), timeout=config.timeout)
        await asyncio.wait_for(monitor_started.wait(), timeout=config.timeout)
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(*workers),
            timeout=config.timeout + 1.0,
        )
    except asyncio.TimeoutError:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise AcceptanceError("round_timeout") from None
    finally:
        stop_monitor.set()
        try:
            await asyncio.wait_for(monitor_task, timeout=max(1.0, config.timeout))
        except asyncio.TimeoutError:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
            telemetry_errors.append("readiness_monitor_stop_timeout")

    # The response can reach the client a few event-loop ticks before ASGI
    # request teardown releases its lease.  Poll for a bounded, quiet
    # postflight sample instead of treating that tiny race as a pass or failure.
    postflight_deadline = time.monotonic() + min(5.0, config.timeout)
    postflight: ReadinessSample | None = None
    postflight_index = 0
    while True:
        postflight_index += 1
        postflight = await fetch_readiness(
            telemetry_client,
            config.base_url,
            probe_id=(
                f"round-{round_number}-post-{postflight_index}-"
                f"{time.monotonic_ns()}"
            ),
        )
        telemetry_samples.append(postflight)
        if postflight.in_flight == 0 or time.monotonic() >= postflight_deadline:
            break
        await asyncio.sleep(config.poll_interval)

    return RoundReport(
        round_number=round_number,
        concurrency=config.concurrency,
        preflight=preflight,
        postflight=postflight,
        results=tuple(results),
        telemetry_samples=tuple(telemetry_samples),
        telemetry_errors=tuple(telemetry_errors),
        armed_workers=armed_workers,
    )


async def run_verification(config: VerifierConfig) -> tuple[dict[str, Any], int]:
    inference_timeout = httpx.Timeout(config.timeout)
    telemetry_timeout = httpx.Timeout(min(10.0, config.timeout))
    inference_limits = httpx.Limits(
        max_connections=config.concurrency,
        max_keepalive_connections=config.concurrency,
    )
    telemetry_limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)

    safe_rounds: list[dict[str, Any]] = []
    async with (
        httpx.AsyncClient(
            timeout=inference_timeout,
            limits=inference_limits,
        ) as inference_client,
        httpx.AsyncClient(
            timeout=telemetry_timeout,
            limits=telemetry_limits,
        ) as telemetry_client,
    ):
        for round_number in range(1, config.rounds + 1):
            report = await run_round(
                config,
                round_number=round_number,
                inference_client=inference_client,
                telemetry_client=telemetry_client,
            )
            safe_report = report.safe_dict()
            safe_rounds.append(safe_report)
            if safe_report["status"] != "passed":
                break

    passed = len(safe_rounds) == config.rounds and all(
        report["status"] == "passed" for report in safe_rounds
    )
    return (
        {
            "status": "passed" if passed else "failed",
            "concurrency": config.concurrency,
            "requested_rounds": config.rounds,
            "completed_rounds": len(safe_rounds),
            "rounds": safe_rounds,
        },
        0 if passed else 1,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify N real overlapping OpenAI-compatible requests and N "
            "simultaneous independent Runtime leases."
        )
    )
    parser.add_argument(
        "-n",
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"simultaneous requests (default: {DEFAULT_CONCURRENCY})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"per-round/request timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS:g})",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help=(
            "seconds between /ready samples "
            f"(default: {DEFAULT_POLL_INTERVAL_SECONDS:g})"
        ),
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=1,
        help="number of consecutive acceptance rounds (default: 1)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get(MODEL_ENV, DEFAULT_MODEL),
        help=f"OpenAI-compatible model (default: ${MODEL_ENV} or {DEFAULT_MODEL})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = build_config(
            base_url=os.environ.get(BASE_URL_ENV),
            api_key=os.environ.get(API_KEY_ENV),
            model=args.model,
            concurrency=args.concurrency,
            timeout=args.timeout,
            poll_interval=args.poll_interval,
            rounds=args.rounds,
        )
        report, exit_code = asyncio.run(run_verification(config))
    except AcceptanceError as exc:
        report = {
            "status": "failed",
            "error": exc.code,
            **exc.safe_details,
        }
        exit_code = 2
    except KeyboardInterrupt:
        report = {"status": "failed", "error": "interrupted"}
        exit_code = 130
    except Exception as exc:
        # Never stringify unexpected exceptions: HTTP client errors may embed a
        # URL and third-party transports may include request headers.
        report = {
            "status": "failed",
            "error": "unexpected_verifier_error",
            "exception_type": type(exc).__name__,
        }
        exit_code = 2

    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
