"""Structured logging with automatic secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Iterable

_WEBHOOK_REGEX = re.compile(
    r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/[^\s\"'<>]+"
)
_BEARER_REGEX = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_BOT_REGEX = re.compile(r"(Bot\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub Discord webhook URLs, auth headers, and configured secret literals."""
    if not text:
        return text
    sanitized = _WEBHOOK_REGEX.sub("[REDACTED_DISCORD_WEBHOOK]", text)
    sanitized = _BEARER_REGEX.sub(r"\1[REDACTED_TOKEN]", sanitized)
    sanitized = _BOT_REGEX.sub(r"\1[REDACTED_TOKEN]", sanitized)
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts secrets across message, args, and extras."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg, self._secrets)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_secrets(str(v), self._secrets) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(a, self._secrets) if isinstance(a, str) else a
                    for a in record.args
                )
        for key, value in list(record.__dict__.items()):
            if key not in _STANDARD_RECORD_ATTRS and isinstance(value, str):
                record.__dict__[key] = redact_secrets(value, self._secrets)
        return True


class JsonFormatter(logging.Formatter):
    """Single-line JSON log formatter suitable for Railway stdout ingestion."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_secrets(record.getMessage(), self._secrets),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_RECORD_ATTRS and not key.startswith("_"):
                if isinstance(value, str):
                    payload[key] = redact_secrets(value, self._secrets)
                else:
                    payload[key] = value
        if record.exc_info:
            payload["exception"] = redact_secrets(
                self.formatException(record.exc_info), self._secrets
            )
        return json.dumps(payload, default=str)


class RedactingTextFormatter(logging.Formatter):
    """Human-readable formatter with secret scrubbing for local development."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__(fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
        self._secrets = tuple(s for s in secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return redact_secrets(formatted, self._secrets)


def configure_logging(
    level: str = "INFO",
    log_format: str = "json",
    secrets: Iterable[str] = (),
) -> None:
    """Configure root logger and uvicorn loggers with secret redaction."""
    secret_list = tuple(s for s in secrets if s)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(SecretRedactingFilter(secret_list))
    if log_format == "json":
        handler.setFormatter(JsonFormatter(secret_list))
    else:
        handler.setFormatter(RedactingTextFormatter(secret_list))
    root.addHandler(handler)

    # Keep third-party HTTP/scheduler logs quiet and routed through root redaction
    for noisy_logger in ("httpx", "httpcore", "apscheduler", "uvicorn.access"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)
