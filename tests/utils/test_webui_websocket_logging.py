"""Tests for WebUI websocket logging helpers."""

from __future__ import annotations

import logging

from websockets.exceptions import InvalidMessage

from nanobot.webui.websocket_logging import (
    DOUBLE_CLOSE_MESSAGE,
    OPENING_HANDSHAKE_FAILED_MESSAGE,
    UNEXPECTED_INTERNAL_ERROR_MESSAGE,
    WEBSOCKET_DEBUG_ENV,
    WebSocketDoubleCloseFilter,
    WebSocketHandshakeNoiseFilter,
    websockets_server_logger,
)


def _log_record(message: str, exc: BaseException) -> logging.LogRecord:
    return logging.LogRecord(
        name="websockets.server",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=(type(exc), exc, exc.__traceback__),
    )


def test_websocket_handshake_noise_filter_suppresses_disconnects() -> None:
    filter_ = WebSocketHandshakeNoiseFilter()
    wrapped = RuntimeError("wrapped")
    wrapped.__cause__ = BrokenPipeError(32, "Broken pipe")
    empty_handshake = RuntimeError("wrapped")
    empty_handshake.__cause__ = EOFError("connection closed while reading HTTP request line")

    assert not filter_.filter(_log_record(OPENING_HANDSHAKE_FAILED_MESSAGE, BrokenPipeError()))
    assert not filter_.filter(_log_record(OPENING_HANDSHAKE_FAILED_MESSAGE, wrapped))
    assert not filter_.filter(_log_record(OPENING_HANDSHAKE_FAILED_MESSAGE, empty_handshake))


def test_websocket_handshake_noise_filter_suppresses_non_get_probes() -> None:
    """HEAD probes reach the WS port as InvalidMessage wrapping a ValueError."""
    filter_ = WebSocketHandshakeNoiseFilter()
    head_probe = InvalidMessage("did not receive a valid HTTP request")
    head_probe.__cause__ = ValueError("unsupported HTTP method; expected GET; got HEAD")

    assert not filter_.filter(_log_record(OPENING_HANDSHAKE_FAILED_MESSAGE, head_probe))


def test_websocket_handshake_noise_filter_suppresses_malformed_requests() -> None:
    """Port scanners / TLS-to-plain-port probes raise a bare InvalidMessage."""
    filter_ = WebSocketHandshakeNoiseFilter()
    malformed = InvalidMessage("did not receive a valid HTTP request")

    assert not filter_.filter(_log_record(OPENING_HANDSHAKE_FAILED_MESSAGE, malformed))


def test_websocket_handshake_noise_filter_keeps_real_errors() -> None:
    filter_ = WebSocketHandshakeNoiseFilter()

    assert filter_.filter(_log_record(OPENING_HANDSHAKE_FAILED_MESSAGE, RuntimeError("boom")))
    assert filter_.filter(_log_record("connection handler failed", BrokenPipeError()))


def test_double_close_becomes_one_info_sentence(monkeypatch) -> None:
    monkeypatch.delenv(WEBSOCKET_DEBUG_ENV, raising=False)
    record = _log_record(
        UNEXPECTED_INTERNAL_ERROR_MESSAGE,
        AssertionError("assert not self.eof_sent"),
    )

    assert WebSocketDoubleCloseFilter().filter(record)
    assert record.levelno == logging.INFO
    assert record.levelname == "INFO"
    assert record.getMessage() == DOUBLE_CLOSE_MESSAGE
    assert record.exc_info is None
    assert record.exc_text is None


def test_double_close_debug_keeps_the_traceback(monkeypatch) -> None:
    monkeypatch.setenv(WEBSOCKET_DEBUG_ENV, "1")
    record = _log_record(
        UNEXPECTED_INTERNAL_ERROR_MESSAGE,
        AssertionError("assert not self.eof_sent"),
    )

    assert WebSocketDoubleCloseFilter().filter(record)
    assert record.levelno == logging.ERROR
    assert record.getMessage() == UNEXPECTED_INTERNAL_ERROR_MESSAGE
    assert record.exc_info is not None


def test_double_close_filter_preserves_other_errors(monkeypatch) -> None:
    monkeypatch.delenv(WEBSOCKET_DEBUG_ENV, raising=False)
    other_assertion = _log_record(
        UNEXPECTED_INTERNAL_ERROR_MESSAGE,
        AssertionError("assert self.eof_sent"),
    )
    other_message = _log_record(
        OPENING_HANDSHAKE_FAILED_MESSAGE,
        AssertionError("assert not self.eof_sent"),
    )

    filter_ = WebSocketDoubleCloseFilter()
    assert filter_.filter(other_assertion)
    assert filter_.filter(other_message)
    assert other_assertion.levelno == logging.ERROR
    assert other_assertion.exc_info is not None
    assert other_message.levelno == logging.ERROR
    assert other_message.exc_info is not None


def test_double_close_filter_handles_wrapped_assertion(monkeypatch) -> None:
    monkeypatch.delenv(WEBSOCKET_DEBUG_ENV, raising=False)
    wrapped = RuntimeError("wrapped")
    wrapped.__cause__ = AssertionError("assert not self.eof_sent")
    record = _log_record(UNEXPECTED_INTERNAL_ERROR_MESSAGE, wrapped)

    assert WebSocketDoubleCloseFilter().filter(record)
    assert record.getMessage() == DOUBLE_CLOSE_MESSAGE
    assert record.exc_info is None


def test_websockets_server_logger_installs_double_close_filter_once() -> None:
    websockets_server_logger()
    websockets_server_logger()

    filters = logging.getLogger("websockets.server").filters
    assert sum(isinstance(f, WebSocketDoubleCloseFilter) for f in filters) == 1
