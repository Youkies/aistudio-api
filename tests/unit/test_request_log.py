from __future__ import annotations

import json

import pytest

from aistudio_api.application import request_log as log_module
from aistudio_api.application.request_log import (
    RequestLog,
    annotate,
    finish_request,
    record_attempt,
    record_error,
    record_request_outcome,
    record_upstream,
    reset_request,
    start_request,
)


@pytest.fixture(autouse=True)
def fresh_log(monkeypatch):
    buffer = RequestLog(capacity=10)
    monkeypatch.setattr(log_module, "request_log", buffer)
    monkeypatch.delenv("AISTUDIO_REQUEST_LOG_DIR", raising=False)
    monkeypatch.delenv("AISTUDIO_REQUEST_LOG_BODIES", raising=False)
    return buffer


def _finish(status: int = 200, duration_ms: int = 5) -> None:
    finish_request(status=status, duration_ms=duration_ms)


def test_a_successful_request_is_recorded_end_to_end(fresh_log):
    token = start_request(method="POST", path="/v1/chat/completions")
    annotate(model="gemini-3.6-flash", upstream_model="gemini-3.6-flash", stream=False)
    record_attempt("acc_1")
    record_request_outcome("success", account_id="acc_1")
    _finish()
    reset_request(token)

    (record,) = fresh_log.snapshot()
    assert record["protocol"] == "openai"
    assert record["model"] == "gemini-3.6-flash"
    assert record["outcome"] == "success"
    assert record["status"] == 200
    assert record["attempts"] == 1
    assert record["account_id"] == "acc_1"
    assert record["duration_ms"] == 5


def test_streaming_failure_keeps_client_and_upstream_status_apart(fresh_log):
    """A stream answers 200 first, so a 400 upstream must stay visible."""

    token = start_request(method="POST", path="/v1beta/models/x:streamGenerateContent")
    annotate(model="gemini-3.5-flash", stream=True)
    record_attempt("acc_1")
    record_upstream(400, '[,[3,"Request contains an invalid argument."]]')
    record_error(RuntimeError("HTTP 400"))
    record_request_outcome("error")
    _finish(status=200)
    reset_request(token)

    (record,) = fresh_log.snapshot()
    assert record["protocol"] == "gemini"
    assert record["status"] == 200
    assert record["upstream_status"] == 400
    assert record["outcome"] == "error"
    assert "invalid argument" in record["error_message"]


def test_rotation_records_every_account_the_request_touched(fresh_log):
    token = start_request(method="POST", path="/v1/chat/completions")
    record_attempt("acc_1")
    record_request_outcome("rate_limited", account_id="acc_1")
    record_attempt("acc_2")
    record_request_outcome("success", account_id="acc_2")
    _finish()
    reset_request(token)

    (record,) = fresh_log.snapshot()
    assert record["attempts"] == 2
    assert record["accounts_tried"] == ["acc_1", "acc_2"]
    assert record["account_id"] == "acc_2"
    assert record["outcome"] == "success"


def test_outcome_defaults_from_the_client_status_when_unset(fresh_log):
    token = start_request(method="POST", path="/v1/chat/completions")
    _finish(status=503)
    reset_request(token)

    assert fresh_log.snapshot()[0]["outcome"] == "error"


def test_buffer_is_bounded_and_newest_first(fresh_log):
    for index in range(15):
        token = start_request(method="POST", path=f"/v1/chat/{index}")
        _finish()
        reset_request(token)

    records = fresh_log.snapshot(limit=100)
    assert len(records) == 10
    assert records[0]["path"] == "/v1/chat/14"


def test_snapshot_filters_are_applied(fresh_log):
    for model, outcome in (("a", "success"), ("b", "error"), ("a", "error")):
        token = start_request(method="POST", path="/v1/chat/completions")
        annotate(model=model)
        record_request_outcome(outcome)
        _finish()
        reset_request(token)

    assert len(fresh_log.snapshot(model="a")) == 2
    assert len(fresh_log.snapshot(outcome="error")) == 2
    assert len(fresh_log.snapshot(model="a", outcome="error")) == 1


def test_totals_split_pending_from_finished(fresh_log):
    token = start_request(method="POST", path="/v1/chat/completions")
    record_request_outcome("success")
    _finish()
    reset_request(token)

    assert fresh_log.totals() == {
        "records": 1,
        "success": 1,
        "error": 0,
        "rate_limited": 0,
        "pending": 0,
    }


def test_console_and_probe_traffic_is_not_recorded(fresh_log):
    """Console polling must not evict the inference records this log exists for."""

    for path in ("/admin/requests", "/ready", "/health", "/static/app.js", "/stats"):
        token = start_request(method="GET", path=path)
        annotate(model="should-not-appear")
        _finish()
        reset_request(token)

    assert fresh_log.snapshot() == []

    token = start_request(method="POST", path="/v1/chat/completions")
    _finish()
    reset_request(token)
    assert len(fresh_log.snapshot()) == 1


def test_model_discovery_calls_are_not_recorded(fresh_log):
    for method, path in (("GET", "/v1/models"), ("GET", "/v1beta/models")):
        token = start_request(method=method, path=path)
        _finish()
        reset_request(token)

    assert fresh_log.snapshot() == []

    token = start_request(method="POST", path="/v1beta/models/x:generateContent")
    _finish()
    reset_request(token)
    assert len(fresh_log.snapshot()) == 1


def test_client_error_detail_is_captured_once(fresh_log):
    from aistudio_api.application.request_log import record_client_error

    token = start_request(method="POST", path="/v1/chat/completions")
    record_client_error(400, {"message": "Model is invalid", "type": "invalid_request_error"})
    record_client_error(500, {"message": "later and less specific"})
    _finish(status=400)
    reset_request(token)

    record = fresh_log.snapshot()[0]
    assert record["error_message"] == "Model is invalid"
    assert record["error_type"] == "invalid_request_error"


def test_token_usage_is_attached_when_a_handler_reports_it(fresh_log):
    token = start_request(method="POST", path="/v1/chat/completions")
    annotate(usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    record_request_outcome("success")
    _finish()
    reset_request(token)

    assert fresh_log.snapshot()[0]["usage"]["total_tokens"] == 15


def test_recording_outside_a_request_is_a_no_op():
    annotate(model="x")
    record_attempt("acc_1")
    record_request_outcome("success")
    record_upstream(400)
    record_error(RuntimeError("boom"))
    finish_request(status=200, duration_ms=1)


def test_durable_sink_writes_owner_only_jsonl(tmp_path, monkeypatch, fresh_log):
    monkeypatch.setenv("AISTUDIO_REQUEST_LOG_DIR", str(tmp_path))

    token = start_request(method="POST", path="/v1/chat/completions")
    annotate(model="gemma-4-31b-it")
    record_request_outcome("success")
    _finish()
    reset_request(token)

    (written,) = list(tmp_path.glob("requests-*.jsonl"))
    assert oct(written.stat().st_mode)[-3:] == "600"
    payload = json.loads(written.read_text().strip())
    assert payload["model"] == "gemma-4-31b-it"


def test_bodies_are_not_stored_unless_explicitly_enabled(tmp_path, monkeypatch, fresh_log):
    monkeypatch.setenv("AISTUDIO_REQUEST_LOG_DIR", str(tmp_path))
    token = start_request(method="POST", path="/v1/chat/completions")

    assert log_module.store_body("stream", '["secret-wire"]') is None
    assert not (tmp_path / "bodies").exists()

    monkeypatch.setenv("AISTUDIO_REQUEST_LOG_BODIES", "1")
    name = log_module.store_body("stream", '["secret-wire"]')
    assert name is not None
    stored = tmp_path / "bodies" / name
    assert oct(stored.stat().st_mode)[-3:] == "600"
    assert stored.read_text() == '["secret-wire"]'

    _finish()
    reset_request(token)
    assert fresh_log.snapshot()[0]["body_ref"] == name


def test_a_broken_sink_never_breaks_the_request(tmp_path, monkeypatch, fresh_log):
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    monkeypatch.setenv("AISTUDIO_REQUEST_LOG_DIR", str(blocker))

    token = start_request(method="POST", path="/v1/chat/completions")
    _finish()
    reset_request(token)

    assert len(fresh_log.snapshot()) == 1
