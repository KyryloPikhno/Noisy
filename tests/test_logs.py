"""Tests for the centralized structured logging (noisy.logs) and the
free-text redaction it relies on (noisy.security.redact_text).

Covered here: the redaction rules, ISO 8601 UTC timestamps, the event logger,
the text and JSON formats (one line per record, whatever the content), the
handlers (stderr, the size-rotated file, a destination that stops working)
and the installation on the root logger. The command line side is tested in
test_cli_logging.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import datetime
import io
import json
import logging
import re
import sys
import time
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import requests

import noisy
from noisy import logs
from noisy.exceptions import BlockedRequestError
from noisy.security import REDACTED, is_sensitive_name, redact_text

REPO_ROOT = Path(__file__).resolve().parent.parent

ISO_8601_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
# 2026-01-01T00:00:00.123Z
CREATED = 1767225600.1234


@contextlib.contextmanager
def fresh_root_logger() -> Iterator[logging.Logger]:
    """
    Gives the code under test a root logger without handlers, as in a newly
    started process, and puts the handlers of the test runner back
    afterwards. It has to wrap the code inside the test: pytest attaches its
    own handlers when the test body starts, after every fixture has run.
    """
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    for handler in handlers:
        root.removeHandler(handler)
    root.setLevel(logging.WARNING)
    try:
        yield root
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            handler.close()
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)


def make_record(
    message: str = "hello",
    *args: object,
    name: str = "noisy.test",
    level: int = logging.INFO,
    event: str | None = None,
    fields: dict[str, Any] | None = None,
    exc_info: Any = None,
) -> logging.LogRecord:
    record = logging.LogRecord(name, level, __file__, 1, message, args, exc_info)
    record.created = CREATED
    if event is not None:
        record.noisy_event = event
        record.noisy_fields = fields or {}
    return record


def raised(error: BaseException) -> Any:
    """The exc_info of an exception that was really raised."""
    try:
        raise error
    except type(error):
        return sys.exc_info()


def strict_json(line: str) -> dict[str, Any]:
    """Parses a line the way a strict JSON reader would: NaN and Infinity,
    which Python's parser accepts by default, are errors."""

    def refuse(token: str) -> None:
        raise AssertionError(f"not JSON: {token}")

    parsed = json.loads(line, parse_constant=refuse)
    assert isinstance(parsed, dict)
    return parsed


class TestRedactText:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # URLs: credentials and fragment dropped, query replaced
            ("https://user:pw@example.com/path?token=abc#frag", "https://example.com/path?<redacted>"),
            (
                "see 'https://u:p@h/x?y=1', then (https://h/p#frag).",
                "see 'https://h/x?<redacted>', then (https://h/p).",
            ),
            ("postgres://admin:hunter2@db.internal:5432/app", "postgres://db.internal:5432/app"),
            ("https://user:p@ss@host/x", "https://host/x"),
            (
                "http://[::1]:8080/x?a=1 and http://user@[2606:4700::1111]/",
                "http://[::1]:8080/x?<redacted> and http://[2606:4700::1111]/",
            ),
            # an authority that makes no sense hides the whole URL: these are
            # passwords with an unescaped "/" or "#" in them
            ("https://user:pa/ss@host/x", "https://<redacted>"),
            ("https://user:p#ss@host/, next", "https://<redacted>, next"),
            # a URL quoted in the path of another one (the links of web
            # archives and redirectors) has an authority of its own
            (
                "Visiting http://127.0.0.1:8080/web/2020/https://alice:hunter2@example.org/x",
                "Visiting http://127.0.0.1:8080/web/2020/https://example.org/x",
            ),
            (
                "https://archive.example/save/http://u:p@a.example/x/https://v:q@b.example/y?z=1#f.",
                "https://archive.example/save/http://a.example/x/https://b.example/y?<redacted>.",
            ),
            ("https://proxy.example/fetch/https://user:pa/ss@host/x", "https://proxy.example/fetch/https://<redacted>"),
            # query strings without a URL around them: the HTTP stack's request lines
            (
                'http://a.example:80 "GET /x?secret=1 HTTP/1.1" 200 None',
                'http://a.example:80 "GET /x?<redacted> HTTP/1.1" 200 None',
            ),
            (
                "Incremented Retry for (url='/p?session=zzz'): Retry(total=0)",
                "Incremented Retry for (url='/p?<redacted>'): Retry(total=0)",
            ),
            # name/value pairs
            ("token=abc123, user=bob", "token=<redacted>, user=bob"),
            ('{"access_token":"abc","n":1}', '{"access_token":"<redacted>","n":1}'),
            ("{'password': 'hunter2', 'x': 'y'}", "{'password': '<redacted>', 'x': 'y'}"),
            ('password = "my secret pw" ok', 'password = "<redacted>" ok'),
            (
                "csrftoken=zzz; api-key: K; client_secret=s3",
                "csrftoken=<redacted>; api-key: <redacted>; client_secret=<redacted>",
            ),
            (
                "PASSWD=x Secret_Key=y SessionId=z signature=s",
                "PASSWD=<redacted> Secret_Key=<redacted> SessionId=<redacted> signature=<redacted>",
            ),
            ('token="unterminated secret', "token=<redacted> secret"),
            # bytes literals, escaped quotes, names that go on after the telling part
            ("{'password': b'hunter2', 'n': 1}", "{'password': '<redacted>', 'n': 1}"),
            ('{"password": "hun\\"ter2", "user": "bob"}', '{"password": "<redacted>", "user": "bob"}'),
            ("{'token': 'it\\'s', 'x': 'y'}", "{'token': '<redacted>', 'x': 'y'}"),
            (
                "password2=a password_confirmation=b passcode=1234 ok=1",
                "password2=<redacted> password_confirmation=<redacted> passcode=<redacted> ok=1",
            ),
            # pairs, which is how lists of headers and of form fields are printed
            (
                "[('Authorization', 'Basic dXNlcjpodW50ZXIy'), ('Accept', '*/*')]",
                "[('Authorization', '<redacted>'), ('Accept', '*/*')]",
            ),
            (
                "[(b'cookie', b'sid=S3CRET'), (b'x-api-key', b'k'), (b'accept', b'*/*')]",
                "[(b'cookie', '<redacted>'), (b'x-api-key', '<redacted>'), (b'accept', b'*/*')]",
            ),
            ('("password", "hunter2")', '("password", "<redacted>")'),
            # credential-bearing headers run to the end of their line
            ("Authorization: Bearer abc.def.ghi\nnext line", "Authorization: <redacted>\nnext line"),
            ("Set-Cookie: sid=abc; Path=/; HttpOnly", "Set-Cookie: <redacted>"),
            ("cookies: <RequestsCookieJar[<Cookie sid=S3CRET for example.com/>]>", "cookies: <redacted>"),
            (
                "{'Authorization': 'Basic dXNlcjpwdw==', 'Cookie': 'a=1; b=2', 'X': 'y'}",
                "{'Authorization': '<redacted>', 'Cookie': '<redacted>', 'X': 'y'}",
            ),
            ("got bearer abcdefgh12345678== from cache", "got bearer <redacted> from cache"),
        ],
    )
    def test_sensitive_data_is_removed(self, text: str, expected: str):
        assert redact_text(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "Starting new HTTPS connection (1): wikipedia.org:443",
            'https://www.wikipedia.org:443 "GET /wiki/Main_Page HTTP/1.1" 200 None',
            "Visiting https://en.wikipedia.org/wiki/Portal:Current_events",
            "blocked request to https://blocked.example/?<redacted>: the URL is blacklisted",
            "Rate limited (429) on https://a.example/x?<redacted>, backing off for 1.0s",
            "Root URL refused: blocked request to http://evil.example/%1B[2J?<redacted>: host 'evil.example' refused",
            "configuration error: \"timeout\" must be false or a number of seconds >= 0, got 'abc'",
            "could not read the config file /tmp/a.json: No such file or directory",
            "http://[2606:4700::1111]/x and http://[::1]",
            "file:///etc/hosts, scheme:// and a bare ://",
            "https://medium.example/@user/post and https://web.archive.example/web/2020/http://example.com/",
            "[('Accept', '*/*'), ('Host', 'example.com')] and b'bytes'",
            "really? yes. what?! (why?)",
            "the bearer of bad news",
            "<unparsable URL>",
        ],
    )
    def test_ordinary_text_is_left_alone(self, text: str):
        assert redact_text(text) == text

    @pytest.mark.parametrize(
        "text",
        [
            "https://user:pw@example.com/path?token=abc#frag (see https://h/p?x=1).",
            "{'Authorization': 'Bearer abc.def.ghi', 'Cookie': 'sid=1', 'token': 't'}",
            "Authorization: Bearer abcdefghijkl\ntoken=abc123, password='x y'",
            'GET /p?a=1 HTTP/1.1" then bearer abcdefgh12345678',
            "https://user:pa/ss@host/x?y#z",
            "https://archive.example/web/https://u:p@h/x and https://proxy.example/f/http://u:p/q@h/",
            "{'password': b'hunter2'} [(b'cookie', b'sid=1')] {\"token\": \"a\\\"b\"} password2=x",
        ],
    )
    def test_redacting_twice_changes_nothing(self, text: str):
        # the transport filter and the handlers both redact the same record
        once = redact_text(text)
        assert redact_text(once) == once

    def test_a_question_mark_costs_the_word_behind_it(self):
        # redacting too much is the accepted side to err on
        assert redact_text("what?now") == "what?<redacted>"

    def test_hostile_text_cannot_slow_the_redaction_down(self):
        # every pattern is linear; one that backtracks would need minutes
        # for inputs of this size, on any machine
        size = 100_000
        hostile = [
            "a." * (size // 2),
            "://" * (size // 3),
            "?" + "." * size,
            "?a" * (size // 2),
            "://a@" * (size // 5),
            "://" + "@" * size,
            "://" + ":" * size,
            "://" + "[" * size,
            "token " * (size // 6),
            "token='" * (size // 7),
            "token" + " " * size,
            "token=" + "'" * size,
            "cookie:" * (size // 7),
            "bearer " * (size // 7),
            "bearer" + " " * size,
            "://a/" * (size // 5),
            "://a:b@c/" * (size // 9),
            "token" * (size // 5),
            "password_" * (size // 9),
            "token" + "_" * size + "=x",
            'token="' + '\\"' * (size // 2),
            "token='" + "\\" * size,
            "('token', '" * (size // 11),
            "'cookie'" + " " * size + ",",
        ]
        started = time.perf_counter()
        for text in hostile:
            once = redact_text(text)
            # whatever a second pass does, it never brings anything back
            assert len(redact_text(once)) <= len(once)
        assert time.perf_counter() - started < 30

    @pytest.mark.parametrize(
        "name",
        [
            "password",
            "db_password",
            "access_token",
            "csrftoken",
            "Set-Cookie",
            "Authorization",
            "api_key",
            "X-Api-Key",
            "session_id",
            "client_secret",
            "cookies",
            "passcode",
            "password2",
        ],
    )
    def test_names_of_secrets_are_recognized(self, name: str):
        assert is_sensitive_name(name)

    @pytest.mark.parametrize("name", ["url", "depth", "keys", "reason", "root_urls", "status", "elapsed_seconds"])
    def test_names_of_ordinary_fields_are_not(self, name: str):
        assert not is_sensitive_name(name)


class TestTimestamps:
    def test_timestamps_are_iso_8601_in_utc_with_milliseconds(self):
        assert logs.format_timestamp(0) == "1970-01-01T00:00:00.000Z"
        assert logs.format_timestamp(CREATED) == "2026-01-01T00:00:00.123Z"

    def test_timestamps_parse_back_as_utc(self):
        now = time.time()
        text = logs.format_timestamp(now)
        assert ISO_8601_UTC.fullmatch(text)
        parsed = datetime.datetime.fromisoformat(text)
        assert parsed.utcoffset() == datetime.timedelta(0)
        assert abs(parsed.timestamp() - now) < 0.001

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="the time zone of the process cannot be changed here")
    @pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "America/Los_Angeles", "Asia/Kolkata"])
    def test_timestamps_do_not_depend_on_the_local_time_zone(self, monkeypatch: pytest.MonkeyPatch, zone: str):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        try:
            assert logs.format_timestamp(CREATED) == "2026-01-01T00:00:00.123Z"
            assert logs.TextFormatter().format(make_record()).startswith("2026-01-01T00:00:00.123Z ")
            assert strict_json(logs.JsonFormatter().format(make_record()))["timestamp"] == "2026-01-01T00:00:00.123Z"
        finally:
            monkeypatch.undo()
            time.tzset()


class TestEventLogger:
    def test_a_record_carries_its_event_and_fields(self, caplog: pytest.LogCaptureFixture):
        log = logs.get_logger("noisy.test")
        with caplog.at_level(logging.DEBUG):
            log.info("page.visit", "Visiting %s", "https://example.com/", url="https://example.com/", depth=2)
        (record,) = caplog.records
        assert record.name == "noisy.test"
        assert record.levelno == logging.INFO
        assert record.getMessage() == "Visiting https://example.com/"
        assert logs.event_of(record) == "page.visit"
        assert logs.fields_of(record) == {"url": "https://example.com/", "depth": 2}

    @pytest.mark.parametrize(
        ("method", "level"),
        [
            ("debug", logging.DEBUG),
            ("info", logging.INFO),
            ("warning", logging.WARNING),
            ("error", logging.ERROR),
            ("critical", logging.CRITICAL),
        ],
    )
    def test_each_severity_has_its_method(self, caplog: pytest.LogCaptureFixture, method: str, level: int):
        log = logs.get_logger("noisy.test")
        with caplog.at_level(logging.DEBUG):
            getattr(log, method)("test.event", "a message")
        (record,) = caplog.records
        assert record.levelno == level
        assert logs.event_of(record) == "test.event"
        assert logs.fields_of(record) == {}

    def test_a_record_names_the_code_that_logged_it(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.DEBUG):
            logs.get_logger("noisy.test").warning("test.event", "a message")
        (record,) = caplog.records
        assert record.funcName == "test_a_record_names_the_code_that_logged_it"
        assert record.pathname == __file__

    def test_a_critical_record_can_carry_the_exception_being_handled(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.DEBUG):
            try:
                raise RuntimeError("boom")
            except RuntimeError:
                logs.get_logger("noisy.test").critical("app.crashed", "it broke", exc_info=True, error="RuntimeError")
        (record,) = caplog.records
        assert record.exc_info is not None
        assert record.exc_info[0] is RuntimeError
        assert logs.fields_of(record) == {"error": "RuntimeError"}

    def test_a_field_may_be_named_like_a_parameter(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.DEBUG):
            logs.get_logger("noisy.test").info("test.event", "a message", event="x", message="y", level=1)
        assert logs.fields_of(caplog.records[0]) == {"event": "x", "message": "y", "level": 1}

    def test_records_below_the_level_are_not_created(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING):
            logs.get_logger("noisy.test").info("test.event", "a message")
        assert caplog.records == []

    def test_a_foreign_record_has_no_event_and_no_fields(self):
        record = make_record(name="urllib3.connectionpool")
        assert logs.event_of(record) is None
        assert logs.fields_of(record) == {}

    def test_the_package_logs_under_its_own_name(self, caplog: pytest.LogCaptureFixture):
        # a host application can route or silence "noisy" as a whole
        with caplog.at_level(logging.WARNING):
            noisy.Crawler().set_config(
                {
                    "max_depth": 1,
                    "min_sleep": 0,
                    "max_sleep": 0,
                    "timeout": 1,
                    "root_urls": ["http://example.com/"],
                    "user_agents": ["a"],
                    "surprise": True,
                }
            )
        (record,) = caplog.records
        assert record.name == "noisy.config"
        assert logs.event_of(record) == "config.unknown_keys"
        assert logs.fields_of(record) == {"keys": ["surprise"]}


class TestTextFormat:
    def format(self, record: logging.LogRecord) -> str:
        return logs.TextFormatter().format(record)

    def test_a_record_is_one_line_with_timestamp_level_logger_and_event(self):
        record = make_record("Visiting %s", "https://example.com/", name="noisy.crawler", event="page.visit")
        assert self.format(record) == (
            "2026-01-01T00:00:00.123Z INFO noisy.crawler page.visit: Visiting https://example.com/"
        )

    def test_a_foreign_record_has_no_event(self):
        record = make_record("Starting new HTTPS connection", name="urllib3.connectionpool", level=logging.DEBUG)
        assert self.format(record) == (
            "2026-01-01T00:00:00.123Z DEBUG urllib3.connectionpool: Starting new HTTPS connection"
        )

    def test_fields_are_left_to_the_json_format(self):
        record = make_record("Visiting x", event="page.visit", fields={"url": "x", "depth": 7})
        assert self.format(record).endswith("page.visit: Visiting x")

    def test_the_message_is_redacted(self):
        record = make_record("GET %s failed", "https://user:pw@example.com/a?token=abc", name="some.library")
        line = self.format(record)
        assert line.endswith("some.library: GET https://example.com/a?<redacted> failed")
        assert "pw" not in line
        assert "abc" not in line

    def test_a_message_cannot_break_out_of_its_line(self):
        forged = "done\n2026-01-01T00:00:00.000Z CRITICAL noisy.cli app.crashed: forged\r\x1b[2J\u2028x"
        line = self.format(make_record("%s", forged))
        assert line.splitlines() == [line]
        assert "\x1b" not in line
        assert "done%0A2026-01-01" in line
        assert "%0D%1B[2J%E2%80%A8x" in line

    def test_a_traceback_follows_on_indented_redacted_lines(self):
        error = ValueError("cannot fetch https://user:pw@example.com/a?token=abc\nINJECTED line")
        record = make_record("it broke", level=logging.ERROR, event="app.crashed", exc_info=raised(error))
        head, *rows = self.format(record).split("\n")
        assert head == "2026-01-01T00:00:00.123Z ERROR noisy.test app.crashed: it broke"
        assert rows[0] == "    Traceback (most recent call last):"
        assert rows[-2] == "    ValueError: cannot fetch https://example.com/a?<redacted>"
        assert rows[-1] == "    INJECTED line"
        # nothing but the record itself starts at the beginning of a line
        assert all(row.startswith("    ") for row in rows)
        assert "pw@" not in "\n".join(rows)

    def test_a_stack_is_rendered_like_a_traceback(self):
        record = make_record("where am I")
        record.stack_info = "Stack (most recent call last):\n  File x.py, line 1"
        assert self.format(record).split("\n")[1:] == ["    Stack (most recent call last):", "      File x.py, line 1"]

    def test_a_traceback_that_arrived_as_text_is_kept(self):
        # what a record looks like after travelling through a queue or a socket
        record = make_record("it broke")
        record.exc_text = "Traceback (most recent call last):\nRuntimeError: token=abc"
        assert self.format(record).split("\n")[1:] == [
            "    Traceback (most recent call last):",
            "    RuntimeError: token=<redacted>",
        ]

    def test_arguments_that_do_not_fit_the_message_are_logged_anyway(self):
        record = make_record("%d items at %s", "https://h/x?token=abc", name="some.library")
        line = self.format(record)
        assert "%d items at %s" in line
        assert "https://h/x?<redacted>" in line
        assert "abc" not in line

    def test_formatting_does_not_change_the_record(self):
        record = make_record("GET %s", "https://h/x?token=abc", exc_info=raised(RuntimeError("boom")))
        before = dict(record.__dict__)
        self.format(record)
        logs.JsonFormatter().format(record)
        assert record.__dict__ == before


class TestJsonFormat:
    def format(self, record: logging.LogRecord) -> dict[str, Any]:
        line = logs.JsonFormatter().format(record)
        assert "\n" not in line
        assert line.isascii()
        return strict_json(line)

    def test_a_record_is_one_object_with_the_core_keys_first(self):
        record = make_record(
            "Visiting %s",
            "https://example.com/",
            name="noisy.crawler",
            event="page.visit",
            fields={"url": "https://example.com/", "depth": 2},
        )
        line = logs.JsonFormatter().format(record)
        assert line == (
            '{"timestamp":"2026-01-01T00:00:00.123Z","level":"INFO","logger":"noisy.crawler",'
            '"event":"page.visit","message":"Visiting https://example.com/",'
            '"url":"https://example.com/","depth":2}'
        )
        assert tuple(strict_json(line))[: len(logs.JSON_CORE_KEYS)] == logs.JSON_CORE_KEYS

    def test_a_foreign_record_gets_the_generic_event(self):
        entry = self.format(make_record("Starting new HTTPS connection", name="urllib3.connectionpool"))
        assert entry == {
            "timestamp": "2026-01-01T00:00:00.123Z",
            "level": "INFO",
            "logger": "urllib3.connectionpool",
            "event": logs.FOREIGN_EVENT,
            "message": "Starting new HTTPS connection",
        }

    @pytest.mark.parametrize(
        ("level", "name"),
        [
            (logging.DEBUG, "DEBUG"),
            (logging.INFO, "INFO"),
            (logging.WARNING, "WARNING"),
            (logging.ERROR, "ERROR"),
            (logging.CRITICAL, "CRITICAL"),
        ],
    )
    def test_the_severity_is_the_standard_level_name_in_both_formats(self, level: int, name: str):
        record = make_record(level=level, event="test.event")
        assert self.format(record)["level"] == name
        assert logs.TextFormatter().format(record).split(" ")[1] == name

    def test_field_values_keep_their_json_type(self):
        fields = {
            "count": 3,
            "ratio": 0.5,
            "flag": True,
            "nothing": None,
            "names": ["a", "b"],
            "pair": ("x", 1),
            "nested": {"inner": [1, {"deep": "value"}], 5: "five"},
        }
        entry = self.format(make_record(event="test.event", fields=fields))
        assert entry["count"] == 3
        assert entry["ratio"] == 0.5
        assert entry["flag"] is True
        assert entry["nothing"] is None
        assert entry["names"] == ["a", "b"]
        assert entry["pair"] == ["x", 1]
        assert entry["nested"] == {"inner": [1, {"deep": "value"}], "5": "five"}

    def test_numbers_json_cannot_express_become_null(self):
        fields = {"a": float("inf"), "b": float("-inf"), "c": float("nan"), "d": [float("inf"), 1.5]}
        entry = self.format(make_record(event="test.event", fields=fields))
        assert entry["a"] is None
        assert entry["b"] is None
        assert entry["c"] is None
        assert entry["d"] == [None, 1.5]

    def test_other_values_are_logged_as_text(self):
        fields = {"path": Path("/tmp/x"), "tags": frozenset({"only"}), "error": ValueError("https://u:p@h/?q=1")}
        entry = self.format(make_record(event="test.event", fields=fields))
        assert entry["path"] == "/tmp/x"
        assert entry["tags"] == ["only"]
        assert entry["error"] == "https://h/?<redacted>"

    def test_text_fields_are_redacted(self):
        fields = {"url": "https://user:pw@example.com/a?token=abc#f", "urls": ["/x?key=1"], "note": "password=hunter2"}
        entry = self.format(make_record(event="test.event", fields=fields))
        assert entry["url"] == "https://example.com/a?<redacted>"
        assert entry["urls"] == ["/x?<redacted>"]
        assert entry["note"] == "password=<redacted>"

    def test_fields_named_like_secrets_are_hidden_whatever_they_hold(self):
        fields = {"api_key": "K", "password": 12345, "headers": {"Authorization": "Bearer x", "Accept": "*/*"}}
        entry = self.format(make_record(event="test.event", fields=fields))
        assert entry["api_key"] == REDACTED
        assert entry["password"] == REDACTED
        assert entry["headers"] == {"Authorization": REDACTED, "Accept": "*/*"}

    def test_a_field_cannot_replace_a_core_key(self):
        fields = dict.fromkeys(logs.JSON_RESERVED_KEYS, "spoofed") | {"kept": 1}
        entry = self.format(make_record("the message", event="the.event", fields=fields))
        assert entry == {
            "timestamp": "2026-01-01T00:00:00.123Z",
            "level": "INFO",
            "logger": "noisy.test",
            "event": "the.event",
            "message": "the message",
            "kept": 1,
        }

    def test_the_message_is_redacted(self):
        entry = self.format(make_record("GET %s", "https://user:pw@example.com/a?token=abc", name="some.library"))
        assert entry["message"] == "GET https://example.com/a?<redacted>"

    def test_a_traceback_is_one_redacted_field(self):
        error = ValueError("cannot fetch https://user:pw@example.com/a?token=abc")
        record = make_record("it broke", level=logging.CRITICAL, event="app.crashed", exc_info=raised(error))
        record.stack_info = "Stack (most recent call last):\n  File x.py, line 1"
        entry = self.format(record)
        assert entry["exception"].startswith("Traceback (most recent call last):\n")
        assert "ValueError: cannot fetch https://example.com/a?<redacted>\n" in entry["exception"]
        assert entry["exception"].endswith("Stack (most recent call last):\n  File x.py, line 1")
        assert "pw@" not in entry["exception"]
        assert list(entry)[-1] == "exception"

    def test_a_record_without_a_traceback_has_no_exception_key(self):
        assert "exception" not in self.format(make_record())

    @pytest.mark.parametrize(
        "hostile",
        [
            'line one\nline two\r\n{"level":"CRITICAL","event":"forged"}',
            "next line \x85 line separator \u2028 paragraph separator \u2029 end",
            "escape \x1b[2J\x1b[31m bell \x07 nul \x00 delete \x7f",
            'quotes " and \\ backslashes \\" and \\n literals',
            "lone surrogate \ud800 and \udfff",
            "unicode: ünïcödé, 日本語, 🎉, \u202eright-to-left override",
            "tab\tand\x0bvertical\x0cform feed",
            "",
        ],
    )
    def test_every_record_is_one_line_of_valid_ascii_json(self, hostile: str):
        fields = {"value": hostile, "list": [hostile], "nested": {hostile: hostile}}
        record = make_record("%s", hostile, event="test.event", fields=fields, exc_info=raised(RuntimeError(hostile)))
        line = logs.JsonFormatter().format(record)
        assert line.splitlines() == [line]
        assert all(" " <= char <= "~" for char in line)
        entry = strict_json(line)
        # nothing is lost: a JSON reader gets the text back as it was logged
        assert entry["message"] == hostile
        assert entry["value"] == hostile
        assert entry["list"] == [hostile]
        assert entry["nested"] == {hostile: hostile}
        assert hostile in entry["exception"]

    def test_arguments_that_do_not_fit_the_message_are_logged_anyway(self):
        entry = self.format(make_record("%d items", "not-a-number", name="some.library"))
        assert entry["message"] == "%d items ('not-a-number',)"


class TestConfigureLogging:
    def test_stderr_gets_a_handler_with_the_text_format_by_default(self, capsys: pytest.CaptureFixture[str]):
        with fresh_root_logger() as root:
            session = logs.configure_logging(logging.INFO)
            assert session.installed
            (handler,) = root.handlers
            assert isinstance(handler, logs.StderrHandler)
            assert isinstance(handler.formatter, logs.TextFormatter)
            assert root.level == logging.INFO
            logs.get_logger("noisy.test").info("test.event", "to stderr")
            session.close()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert re.fullmatch(rf"{ISO_8601_UTC.pattern} INFO noisy\.test test\.event: to stderr\n", captured.err)

    def test_the_json_format_applies_to_every_destination(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        log_file = tmp_path / "noisy.log"
        with fresh_root_logger() as root, logs.configure_logging(logging.DEBUG, "json", str(log_file)):
            stderr_handler, file_handler = root.handlers
            assert isinstance(stderr_handler, logs.StderrHandler)
            assert isinstance(file_handler, logs.LogFileHandler)
            assert isinstance(stderr_handler.formatter, logs.JsonFormatter)
            assert isinstance(file_handler.formatter, logs.JsonFormatter)
            logs.get_logger("noisy.test").debug("test.event", "everywhere", n=1)
        err = capsys.readouterr().err
        assert strict_json(err)["event"] == "test.event"
        assert strict_json(err)["n"] == 1
        # the file holds exactly what stderr got
        assert log_file.read_text(encoding="utf-8") == err

    def test_the_level_decides_what_is_logged(self, capsys: pytest.CaptureFixture[str]):
        log = logs.get_logger("noisy.test")
        with fresh_root_logger(), logs.configure_logging(logging.WARNING):
            log.debug("test.event", "a debug message")
            log.info("test.event", "an info message")
            log.warning("test.event", "a warning message")
            log.error("test.event", "an error message")
        lines = capsys.readouterr().err.splitlines()
        assert [line.split(" ")[1] for line in lines] == ["WARNING", "ERROR"]

    def test_closing_leaves_no_trace(self, tmp_path: Path):
        log_file = tmp_path / "noisy.log"
        with fresh_root_logger() as root:
            root.setLevel(logging.ERROR)
            showwarning = warnings.showwarning
            session = logs.configure_logging(logging.DEBUG, "text", str(log_file))
            file_handler = root.handlers[1]
            assert warnings.showwarning is not showwarning
            session.close()
            assert root.handlers == []
            assert root.level == logging.ERROR
            assert warnings.showwarning is showwarning
            assert file_handler.stream is None  # flushed and closed
            assert not session.installed
            session.close()  # closing twice is harmless
            assert root.level == logging.ERROR

    def test_warnings_that_were_captured_before_stay_captured(self):
        # an application that routes warnings into its logging keeps doing so
        with fresh_root_logger():
            logging.captureWarnings(True)
            try:
                captured = warnings.showwarning
                with logs.configure_logging(logging.INFO):
                    assert warnings.showwarning is captured
                assert warnings.showwarning is captured
            finally:
                logging.captureWarnings(False)
            assert warnings.showwarning is not captured

    def test_a_configured_root_logger_is_left_to_its_owner(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        # logging.basicConfig semantics, as before: an application (or a test
        # runner) that set up logging keeps deciding where records go
        log_file = tmp_path / "noisy.log"
        with fresh_root_logger() as root:
            owner = logging.StreamHandler(io.StringIO())
            root.addHandler(owner)
            root.setLevel(logging.ERROR)
            showwarning = warnings.showwarning
            with logs.configure_logging(logging.DEBUG, "json", str(log_file)) as session:
                assert not session.installed
                assert root.handlers == [owner]
                assert root.level == logging.ERROR
                assert warnings.showwarning is showwarning
                logs.get_logger("noisy.test").error("test.event", "to the owner")
            assert root.handlers == [owner]
            assert root.level == logging.ERROR
            assert owner.stream.getvalue() == "to the owner\n"
        assert capsys.readouterr().err == ""
        assert log_file.read_text(encoding="utf-8") == ""

    def test_a_log_file_that_cannot_be_opened_is_an_error_and_installs_nothing(self, tmp_path: Path):
        with fresh_root_logger() as root:
            with pytest.raises(OSError, match=r"noisy\.log"):
                logs.configure_logging(logging.INFO, "text", str(tmp_path / "missing" / "noisy.log"))
            with pytest.raises(IsADirectoryError):
                logs.configure_logging(logging.INFO, "text", str(tmp_path))
            assert root.handlers == []
            assert root.level == logging.WARNING

    def test_an_existing_log_file_is_appended_to(self, tmp_path: Path):
        log_file = tmp_path / "noisy.log"
        log_file.write_text("an earlier run\n", encoding="utf-8")
        with fresh_root_logger(), logs.configure_logging(logging.INFO, "text", str(log_file)):
            logs.get_logger("noisy.test").info("test.event", "this run")
        earlier, current = log_file.read_text(encoding="utf-8").splitlines()
        assert earlier == "an earlier run"
        assert current.endswith("test.event: this run")

    def test_records_of_other_libraries_are_redacted_on_the_way_out(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        # no filter is attached to this logger: the handlers are what stands
        # between any library and the log
        library = logging.getLogger("some.library.nobody.knows")
        log_file = tmp_path / "noisy.log"
        with fresh_root_logger(), logs.configure_logging(logging.DEBUG, "json", str(log_file)):
            library.debug(
                "fetching %s with %s", "https://user:hunter2@example.com/a?token=abc#f", {"Cookie": "sid=s3cr3t"}
            )
            try:
                raise ConnectionError("https://example.com/b?session=zzz refused, password=hunter2")
            except ConnectionError:
                library.exception("request failed")
        err = capsys.readouterr().err
        first, second = (strict_json(line) for line in err.splitlines())
        assert first["logger"] == "some.library.nobody.knows"
        assert first["event"] == logs.FOREIGN_EVENT
        assert first["message"] == "fetching https://example.com/a?<redacted> with {'Cookie': '<redacted>'}"
        assert "ConnectionError: https://example.com/b?<redacted> refused, password=<redacted>" in second["exception"]
        for output in (err, log_file.read_text(encoding="utf-8")):
            for secret in ("hunter2", "abc", "s3cr3t", "zzz"):
                assert secret not in output

    def test_python_warnings_go_through_the_log(self, capsys: pytest.CaptureFixture[str]):
        with fresh_root_logger(), logs.configure_logging(logging.INFO, "json"), warnings.catch_warnings():
            warnings.simplefilter("always")
            warnings.warn("deprecated: https://user:pw@example.com/?token=abc", UserWarning, stacklevel=1)
        (line,) = capsys.readouterr().err.splitlines()
        entry = strict_json(line)
        assert entry["logger"] == "py.warnings"
        assert entry["level"] == "WARNING"
        assert "UserWarning: deprecated: https://example.com/?<redacted>" in entry["message"]
        assert "pw@" not in line

    def test_the_transport_loggers_redact_at_the_source_as_well(self, caplog: pytest.LogCaptureFixture):
        # for an application that uses the crawler as a library, without the
        # handlers of the command line
        noisy.Crawler().close()
        with caplog.at_level(logging.DEBUG):
            for name in noisy.security.TRANSPORT_LOGGER_NAMES:
                logging.getLogger(name).debug("%s -> %s", "https://u:pw@h/a?token=abc", "Authorization: Bearer xyz")
        assert len(caplog.records) == len(noisy.security.TRANSPORT_LOGGER_NAMES)
        for record in caplog.records:
            assert record.getMessage() == "https://h/a?<redacted> -> Authorization: <redacted>"


class TestLogFileRotation:
    def test_the_defaults_bound_the_disk_space(self, tmp_path: Path):
        handler = logs.LogFileHandler(str(tmp_path / "noisy.log"))
        try:
            assert handler.maxBytes == noisy.constants.LOG_FILE_MAX_BYTES == 10 * 1024 * 1024
            assert handler.backupCount == noisy.constants.LOG_FILE_BACKUP_COUNT == 5
        finally:
            handler.close()

    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    def test_the_file_is_rotated_by_size_and_old_files_are_deleted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], log_format: str
    ):
        max_bytes, backups, records = 2000, 3, 400
        monkeypatch.setattr(logs, "LOG_FILE_MAX_BYTES", max_bytes)
        monkeypatch.setattr(logs, "LOG_FILE_BACKUP_COUNT", backups)
        log_file = tmp_path / "noisy.log"
        log = logs.get_logger("noisy.test")
        with fresh_root_logger(), logs.configure_logging(logging.INFO, log_format, str(log_file)):
            for number in range(records):
                log.info("test.event", "record number %d", number, number=number)

        # bounded retention: the live file and exactly `backups` rotated ones
        files = sorted(path.name for path in tmp_path.iterdir())
        assert files == ["noisy.log", "noisy.log.1", "noisy.log.2", "noisy.log.3"]
        oldest_first = [tmp_path / f"noisy.log.{index}" for index in range(backups, 0, -1)] + [log_file]
        for path in oldest_first:
            assert 0 < path.stat().st_size <= max_bytes

        # no record is ever cut in two by a rotation, and none is lost or
        # repeated between the files that are kept
        lines = [line for path in oldest_first for line in path.read_text(encoding="utf-8").splitlines()]
        if log_format == "json":
            numbers = [strict_json(line)["number"] for line in lines]
        else:
            numbers = [
                int(re.fullmatch(rf"{ISO_8601_UTC.pattern} INFO .*: record number (\d+)", line)[1]) for line in lines
            ]
        assert numbers == list(range(numbers[0], records))
        assert numbers[0] > 0  # the oldest records went with the deleted files
        # stderr is not rotated: it got everything
        assert len(capsys.readouterr().err.splitlines()) == records

    def test_rotated_files_of_an_earlier_run_count_towards_the_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(logs, "LOG_FILE_MAX_BYTES", 500)
        monkeypatch.setattr(logs, "LOG_FILE_BACKUP_COUNT", 2)
        log_file = tmp_path / "noisy.log"
        for _run in range(3):
            with fresh_root_logger(), logs.configure_logging(logging.INFO, "json", str(log_file)):
                for number in range(50):
                    logs.get_logger("noisy.test").info("test.event", "record number %d", number)
        assert sorted(path.name for path in tmp_path.iterdir()) == ["noisy.log", "noisy.log.1", "noisy.log.2"]

    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    def test_a_file_that_cannot_be_renamed_is_started_over_instead(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], log_format: str
    ):
        # a file mounted into a container on its own, or created in advance
        # in a directory that belongs to someone else: no renaming there
        max_bytes, records = 2000, 400
        monkeypatch.setattr(logs, "LOG_FILE_MAX_BYTES", max_bytes)
        log_file = tmp_path / "noisy.log"
        log = logs.get_logger("noisy.test")
        with (
            fresh_root_logger(),
            mock.patch("os.rename", side_effect=PermissionError(13, "Permission denied")),
            logs.configure_logging(logging.INFO, log_format, str(log_file)),
        ):
            for number in range(records):
                log.info("test.event", "record number %d", number, number=number)

        # the log is still bounded, and it goes on: the file holds the
        # latest records, complete
        assert [path.name for path in tmp_path.iterdir()] == ["noisy.log"]
        assert 0 < log_file.stat().st_size <= max_bytes
        numbers = [int(re.search(r"record number (\d+)", line)[1]) for line in log_file.read_text().splitlines()]
        assert numbers == list(range(numbers[0], records))
        assert numbers[0] > 0

        # what was lost is said once, on stderr, which got every record
        lines = capsys.readouterr().err.splitlines()
        assert len(lines) == records + 1
        (notice,) = [line for line in lines if "logging.rotation_failed" in line]
        assert f"the log file {log_file} could not be rotated (PermissionError)" in notice
        if log_format == "json":
            entry = strict_json(notice)
            assert entry["level"] == "WARNING"
            assert entry["logger"] == "noisy.logs"
            assert entry["destination"] == str(log_file)
            assert entry["error"] == "PermissionError"
        else:
            assert notice.split(" ")[1:4] == ["WARNING", "noisy.logs", "logging.rotation_failed:"]

    def test_a_file_that_can_be_neither_rotated_nor_started_over_stays_bounded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        max_bytes, records = 2000, 200
        monkeypatch.setattr(logs, "LOG_FILE_MAX_BYTES", max_bytes)
        log_file = tmp_path / "noisy.log"
        log = logs.get_logger("noisy.test")
        denied = PermissionError(13, "Permission denied")
        with (
            fresh_root_logger(),
            mock.patch("os.rename", side_effect=denied),
            mock.patch("os.truncate", side_effect=denied),
            logs.configure_logging(logging.INFO, "json", str(log_file)),
        ):
            for number in range(records):
                log.info("test.event", "record number %d", number, number=number)
        assert 0 < log_file.stat().st_size <= max_bytes
        entries = [strict_json(line) for line in capsys.readouterr().err.splitlines()]
        events = [entry["event"] for entry in entries]
        # both problems are reported, each once; stderr goes on
        assert events.count("test.event") == records
        assert sorted(set(events) - {"test.event"}) == ["logging.rotation_failed", "logging.write_failed"]
        assert len(events) == records + 2


class BrokenStream(io.StringIO):
    def write(self, text: str) -> int:
        raise OSError(28, "No space left on device")


class TestFailingDestinations:
    def test_a_failed_write_is_reported_once_without_the_record(self, capsys: pytest.CaptureFixture[str]):
        handler = logs.StderrHandler(BrokenStream())
        handler.setFormatter(logs.JsonFormatter())
        for _attempt in range(3):
            handler.handle(make_record("GET %s", "https://user:hunter2@example.com/?token=abc", name="some.library"))
        (line,) = capsys.readouterr().err.splitlines()
        entry = strict_json(line)
        assert entry["level"] == "ERROR"
        assert entry["logger"] == "noisy.logs"
        assert entry["event"] == "logging.write_failed"
        assert entry["destination"] == "stderr"
        assert entry["error"] == "OSError"
        assert "could not be written to stderr (OSError)" in entry["message"]
        # unlike the standard library's report: no traceback, no raw record
        for leaked in ("Traceback", "Logging error", "hunter2", "abc", "example.com"):
            assert leaked not in line

    def test_a_failing_log_file_does_not_stop_the_other_destinations(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        log_file = tmp_path / "noisy.log"
        log = logs.get_logger("noisy.test")
        with fresh_root_logger() as root, logs.configure_logging(logging.INFO, "text", str(log_file)):
            file_handler = root.handlers[1]
            file_handler.stream.close()
            file_handler.stream = BrokenStream()
            log.info("test.event", "first")
            log.info("test.event", "second")
        lines = capsys.readouterr().err.splitlines()
        assert len(lines) == 3
        assert lines[0].endswith("test.event: first")
        assert f"logging.write_failed: a log record could not be written to {log_file} (OSError)" in lines[1]
        assert lines[2].endswith("test.event: second")

    def test_nothing_is_raised_when_stderr_itself_is_gone(self, monkeypatch: pytest.MonkeyPatch):
        handler = logs.StderrHandler(BrokenStream())
        handler.setFormatter(logs.TextFormatter())
        monkeypatch.setattr(sys, "stderr", None)
        handler.handle(make_record())
        monkeypatch.setattr(sys, "stderr", BrokenStream())
        logs.StderrHandler(BrokenStream()).handle(make_record())

    def test_a_destination_that_cannot_be_closed_does_not_fail_the_shutdown(self, capsys: pytest.CaptureFixture[str]):
        class Unclosable(logging.Handler):
            def close(self) -> None:
                super().close()
                raise BrokenPipeError(32, "Broken pipe")

        with fresh_root_logger() as root:
            handlers = [Unclosable(), logs.StderrHandler()]
            for handler in handlers:
                root.addHandler(handler)
            session = logs.LoggingSession(handlers, logging.WARNING)
            session.close()
            assert root.handlers == []
            assert not session.installed


def logged_events() -> dict[str, set[str]]:
    """Every event the package logs, with the names of the fields that are
    given by keyword, read from the source: the first argument of each
    log.debug(), log.info(), ... call, and the event of each notice a log
    handler writes about itself (report_once)."""
    events: dict[str, set[str]] = {}
    for path in sorted((REPO_ROOT / "noisy").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "log":
                event = node.args[0]
            elif node.func.attr == "report_once":
                event = node.args[1]
            else:
                continue
            assert isinstance(event, ast.Constant), f"{path.name}:{node.lineno}: the event must be a literal"
            names = {keyword.arg for keyword in node.keywords if keyword.arg is not None}
            events.setdefault(event.value, set()).update(names - {"exc_info"})
    return events


class TestEventCatalog:
    def test_every_module_logs_through_the_event_logger(self):
        # the standard library's module-level functions log to the root
        # logger without an event: none must be left in the package
        direct = re.compile(r"\blogging\.(debug|info|warning|warn|error|exception|critical|log)\(")
        for path in sorted((REPO_ROOT / "noisy").glob("*.py")):
            assert not direct.search(path.read_text(encoding="utf-8")), f"{path.name} logs without an event"

    def test_event_names_follow_one_convention(self):
        events = logged_events()
        assert len(events) >= 15, "the scan lost its subject"
        assert {"logging.write_failed", "logging.rotation_failed"} <= set(events)
        for event in events:
            assert re.fullmatch(r"[a-z]+(_[a-z]+)*\.[a-z]+(_[a-z]+)*", event), f"{event} is not component.what_happened"
        assert logs.FOREIGN_EVENT not in events

    def test_no_field_is_named_like_a_core_key_or_a_secret(self):
        for event, fields in logged_events().items():
            assert not fields & logs.JSON_RESERVED_KEYS, f"{event} uses a reserved key"
            assert not any(is_sensitive_name(name) for name in fields), f"{event} would be redacted by its field name"

    def test_neither_is_a_field_that_is_not_given_by_keyword(self):
        # the scan of the source sees keywords only; these fields are passed
        # as a mapping: the counters of app.stopped, the cause of a failure,
        # and what a log handler reports about itself
        response = requests.Response()
        response.status_code = 404
        names = {field.name for field in dataclasses.fields(noisy.CrawlStats)} | {"destination", "error"}
        for error in (requests.exceptions.HTTPError(response=response), BlockedRequestError("refused"), MemoryError()):
            names |= set(noisy.crawler._failure_fields(error))
        assert {"requests_sent", "robots_fetches", "error", "status", "reason"} <= names
        assert not names & logs.JSON_RESERVED_KEYS
        assert not any(is_sensitive_name(name) for name in names)

    def test_the_reference_documents_every_event(self):
        reference = (REPO_ROOT / "docs" / "reference.md").read_text(encoding="utf-8")
        for event in [*logged_events(), logs.FOREIGN_EVENT]:
            assert f"| `{event}` |" in reference, f"docs/reference.md does not document the event {event}"
