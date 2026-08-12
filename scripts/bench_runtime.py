#!/usr/bin/env python3
"""Measure the serving ceiling of the hot runtime pool and per-account quota.

Two numbers are easy to confuse, so this script separates them explicitly:

* **Pool concurrency** is ours.  With ``AISTUDIO_RUNTIME_ACQUIRE_TIMEOUT=0`` any
  request beyond the free slot count is refused immediately with
  ``429 Server is busy``.  That is saturation, not a Google quota.
* **Account quota** is upstream.  A real 429 from AI Studio makes the gateway
  cool the slot for 60s and retry the request on another account (up to three
  attempts), so the client may still see ``200`` while an account was throttled.
  The per-account counters in ``/admin/accounts`` are the only ground truth, so
  this script diffs them across the run.

Only stdlib is used so it can run from any machine that can reach the service.

Examples
--------
Concurrency ceiling on a cheap text model::

    AISTUDIO_API_KEY=... python3 scripts/bench_runtime.py \\
        --base-url https://aisplayground-west.zeabur.app \\
        --model gemma-4-31b-it --mode ramp

Image throughput and per-account quota::

    AISTUDIO_API_KEY=... python3 scripts/bench_runtime.py \\
        --base-url https://aisplayground-west.zeabur.app \\
        --model gemini-3-pro-image --mode soak --concurrency 10 --minutes 10
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

IMAGE_MODEL_HINTS = ("image",)
DEFAULT_LEVELS = "1,2,5,10,12"
CLASS_ORDER = ("ok", "pool_busy", "upstream_quota", "not_ready", "error")


@dataclass
class Attempt:
    outcome: str
    status: int
    seconds: float
    detail: str = ""
    bytes_out: int = 0


@dataclass
class LevelReport:
    concurrency: int
    wall_seconds: float
    attempts: list[Attempt] = field(default_factory=list)
    inflight_peak: int = 0

    def count(self, outcome: str) -> int:
        return sum(1 for attempt in self.attempts if attempt.outcome == outcome)

    @property
    def ok_latencies(self) -> list[float]:
        return [a.seconds for a in self.attempts if a.outcome == "ok"]


def _request(
    url: str,
    *,
    api_key: str | None,
    payload: dict | None = None,
    method: str = "GET",
    timeout: float = 300.0,
) -> tuple[int, object, float]:
    data = None
    headers = {"accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["content-type"] = "application/json"
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)

    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        body = exc.read()
        status = exc.code
    except Exception as exc:  # noqa: BLE001 - network failures are data here
        return 0, str(exc), time.monotonic() - started
    elapsed = time.monotonic() - started
    try:
        return status, json.loads(body.decode("utf-8")), elapsed
    except Exception:  # noqa: BLE001
        return status, body[:400].decode("utf-8", errors="replace"), elapsed


def _detail_message(body: object) -> str:
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("type") or detail)
        if detail is not None:
            return str(detail)
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)
    return str(body)[:200]


def _classify(status: int, body: object) -> tuple[str, str]:
    message = _detail_message(body)
    if status == 200:
        return "ok", ""
    if status == 429:
        # Our own admission refusal says "Server is busy"; anything else with a
        # 429 came from AI Studio after three failed account rotations.
        if "busy" in message.lower():
            return "pool_busy", message
        return "upstream_quota", message
    if status == 503:
        return "not_ready", message
    return "error", f"HTTP {status}: {message}"


def _is_image_model(model: str) -> bool:
    return any(hint in model.lower() for hint in IMAGE_MODEL_HINTS)


def _build_call(args) -> tuple[str, dict]:
    if args.endpoint == "image" or (args.endpoint == "auto" and _is_image_model(args.model)):
        return (
            f"{args.base_url}/v1/images/generations",
            {
                "model": args.model,
                "prompt": args.prompt,
                "size": args.size,
                "n": 1,
            },
        )
    return (
        f"{args.base_url}/v1/chat/completions",
        {
            "model": args.model,
            "messages": [{"role": "user", "content": args.prompt}],
            "max_tokens": args.max_tokens,
        },
    )


def _response_bytes(body: object) -> int:
    if isinstance(body, dict):
        return len(json.dumps(body))
    return len(str(body))


class ReadyWatcher(threading.Thread):
    """Sample ``/ready`` so the real server-side in-flight peak is observed."""

    def __init__(self, base_url: str, interval: float = 0.5) -> None:
        super().__init__(daemon=True)
        self._url = f"{base_url}/ready"
        self._interval = interval
        # Not ``_stop``: that name shadows Thread's own internal _stop().
        self._stop_event = threading.Event()
        self.peak = 0
        self.ready_min: int | None = None

    def run(self) -> None:
        while not self._stop_event.is_set():
            status, body, _ = _request(self._url, api_key=None, timeout=10.0)
            if status in (200, 503) and isinstance(body, dict):
                self.peak = max(self.peak, int(body.get("in_flight", 0)))
                ready = int(body.get("ready_runtimes", 0))
                self.ready_min = ready if self.ready_min is None else min(self.ready_min, ready)
            self._stop_event.wait(self._interval)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=5)


def fetch_accounts(base_url: str, key: str) -> dict[str, dict]:
    status, body, _ = _request(f"{base_url}/admin/accounts", api_key=key, timeout=60.0)
    if status != 200 or not isinstance(body, dict):
        print(f"  ! per-account counters unavailable ({status}: {_detail_message(body)})")
        return {}
    return {
        card["account_id"]: {
            "email": card.get("email") or card["account_id"][:16],
            **(card.get("usage") or {}),
        }
        for card in body.get("accounts", [])
    }


def diff_accounts(before: dict[str, dict], after: dict[str, dict]) -> list[dict]:
    rows: list[dict] = []
    for account_id, now in after.items():
        was = before.get(account_id, {})
        row = {
            "email": now.get("email", account_id[:16]),
            "requests": int(now.get("requests", 0)) - int(was.get("requests", 0)),
            "success": int(now.get("success", 0)) - int(was.get("success", 0)),
            "rate_limited": int(now.get("rate_limited", 0)) - int(was.get("rate_limited", 0)),
            "errors": int(now.get("errors", 0)) - int(was.get("errors", 0)),
        }
        if any(row[key] for key in ("requests", "success", "rate_limited", "errors")):
            rows.append(row)
    rows.sort(key=lambda item: (-item["requests"], item["email"]))
    return rows


def run_level(args, concurrency: int, total: int) -> LevelReport:
    url, payload = _build_call(args)
    watcher = ReadyWatcher(args.base_url)
    watcher.start()
    report = LevelReport(concurrency=concurrency, wall_seconds=0.0)

    def one_call(_index: int) -> Attempt:
        status, body, elapsed = _request(
            url,
            api_key=args.api_key,
            payload=payload,
            method="POST",
            timeout=args.timeout,
        )
        outcome, detail = _classify(status, body)
        return Attempt(
            outcome=outcome,
            status=status,
            seconds=elapsed,
            detail=detail,
            bytes_out=_response_bytes(body) if outcome == "ok" else 0,
        )

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(one_call, index) for index in range(total)]
        for done in as_completed(futures):
            attempt = done.result()
            report.attempts.append(attempt)
            marker = {
                "ok": ".",
                "pool_busy": "B",
                "upstream_quota": "Q",
                "not_ready": "U",
                "error": "E",
            }[attempt.outcome]
            print(marker, end="", flush=True)
    report.wall_seconds = time.monotonic() - started
    watcher.stop()
    report.inflight_peak = watcher.peak
    print()
    return report


def print_level(report: LevelReport) -> None:
    latencies = sorted(report.ok_latencies)
    ok = len(latencies)
    rpm = ok / report.wall_seconds * 60 if report.wall_seconds > 0 else 0.0
    p50 = statistics.median(latencies) if latencies else 0.0
    p95 = latencies[max(0, int(len(latencies) * 0.95) - 1)] if latencies else 0.0
    print(
        f"  concurrency={report.concurrency:<3} sent={len(report.attempts):<4} "
        f"ok={ok:<4} busy429={report.count('pool_busy'):<4} "
        f"quota429={report.count('upstream_quota'):<3} "
        f"503={report.count('not_ready'):<3} err={report.count('error'):<3}"
    )
    print(
        f"      wall={report.wall_seconds:6.1f}s  ok_rpm={rpm:6.2f}  "
        f"p50={p50:6.2f}s  p95={p95:6.2f}s  server_inflight_peak={report.inflight_peak}"
    )
    for outcome in ("upstream_quota", "error", "not_ready"):
        details = {a.detail for a in report.attempts if a.outcome == outcome and a.detail}
        for detail in list(details)[:3]:
            print(f"      {outcome}: {detail[:160]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=os.getenv("AISTUDIO_BASE_URL", "http://localhost:8080"))
    parser.add_argument("--api-key", default=os.getenv("AISTUDIO_API_KEY"))
    parser.add_argument("--console-key", default=os.getenv("AISTUDIO_MANAGEMENT_KEY"),
                        help="Only needed when the API key cannot read /admin/accounts")
    parser.add_argument("--model", default="gemini-3-pro-image")
    parser.add_argument("--mode", choices=("ramp", "soak"), default="ramp")
    parser.add_argument("--endpoint", choices=("auto", "chat", "image"), default="auto")
    parser.add_argument("--levels", default=DEFAULT_LEVELS, help="ramp mode concurrency levels")
    parser.add_argument("--per-level", type=int, default=0,
                        help="requests per ramp level (default: 2x the level)")
    parser.add_argument("--concurrency", type=int, default=10, help="soak mode concurrency")
    parser.add_argument("--requests", type=int, default=60, help="soak mode request budget")
    parser.add_argument("--minutes", type=float, default=0.0, help="soak mode wall-clock budget")
    parser.add_argument("--prompt", default="A single matte ceramic cube on a plain background")
    parser.add_argument("--size", default="1024x1024")
    parser.add_argument("--max-tokens", type=int, default=64)
    parser.add_argument("--timeout", type=float, default=300.0)
    args = parser.parse_args()

    args.base_url = args.base_url.rstrip("/")
    if not args.api_key:
        print("AISTUDIO_API_KEY (or --api-key) is required", file=sys.stderr)
        return 2
    console_key = args.console_key or args.api_key

    status, ready_body, _ = _request(f"{args.base_url}/ready", api_key=None, timeout=15.0)
    print(f"target : {args.base_url}")
    print(f"model  : {args.model}  endpoint={args.endpoint}")
    print(f"ready  : {ready_body}")
    if not isinstance(ready_body, dict) or ready_body.get("ready_runtimes", 0) == 0:
        print("no ready runtime; aborting", file=sys.stderr)
        return 1

    before = fetch_accounts(args.base_url, console_key)
    print(f"accounts with counters before: {len(before)}")
    print()

    if args.mode == "ramp":
        for raw_level in args.levels.split(","):
            level = int(raw_level.strip())
            total = args.per_level or level * 2
            print(f"[ramp] concurrency={level} requests={total}")
            print_level(run_level(args, level, total))
            print()
    else:
        total = args.requests
        if args.minutes > 0:
            print(f"[soak] concurrency={args.concurrency} budget={total} requests / {args.minutes}min")
        else:
            print(f"[soak] concurrency={args.concurrency} budget={total} requests")
        print_level(run_level(args, args.concurrency, total))
        print()

    after = fetch_accounts(args.base_url, console_key)
    rows = diff_accounts(before, after)
    print("per-account delta (ground truth for quota):")
    if not rows:
        print("  (no counter movement; the console key may lack access)")
    else:
        print(f"  {'account':<34} {'req':>5} {'ok':>5} {'429':>5} {'err':>5}")
        for row in rows:
            print(
                f"  {row['email'][:34]:<34} {row['requests']:>5} "
                f"{row['success']:>5} {row['rate_limited']:>5} {row['errors']:>5}"
            )
        throttled = [row for row in rows if row["rate_limited"]]
        print()
        print(f"  accounts touched: {len(rows)}   accounts throttled: {len(throttled)}")
        for row in throttled:
            print(f"  quota signal: {row['email']} served {row['success']} then hit 429 {row['rate_limited']}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
