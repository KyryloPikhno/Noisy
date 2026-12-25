"""Centralized structured logging.

Every log record of the application is created here and rendered here.

Created: an EventLogger attaches an event name (what happened, as a stable
dotted identifier such as "page.visit") and structured fields to each record,
next to its severity and its human-readable message.

Rendered: TextFormatter and JsonFormatter turn a record into exactly one line
(the text format adds indented lines for a traceback) with an ISO 8601 UTC
timestamp. Redaction happens there too, on what is about to be written, so
it covers every record that reaches the handlers, whichever logger produced
it: the application, the HTTP stack, any other library, Python warnings.

configure_logging installs the handlers: stderr always, a size-rotated file
on request. Standard output is never written to: it belongs to the output of
the command itself (--version, --validate-config, --dry-run, --stats).
"""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import logging.handlers
import math
import os
import sys
import warnings
from collections.abc import Mapping
from types import TracebackType
from typing import Any

from noisy.constants import LOG_FILE_BACKUP_COUNT, LOG_FILE_MAX_BYTES
from noisy.security import REDACTED, is_sensitive_name, printable, redact_text

LOG_FORMATS = ("text", "json")

# The event of a record that was not created by an EventLogger: a message of
# a library or a Python warning.
FOREIGN_EVENT = "log"
# The keys every JSON record has, in this order; "exception" is added to a
# record that carries a traceback. A structured field cannot replace them.
JSON_CORE_KEYS = ("timestamp", "level", "logger", "event", "message")
JSON_RESERVED_KEYS = frozenset((*JSON_CORE_KEYS, "exception"))

# LogRecord attributes carrying the event name and the fields; prefixed, so
# they cannot clash with the attributes another library puts on its records.
_EVENT_ATTRIBUTE = "noisy_event"
_FIELDS_ATTRIBUTE = "noisy_fields"


class EventLogger:
    """
    A named logger whose records all carry an event name and structured
    fields: log.info("page.visit", "Visiting %s", url, url=url, depth=2).

    The event comes first and is not optional, so no record of the
    application goes without one. The message stays what it always was, a
    sentence for a person; the fields repeat its variable parts (and add
    what did not fit in a sentence) for whoever processes the log by program.
    Values that end up in a message or a field must be safe to log as they
    are: these records are also seen by handlers other than those of
    configure_logging (a host application's, a test's).
    """

    def __init__(self, name: str) -> None:
        self._logger = logging.getLogger(name)

    def debug(self, event: str, message: str, /, *args: object, **fields: Any) -> None:
        self._emit(logging.DEBUG, event, message, args, fields)

    def info(self, event: str, message: str, /, *args: object, **fields: Any) -> None:
        self._emit(logging.INFO, event, message, args, fields)

    def warning(self, event: str, message: str, /, *args: object, **fields: Any) -> None:
        self._emit(logging.WARNING, event, message, args, fields)

    def error(self, event: str, message: str, /, *args: object, **fields: Any) -> None:
        self._emit(logging.ERROR, event, message, args, fields)

    def critical(self, event: str, message: str, /, *args: object, exc_info: bool = False, **fields: Any) -> None:
        self._emit(logging.CRITICAL, event, message, args, fields, exc_info=exc_info)

    def _emit(
        self,
        level: int,
        event: str,
        message: str,
        args: tuple[object, ...],
        fields: dict[str, Any],
        *,
        exc_info: bool = False,
    ) -> None:
        # stacklevel 3: the record names the code that called debug(), info()
        # and so on as its origin, not this module
        self._logger.log(
            level,
            message,
            *args,
            exc_info=exc_info,
            stacklevel=3,
            extra={_EVENT_ATTRIBUTE: event, _FIELDS_ATTRIBUTE: fields},
        )


def get_logger(name: str) -> EventLogger:
    """Returns the event logger of a module; pass __name__."""
    return EventLogger(name)


def event_of(record: logging.LogRecord) -> str | None:
    """The event name of a record, or None for a record that was not created
    by an EventLogger."""
    return getattr(record, _EVENT_ATTRIBUTE, None)


def fields_of(record: logging.LogRecord) -> Mapping[str, Any]:
    """The structured fields of a record (none for a foreign record)."""
    return getattr(record, _FIELDS_ATTRIBUTE, None) or {}


def format_timestamp(created: float) -> str:
    """Renders a time.time() value as ISO 8601 in UTC with millisecond
    precision, for example 2026-01-31T09:15:42.123Z, whatever the time zone
    of the machine is."""
    moment = datetime.datetime.fromtimestamp(created, datetime.UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_value(value: Any) -> Any:
    """Turns a field value into something JSON can carry and a log may show:
    text is redacted, containers are walked, a number JSON has no notation
    for (NaN, infinity) becomes null, anything else is logged as its text."""
    if isinstance(value, str):
        return redact_text(value)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(name): _safe_field(str(name), item) for name, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_safe_value(item) for item in value]
    return redact_text(str(value))


def _safe_field(name: str, value: Any) -> Any:
    """The value of a named field: hidden altogether when the name says it
    is a secret, made safe by its content otherwise."""
    return REDACTED if is_sensitive_name(name) else _safe_value(value)


class _RedactingFormatter(logging.Formatter):
    """What both output formats share: the message and the traceback of a
    record, redacted. The record itself is never modified: it may be on its
    way to other handlers."""

    @staticmethod
    def message_of(record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:
            # arguments that do not fit the message, a mistake of the code
            # that logged it: what there is gets logged all the same
            message = f"{record.msg} {record.args}"
        return redact_text(message)

    def traceback_of(self, record: logging.LogRecord) -> str:
        """The traceback and the stack of a record, "" when it has neither."""
        parts = []
        if record.exc_info:
            parts.append(self.formatException(record.exc_info))
        elif record.exc_text:
            # a record that travelled between processes carries the text only
            parts.append(record.exc_text)
        if record.stack_info:
            parts.append(self.formatStack(record.stack_info))
        return redact_text("\n".join(parts))


class TextFormatter(_RedactingFormatter):
    """
    One readable line per record:

        2026-01-31T09:15:42.123Z INFO noisy.crawler page.visit: Visiting https://example.com/

    A record without an event (a library's) has only the logger name before
    the colon. Characters that are not printable are percent-encoded, so a
    message cannot break out of its line; the lines of a traceback follow
    indented, so none of them can pass for the start of a record.
    """

    def format(self, record: logging.LogRecord) -> str:
        event = event_of(record)
        origin = record.name if event is None else f"{record.name} {event}"
        head = f"{format_timestamp(record.created)} {record.levelname} {origin}: {self.message_of(record)}"
        rows = self.traceback_of(record).splitlines()
        return "\n".join([printable(head), *(f"    {printable(row)}" for row in rows)])


class JsonFormatter(_RedactingFormatter):
    """
    One JSON object per record, on a single line of plain ASCII:

        {"timestamp":"2026-01-31T09:15:42.123Z","level":"INFO","logger":"noisy.crawler",
         "event":"page.visit","message":"Visiting https://example.com/","url":"https://example.com/","depth":0}

    The keys of JSON_CORE_KEYS are always present and come first, followed
    by the fields of the event and, for a record with a traceback, by
    "exception". Everything outside ASCII is escaped, control characters
    and line separators included, so a record is one line for every reader.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "timestamp": format_timestamp(record.created),
            "level": record.levelname,
            "logger": record.name,
            "event": event_of(record) or FOREIGN_EVENT,
            "message": self.message_of(record),
        }
        for name, value in fields_of(record).items():
            if name not in JSON_RESERVED_KEYS:
                entry[name] = _safe_field(name, value)
        traceback = self.traceback_of(record)
        if traceback:
            entry["exception"] = traceback
        return json.dumps(entry, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


class _FailSafe(logging.Handler):
    """
    Keeps a log destination that stops working (a full disk, a closed pipe)
    from doing harm. The handlers of the standard library react to a failed
    write by printing a traceback together with the raw record, redacted or
    not, and they do so for every single record. Here the first failure is
    reported in one line, in the format of the log and without the record,
    and the following ones are dropped in silence.
    """

    destination = "stderr"
    # the events that were reported already: each is reported once
    _reported: frozenset[str] = frozenset()

    def handleError(self, record: logging.LogRecord) -> None:
        self.report_once(
            logging.ERROR,
            "logging.write_failed",
            "a log record could not be written to %s (%s); further failures are not reported",
        )

    def report_once(self, level: int, event: str, message: str) -> None:
        """Reports a problem of this destination on stderr, the first time it
        occurs, as a record of its own in the format of the log. To be called
        while the exception that caused the problem is being handled; the
        message is given the destination and the kind of that exception."""
        if event in self._reported:
            return
        self._reported = self._reported | {event}
        error = type(sys.exc_info()[1]).__name__
        notice = logging.makeLogRecord(
            {
                "name": __name__,
                "levelno": level,
                "levelname": logging.getLevelName(level),
                "msg": message,
                "args": (self.destination, error),
                _EVENT_ATTRIBUTE: event,
                _FIELDS_ATTRIBUTE: {"destination": self.destination, "error": error},
            }
        )
        # stderr may be the very thing that broke, or missing altogether
        with contextlib.suppress(Exception):
            sys.stderr.write(self.format(notice) + "\n")


class StderrHandler(_FailSafe, logging.StreamHandler):
    """Writes the log to standard error, one record at a time, unbuffered."""


class LogFileHandler(_FailSafe, logging.handlers.RotatingFileHandler):
    """
    Writes the log to a file that is rotated by size: when the file would
    grow past LOG_FILE_MAX_BYTES it is renamed to FILE.1 (the former FILE.1
    to FILE.2, and so on) and a new file is started. The LOG_FILE_BACKUP_COUNT
    most recent rotated files are kept, older ones are deleted, so the log
    never takes much more than (LOG_FILE_BACKUP_COUNT + 1) * LOG_FILE_MAX_BYTES
    of disk space. The file is opened right away, so a path that cannot be
    written to fails at startup, and it is appended to.

    Rotating means renaming, which the directory of the file must allow. If
    it does not (a file mounted into a container on its own, a file created
    in advance in a directory that belongs to someone else), the file is
    started over each time it is full instead: the log stays bounded and
    goes on, at the price of the records that were in the file.
    """

    def __init__(self, path: str) -> None:
        super().__init__(
            path,
            maxBytes=LOG_FILE_MAX_BYTES,
            backupCount=LOG_FILE_BACKUP_COUNT,
            encoding="utf-8",
            errors="backslashreplace",
        )
        self.destination = printable(path)

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            self.report_once(
                logging.WARNING,
                "logging.rotation_failed",
                "the log file %s could not be rotated (%s): it is started over each time it is full instead, "
                "and the records in it are lost",
            )
            # the file is reopened by the write that follows
            os.truncate(self.baseFilename, 0)


class LoggingSession:
    """
    What configure_logging put in place, to be undone with close() (or by
    leaving a "with" block): the handlers are flushed, closed and removed,
    the root logger gets its former level back, and Python warnings go
    where they went before.
    """

    def __init__(self, handlers: list[logging.Handler], previous_level: int, captures_warnings: bool = False) -> None:
        self._handlers = handlers
        self._previous_level = previous_level
        self._captures_warnings = captures_warnings

    @property
    def installed(self) -> bool:
        """Whether this session's handlers are the ones that write the log;
        False when the logging of the process was left to its owner."""
        return bool(self._handlers)

    def close(self) -> None:
        """Ends the session; closing a session twice is harmless."""
        if not self._handlers:
            return
        root = logging.getLogger()
        if self._captures_warnings:
            logging.captureWarnings(False)
        for handler in self._handlers:
            root.removeHandler(handler)
            # a destination that went away (a closed pipe, a full disk)
            # must not turn a clean shutdown into a crash
            with contextlib.suppress(OSError, ValueError):
                handler.close()
        root.setLevel(self._previous_level)
        self._handlers = []

    def __enter__(self) -> LoggingSession:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.close()


def _warnings_are_captured() -> bool:
    """Whether logging.captureWarnings(True) is in effect already."""
    return getattr(warnings.showwarning, "__module__", None) == logging.__name__


def configure_logging(level: int, log_format: str = "text", log_file: str | None = None) -> LoggingSession:
    """
    Sets up the logging of the process: records of the given level and above,
    of every logger, are written to stderr and, when a log file is given, to
    that file as well, in the given format. Python warnings are routed into
    the log too, so that they are formatted and redacted like the rest.

    As with logging.basicConfig, which does the installing, a root logger
    that already has handlers is left alone: the process then belongs to an
    application that set up its own logging (or to a test runner), and the
    records simply go where that application sends them. The returned
    session tells which of the two happened.

    :param level: the lowest severity to log, as a logging level number
    :param log_format: one of LOG_FORMATS
    :param log_file: path of a log file to write in addition to stderr
    :return: the session to close when the application is done
    :raises OSError: when the log file cannot be opened; nothing is installed
    """
    formatter = JsonFormatter() if log_format == "json" else TextFormatter()
    # the file comes first: if it cannot be opened, nothing was set up yet
    file_handlers = [LogFileHandler(log_file)] if log_file is not None else []
    handlers: list[logging.Handler] = [StderrHandler(), *file_handlers]
    for handler in handlers:
        handler.setFormatter(formatter)

    root = logging.getLogger()
    previous_level = root.level
    logging.basicConfig(level=level, handlers=handlers)
    if not all(handler in root.handlers for handler in handlers):
        for handler in handlers:
            handler.close()
        return LoggingSession([], previous_level)
    # warnings that the host application captures already stay captured
    # when the session ends
    captures_warnings = not _warnings_are_captured()
    logging.captureWarnings(True)
    return LoggingSession(handlers, previous_level, captures_warnings)
