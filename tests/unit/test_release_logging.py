import json
import logging

from llm_gateway.observability.logging import JsonFormatter


def test_request_log_is_json_with_correlation_and_no_unapproved_fields():
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "",
        0,
        "gateway_request %s",
        (
            json.dumps(
                {
                    "request_id": "request-1",
                    "trace_id": "trace-1",
                    "status": 200,
                    "prompt": "private",
                    "api_key": "secret",
                }
            ),
        ),
        None,
    )
    result = json.loads(JsonFormatter().format(record))
    assert result["request_id"] == "request-1"
    assert result["trace_id"] == "trace-1"
    assert result["status"] == 200
    assert "private" not in str(result) and "secret" not in str(result)


def test_library_exception_and_urls_are_not_serialized():
    error = ValueError("private-password")
    record = logging.LogRecord(
        "httpx",
        logging.ERROR,
        "",
        0,
        "HTTP request %s",
        ("https://secret:password@example.test/?prompt=private",),
        (ValueError, error, None),
    )
    result = json.loads(JsonFormatter().format(record))
    assert result["error_type"] == "ValueError"
    assert "password" not in str(result) and "private" not in str(result)


def test_accounting_error_preserves_reservation_for_reconciliation():
    from uuid import UUID

    rid = UUID("12345678-1234-1234-1234-123456789012")
    record = logging.LogRecord(
        "llm_gateway.budgets.attempt",
        logging.ERROR,
        "",
        0,
        "budget_settlement_pending reservation_id=%s confirmed_total_tokens=%s",
        (rid, 42),
        None,
    )
    result = json.loads(JsonFormatter().format(record))
    assert result["reservation_id"] == str(rid)
    assert result["confirmed_total_tokens"] == 42


def test_unrecognized_literal_message_is_not_exposed():
    record = logging.LogRecord("library", logging.ERROR, "", 0, "private_password", (), None)
    assert "private_password" not in JsonFormatter().format(record)
