"""The JSON log format and the request ID helpers, with no database."""

import json
import logging
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from authz.logging import (
    MAX_REQUEST_ID_LENGTH,
    JsonFormatter,
    bind_request_id,
    clean_request_id,
    new_request_id,
    request_id_var,
)

JsonLogs = Callable[[], list[dict[str, Any]]]
logger = logging.getLogger("authz.tests.logging")


def test_every_line_is_json_with_the_standard_fields(json_logs: JsonLogs) -> None:
    with bind_request_id("req-1"):
        logger.info("hello %s", "world")

    [line] = json_logs()
    assert line["msg"] == "hello world"
    assert line["level"] == "INFO"
    assert line["logger"] == "authz.tests.logging"
    assert line["request_id"] == "req-1"
    assert line["thread"] == threading.current_thread().name
    # ISO-8601 in UTC, to the millisecond.
    assert datetime.fromisoformat(line["ts"]).utcoffset() is not None
    assert line["ts"].endswith("+00:00")


def test_extra_fields_become_json_fields_and_uuids_become_strings(
    json_logs: JsonLogs,
) -> None:
    some_id = uuid4()
    logger.info("decided", extra={"authorization_id": some_id, "amount_cents": 125})

    [line] = json_logs()
    assert line["authorization_id"] == str(some_id)
    assert line["amount_cents"] == 125


def test_uvicorns_coloured_copy_of_the_message_is_dropped(json_logs: JsonLogs) -> None:
    logger.info("started", extra={"color_message": "\x1b[1mstarted\x1b[0m"})
    [line] = json_logs()
    assert "color_message" not in line


def test_a_line_outside_any_request_has_a_null_request_id(json_logs: JsonLogs) -> None:
    logger.warning("worker started")
    [line] = json_logs()
    assert line["request_id"] is None


def test_an_exception_is_logged_with_its_traceback(json_logs: JsonLogs) -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("it broke")

    [line] = json_logs()
    assert line["level"] == "ERROR"
    assert "ValueError: boom" in line["exc"]
    assert "Traceback" in line["exc"]


def test_a_message_with_newlines_and_quotes_stays_on_one_line(
    json_logs: JsonLogs,
) -> None:
    # Log injection: a value with a newline must not start a forged line.
    logger.info('evil\n{"level": "ERROR", "msg": "forged"}')
    lines = json_logs()
    assert len(lines) == 1
    assert lines[0]["level"] == "INFO"


def test_the_request_id_is_taken_where_the_line_is_logged(json_logs: JsonLogs) -> None:
    """A thread with no bound ID logs None, not another thread's ID."""
    seen: list[str | None] = []

    def other_thread() -> None:
        logger.info("from the other thread")
        seen.append(request_id_var.get())

    with bind_request_id("main-thread-id"):
        t = threading.Thread(target=other_thread)
        t.start()
        t.join()
        logger.info("from the main thread")

    lines = {line["msg"]: line["request_id"] for line in json_logs()}
    assert lines == {
        "from the other thread": None,
        "from the main thread": "main-thread-id",
    }
    assert seen == [None]


def test_formatter_works_on_a_record_built_by_hand() -> None:
    """A record that skipped the record factory still formats."""
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "m", None, None)
    with bind_request_id("bound"):
        line = json.loads(JsonFormatter().format(record))
    assert line["request_id"] == "bound"


def test_bind_request_id_restores_the_previous_value() -> None:
    assert request_id_var.get() is None
    with bind_request_id("outer"):
        with bind_request_id("inner"):
            assert request_id_var.get() == "inner"
        assert request_id_var.get() == "outer"
    assert request_id_var.get() is None


def test_bind_request_id_restores_even_when_the_block_raises() -> None:
    with pytest.raises(RuntimeError), bind_request_id("doomed"):
        raise RuntimeError
    assert request_id_var.get() is None


def test_new_request_id_is_random_hex() -> None:
    a, b = new_request_id(), new_request_id()
    assert a != b
    assert UUID(hex=a).hex == a
    assert clean_request_id(a) == a


@pytest.mark.parametrize(
    "value",
    [
        "abc",
        "3f9c2e1d-0b7a-4c4e-9d8f-111122223333",
        "01J9ZQ7C4X8V2M5N6P7Q8R9S0T",
        "sim.run-7:attempt_2",
        "x" * MAX_REQUEST_ID_LENGTH,
    ],
)
def test_clean_request_id_accepts_safe_values(value: str) -> None:
    assert clean_request_id(value) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "x" * (MAX_REQUEST_ID_LENGTH + 1),
        "has space",
        "new\nline",
        'quote"d',
        "semi;colon",
        "unicodé",
    ],
)
def test_clean_request_id_refuses_unsafe_values(value: str | None) -> None:
    assert clean_request_id(value) is None


def test_lines_inside_a_sampled_span_carry_its_trace_and_span_ids(
    json_logs: JsonLogs,
) -> None:
    """So a log line leads straight to its trace in Jaeger, and back."""
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider()
    with provider.get_tracer("test").start_as_current_span("request") as span:
        logger.info("inside")
    logger.info("outside")

    inside, outside = json_logs()
    ctx = span.get_span_context()
    assert inside["trace_id"] == format(ctx.trace_id, "032x")
    assert inside["span_id"] == format(ctx.span_id, "016x")
    assert "trace_id" not in outside
    assert "span_id" not in outside


def test_an_unsampled_span_adds_no_trace_id(json_logs: JsonLogs) -> None:
    """It won't be in Jaeger, so a trace_id would point at nothing."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

    provider = TracerProvider(sampler=ALWAYS_OFF)
    with provider.get_tracer("test").start_as_current_span("request"):
        logger.info("inside")
    [line] = json_logs()
    assert "trace_id" not in line
