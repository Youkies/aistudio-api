"""Per-request records for diagnosing production behaviour.

The gateway's stdout only shows disconnected lines, so a failure like an
upstream ``400 INVALID_ARGUMENT`` cannot be tied back to the model, the account
that served it, the retry attempt, or the latency it burned.  This module keeps
one structured record per HTTP request, in a bounded ring buffer that the
console can read.

Privacy is the reason the record is metadata-first: prompts and responses are
never stored unless an operator explicitly opts in with
``AISTUDIO_REQUEST_LOG_BODIES``, and even then the payload goes to a 0600 file
under the data volume rather than into the log stream.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ERROR_CHARS = 500
DEFAULT_CAPACITY = 500

_OUTCOMES = ("success", "error", "rate_limited")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clip(value: object, limit: int = MAX_ERROR_CHARS) -> str | None:
    if value is None:
        return None
    text = str(value).replace("\n", " ").strip()
    if not text:
        return None
    return text[:limit]


@dataclass(slots=True)
class RequestRecord:
    """One HTTP request as the operator needs to see it."""

    request_id: str
    started_at: str
    method: str = ""
    path: str = ""
    protocol: str = "other"
    model: str | None = None
    upstream_model: str | None = None
    stream: bool | None = None
    account_id: str | None = None
    attempts: int = 0
    outcome: str | None = None
    status: int | None = None
    # Streaming answers 200 before the upstream call fails, so the two statuses
    # must be kept apart or every stream failure looks like a success.
    upstream_status: int | None = None
    duration_ms: int | None = None
    error_type: str | None = None
    error_message: str | None = None
    usage: dict[str, Any] | None = None
    accounts_tried: list[str] = field(default_factory=list)
    body_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_current_record: ContextVar[RequestRecord | None] = ContextVar(
    "aistudio_request_record", default=None
)


class RequestLog:
    """Bounded, thread-safe ring buffer of finished and in-flight records."""

    def __init__(self, capacity: int = DEFAULT_CAPACITY) -> None:
        self._capacity = max(1, int(capacity))
        self._lock = threading.Lock()
        self._records: list[RequestRecord] = []

    @property
    def capacity(self) -> int:
        return self._capacity

    def append(self, record: RequestRecord) -> None:
        with self._lock:
            self._records.append(record)
            overflow = len(self._records) - self._capacity
            if overflow > 0:
                del self._records[:overflow]

    def snapshot(
        self,
        *,
        limit: int = 100,
        outcome: str | None = None,
        model: str | None = None,
        account_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the newest matching records first."""

        with self._lock:
            records = list(self._records)
        selected: list[dict[str, Any]] = []
        for record in reversed(records):
            if outcome is not None and record.outcome != outcome:
                continue
            if model is not None and record.model != model:
                continue
            if account_id is not None and record.account_id != account_id:
                continue
            selected.append(record.to_dict())
            if len(selected) >= max(1, limit):
                break
        return selected

    def totals(self) -> dict[str, int]:
        with self._lock:
            records = list(self._records)
        totals = {
            "records": len(records),
            "success": 0,
            "error": 0,
            "rate_limited": 0,
            "pending": 0,
        }
        for record in records:
            if record.outcome in _OUTCOMES:
                totals[record.outcome] += 1
            else:
                totals["pending"] += 1
        return totals

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


request_log = RequestLog()


def configure(capacity: int) -> None:
    """Resize the buffer; used by the application lifespan and by tests."""

    global request_log
    request_log = RequestLog(capacity)


# The console polls itself every few seconds; recording that traffic would
# evict the inference records this log exists for.
_IGNORED_PREFIXES = (
    "/admin",
    "/management",
    "/static",
    "/auth",
    "/health",
    "/ready",
    "/stats",
    "/favicon",
)


def is_recorded_path(path: str, method: str = "POST") -> bool:
    if any(path.startswith(prefix) for prefix in _IGNORED_PREFIXES):
        return False
    # Model discovery is not inference; clients call it on every page load.
    if method.upper() == "GET" and ("/models" in path or path.rstrip("/").endswith("/v1")):
        return False
    return True


def start_request(*, method: str, path: str) -> Token:
    """Open a record for the current request and make it the active one."""

    if not is_recorded_path(path, method):
        return _current_record.set(None)
    record = RequestRecord(
        request_id=uuid.uuid4().hex[:16],
        started_at=_utc_now(),
        method=method,
        path=path,
        protocol=_protocol_for(path),
    )
    return _current_record.set(record)


def current_record() -> RequestRecord | None:
    return _current_record.get()


def reset_request(token: Token) -> None:
    try:
        _current_record.reset(token)
    except ValueError:
        # A different context finished first; nothing to unwind here.
        pass


def _protocol_for(path: str) -> str:
    if path.startswith("/v1beta"):
        return "gemini"
    if path.startswith("/v1/messages"):
        return "anthropic"
    if path.startswith("/v1/"):
        return "openai"
    return "other"


def annotate(**fields: Any) -> None:
    """Attach known request facts; unknown fields are ignored."""

    record = _current_record.get()
    if record is None:
        return
    for name, value in fields.items():
        if not hasattr(record, name):
            continue
        try:
            setattr(record, name, value)
        except Exception:
            continue


def record_attempt(account_id: object) -> None:
    """Count one runtime lease, including the ones taken by a rotation."""

    record = _current_record.get()
    if record is None:
        return
    record.attempts += 1
    if isinstance(account_id, str) and account_id:
        record.account_id = account_id
        if account_id not in record.accounts_tried:
            record.accounts_tried.append(account_id)


def record_request_outcome(event: str, *, account_id: str | None = None) -> None:
    """Set the outcome the protocol handler observed."""

    if event not in _OUTCOMES:
        return
    record = _current_record.get()
    if record is None:
        return
    record.outcome = event
    if account_id:
        record.account_id = account_id


def record_upstream(status: object, detail: object = None) -> None:
    """Record the status AI Studio actually returned, before it is translated.

    Called from the single place each transport turns a non-200 into an
    exception, so every protocol gets the same fact without the handlers
    having to agree on it.
    """

    record = _current_record.get()
    if record is None:
        return
    if isinstance(status, int):
        record.upstream_status = status
    message = _clip(detail)
    if message and not record.error_message:
        record.error_message = message


def record_client_error(status: object, detail: object) -> None:
    """Record the error the client was ultimately given.

    Registered once as an exception handler, so every protocol reports its
    failures without each handler having to remember to.
    """

    record = _current_record.get()
    if record is None:
        return
    message: object = detail
    error_type: object = None
    if isinstance(detail, dict):
        message = detail.get("message", detail)
        error_type = detail.get("type")
    if not record.error_message:
        record.error_message = _clip(message)
    if not record.error_type:
        record.error_type = _clip(error_type, 64) or (
            f"http_{status}" if isinstance(status, int) else None
        )


def record_error(exc: BaseException, *, upstream_status: int | None = None) -> None:
    record = _current_record.get()
    if record is None:
        return
    record.error_type = type(exc).__name__
    # The transport records the upstream reason first and it is closer to the
    # cause, so a later generic exception string must not overwrite it.
    if not record.error_message:
        record.error_message = _clip(exc)
    if isinstance(upstream_status, int):
        record.upstream_status = upstream_status


def finish_request(*, status: int | None, duration_ms: int | None) -> None:
    """Close the active record and publish it."""

    record = _current_record.get()
    if record is None:
        return
    if record.status is None:
        record.status = status
    record.duration_ms = duration_ms
    if record.outcome is None and status is not None:
        record.outcome = "success" if status < 400 else "error"
    request_log.append(record)
    _write_sink(record)


_sink_lock = threading.Lock()


def _sink_dir() -> Path | None:
    raw = os.getenv("AISTUDIO_REQUEST_LOG_DIR", "").strip()
    if not raw:
        return None
    return Path(raw)


def _write_sink(record: RequestRecord) -> None:
    """Append one JSON line when a durable sink is configured."""

    directory = _sink_dir()
    if directory is None:
        return
    line = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True)
    day = record.started_at[:10] or "unknown"
    path = directory / f"requests-{day}.jsonl"
    try:
        with _sink_lock:
            directory.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                os.write(descriptor, (line + "\n").encode("utf-8"))
            finally:
                os.close(descriptor)
    except OSError:
        # A full or read-only volume must not take the request down with it.
        return


def bodies_enabled() -> bool:
    return os.getenv("AISTUDIO_REQUEST_LOG_BODIES", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def store_body(kind: str, payload: str) -> str | None:
    """Persist one wire body for debugging; opt-in and owner-only.

    Returns the reference recorded on the request, or ``None`` when body
    capture is disabled or no durable directory is configured.
    """

    if not bodies_enabled():
        return None
    directory = _sink_dir()
    record = _current_record.get()
    if directory is None or record is None:
        return None
    safe_kind = "".join(char for char in kind if char.isalnum() or char in "-_")[:32]
    name = f"body-{record.request_id}-{safe_kind or 'wire'}.json"
    path = directory / "bodies" / name
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(descriptor, payload.encode("utf-8", errors="replace"))
        finally:
            os.close(descriptor)
    except OSError:
        return None
    record.body_ref = name
    return name


__all__ = [
    "DEFAULT_CAPACITY",
    "MAX_ERROR_CHARS",
    "RequestLog",
    "RequestRecord",
    "annotate",
    "bodies_enabled",
    "configure",
    "current_record",
    "finish_request",
    "is_recorded_path",
    "record_attempt",
    "record_client_error",
    "record_error",
    "record_request_outcome",
    "record_upstream",
    "request_log",
    "reset_request",
    "start_request",
    "store_body",
]
