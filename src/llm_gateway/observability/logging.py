"""JSON console logs with an allowlist; never serialize arbitrary exception text."""

import json
import logging
from datetime import UTC, datetime

FIELDS = {
    "request_id",
    "trace_id",
    "route",
    "provider",
    "status",
    "outcome",
    "error_code",
    "duration_seconds",
    "confirmed_tokens",
    "attempts",
    "usage",
}

EVENT_FIELDS = {
    "budget_settlement_pending reservation_id=%s confirmed_total_tokens=%s": (
        "reservation_id",
        "confirmed_total_tokens",
    ),
    "budget_reconciliation_required reservation_id=%s": ("reservation_id",),
    "budget_reservation_unresolved reservation_id=%s": ("reservation_id",),
    "circuit_feedback_failed request_id=%s": ("request_id",),
    "circuit_feedback_timeout request_id=%s": ("request_id",),
    "rate_limiter_unavailable error_type=%s": ("error_type",),
}


class JsonFormatter(logging.Formatter):
    def format(self, record):
        result = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }
        template = str(record.msg)
        result["event"] = "runtime_log"
        if template == "configuration_invalid":
            result["event"] = template
        if template in EVENT_FIELDS:
            result["event"] = template.split(" ", 1)[0]
            for key, value in zip(EVENT_FIELDS[template], record.args, strict=True):
                result[key] = str(value) if key.endswith("_id") else value
        if template == "%s error_type=%s" and record.name == "llm_gateway.storage.postgres":
            result["event"], result["error_type"] = record.args
        if template in {"gateway_request %s", "gateway_stream %s"}:
            result["event"] = template.split(" ", 1)[0]
            try:
                data = json.loads(record.args[0])
                result.update({key: value for key, value in data.items() if key in FIELDS})
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                result["event"] = "invalid_log_event"
        if record.exc_info:
            result["error_type"] = record.exc_info[0].__name__
        return json.dumps(result, ensure_ascii=True)


LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "llm_gateway.observability.logging.JsonFormatter"}},
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "json",
        }
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "uvicorn": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"level": "INFO"},
        "uvicorn.access": {"handlers": [], "propagate": False},
    },
}
