"""Structured logging configuration for OpenTalk (plan P3.3 §6).

The plan calls for ``structlog``-style structured logs on the key events:
interruptions, state transitions, ``error.code``, and ``judge_latency``.
Rather than pull in a runtime dependency on the ``structlog`` package
(which would touch ``pyproject.toml`` + lockfile + CI), we configure the
stdlib :mod:`logging` package with a JSON formatter. The output is a
stream of single-line JSON records — one per event — consumable by any
log shipper (Vector, Fluent Bit, CloudWatch, …).

Key fields emitted on every record:

* ``ts`` — ISO-8601 UTC timestamp with millisecond precision.
* ``level`` — ``INFO`` / ``WARNING`` / ``ERROR`` / ``DEBUG``.
* ``logger`` — dotted logger name (``opentalk.dispatcher`` etc.).
* ``message`` — the human-readable log message.
* Plus any ``extra=`` kwargs passed to the log call; ``logger.info(...,
  extra={"event": "interrupt", "judge_latency_ms": 12.3})`` lands
  ``event`` and ``judge_latency_ms`` at the top level of the JSON record.

A plain-text fallback formatter is selected when ``OPEN_TALK_LOG_FORMAT=text``
is set, useful for local dev where JSON is noisy. The format is also
overridable test-to-test via ``OPEN_TALK_LOG_FORMAT`` (tests set it to a
suppressed/null handler so log output doesn't pollute pytest output).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any

# Plan P3.3: key event types the spec calls out for explicit logging.
# Kept here as a constant so call sites can reference a single source of
# truth (e.g. ``logger.info("interrupt fired", extra={"event":
# LOG_EVENT_INTERRUPT, ...})``). Documenting them in one place also lets
# a future metrics layer enumerate the event taxonomy trivially.
LOG_EVENT_INTERRUPT: str = "interrupt"
LOG_EVENT_STATE_TRANSITION: str = "state_transition"
LOG_EVENT_ERROR_CODE: str = "error_code"
LOG_EVENT_JUDGE_LATENCY: str = "judge_latency"
LOG_EVENT_RECONNECT: str = "reconnect"
LOG_EVENT_SESSION_LIFECYCLE: str = "session_lifecycle"

_VALID_FORMATS: frozenset[str] = frozenset({"json", "text"})

# Module-level flag so ``configure_logging`` only wires handlers once per
# process (Python's ``logging`` is global; re-configuring adds duplicate
# handlers otherwise).
_CONFIGURED: bool = False


class JSONFormatter(logging.Formatter):
    """Single-line JSON formatter; safe for any log record.

    Unserializable ``extra`` values fall back to ``repr(value)`` so a
    bad payload never crashes the log call.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _iso_utc(record.created),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        # Pull attributes the caller attached via ``extra=`` — everything
        # in ``__dict__`` that isn't a stock LogRecord field.
        stock = set(logging.LogRecord(
            name="", level=0, pathname="", lineno=0,
            msg="", args=None, exc_info=None,
        ).__dict__.keys())
        for key, value in record.__dict__.items():
            if key in stock:
                continue
            payload[key] = _json_safe(value)

        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Readable single-line format for local dev."""

    DEFAULT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

    def __init__(self) -> None:
        super().__init__(fmt=self.DEFAULT_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")


def _iso_utc(epoch: float) -> str:
    """ISO-8601 UTC timestamp with millisecond precision."""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(dt.microsecond / 1000):03d}Z"


def _json_safe(value: Any) -> Any:
    """Coerce ``value`` into something ``json.dumps`` accepts."""
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return repr(value)


def configure_logging(
    *,
    level: str | int | None = None,
    fmt: str | None = None,
    force: bool = False,
) -> None:
    """Configure root logging once per process.

    Parameters
    ----------
    level:
        Logging level; defaults to ``OPEN_TALK_LOG_LEVEL`` env or ``INFO``.
    fmt:
        ``"json"`` (default) or ``"text"``. Env override:
        ``OPEN_TALK_LOG_FORMAT``.
    force:
        Re-apply configuration even if already configured. Useful for
        tests that want to swap formatters.
    """
    global _CONFIGURED
    if _CONFIGURED and not force:
        return

    resolved_level = level if level is not None else os.environ.get(
        "OPEN_TALK_LOG_LEVEL", "INFO"
    )
    resolved_fmt = (fmt or os.environ.get("OPEN_TALK_LOG_FORMAT", "json")).lower()
    if resolved_fmt not in _VALID_FORMATS:
        resolved_fmt = "json"

    handler = logging.StreamHandler(stream=sys.stdout)
    if resolved_fmt == "json":
        handler.setFormatter(JSONFormatter())
    else:
        handler.setFormatter(TextFormatter())

    root = logging.getLogger()
    # ``force=True`` (Py3.8+) detaches existing handlers so re-config
    # doesn't double up. We guard with our own _CONFIGURED flag too so
    # import-time side effects stay predictable.
    logging.basicConfig(level=resolved_level, handlers=[handler], force=True)
    # ``basic_logging`` only adds the handler if no handler exists on root;
    # be defensive and ensure our handler is attached.
    root.handlers = [handler]

    # Quiet down noisy third-party loggers; OpenTalk logs under
    # ``opentalk.*`` and a few ``app.*`` module loggers.
    for noisy in ("uvicorn.access", "uvicorn.error", "asyncio", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True


__all__ = [
    "JSONFormatter",
    "TextFormatter",
    "configure_logging",
    "LOG_EVENT_INTERRUPT",
    "LOG_EVENT_STATE_TRANSITION",
    "LOG_EVENT_ERROR_CODE",
    "LOG_EVENT_JUDGE_LATENCY",
    "LOG_EVENT_RECONNECT",
    "LOG_EVENT_SESSION_LIFECYCLE",
]
