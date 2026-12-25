"""Tests for logging as seen from the command line: --log-format and
--log-file, their validation, what goes to stderr and what to stdout, the
behavior of --quiet/--verbose/--log in both formats, redaction end to end,
rotation, and a clean shutdown.

The in-process tests drive noisy.main() with a root logger that has no
handlers, as in a newly started process. The subprocess tests run the real
entry points; where they crawl, they crawl a local server through the
test-only constructor flag, the only way to reach a loopback address.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_integration import LocalSite
from test_logs import ISO_8601_UTC, fresh_root_logger, strict_json

import noisy
from noisy import logs

REPO_ROOT = Path(__file__).resolve().parent.parent

TEXT_RECORD = re.compile(rf"{ISO_8601_UTC.pattern} (DEBUG|INFO|WARNING|ERROR|CRITICAL) \S+( [a-z_]+\.[a-z_]+)?: .*")

# What the crawled pages try to get into the log: query strings, a fragment,
# credentials in a link (which the crawler refuses to follow) and credentials
# of a URL that is quoted in the path of a link (which it does follow).
SECRETS = ("root-s3cret", "page-s3cret", "frag-s3cret", "user-s3cret", "pass-s3cret", "nested-s3cret")
# the kind of link web archives and redirectors are made of
NESTED_LINK = "/web/2020/https://nested-user:nested-s3cret@example.org/x"


def make_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "max_depth": 3,
        "min_sleep": 0,
        "max_sleep": 0,
        "timeout": False,
        "root_urls": ["http://example.com/"],
        "blacklisted_urls": [],
        "user_agents": ["test-agent"],
    }
    config.update(overrides)
    return config


def write_config(tmp_path: Path, **overrides: Any) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(make_config(**overrides)), encoding="utf-8")
    return path


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    return write_config(tmp_path)


@pytest.fixture
def site():
    with LocalSite() as local_site:
        yield local_site


def add_pages_with_secrets(site: LocalSite) -> str:
    """Fills the site with pages that link to each other forever, through
    URLs that carry secrets. Returns the root URL, which carries one too."""
    links = (
        '<a href="/a?session=page-s3cret">a</a> <a href="/b?token=page-s3cret#frag-s3cret">b</a> '
        f'<a href="http://user-s3cret:pass-s3cret@127.0.0.1:1/c">c</a> <a href="{NESTED_LINK}">d</a>'
    )
    for path in ("/?key=root-s3cret", "/a?session=page-s3cret", "/b?token=page-s3cret", NESTED_LINK):
        site.add_page(path, links)
    return site.base_url + "/?key=root-s3cret"


def run_main(argv: list[str], crawl: Any = None) -> None:
    """Runs noisy.main() in a process whose logging is not set up yet, with
    crawl() replaced (by something that returns at once, unless given)."""
    with (
        fresh_root_logger(),
        mock.patch.object(noisy.Crawler, "crawl", crawl or (lambda self: None)),
        mock.patch("noisy.cli.signal.signal"),
    ):
        noisy.main(argv)


def run_real_crawl(argv: list[str]) -> None:
    """Runs noisy.main() with a crawler that may talk to the local test
    server; everything else is the shipped code path."""
    local_crawler = functools.partial(noisy.Crawler, allow_non_public_destinations=True)
    with (
        fresh_root_logger(),
        mock.patch.object(noisy.cli, "Crawler", local_crawler),
        mock.patch("noisy.cli.signal.signal"),
    ):
        noisy.main(argv)


def json_lines(text: str) -> list[dict[str, Any]]:
    """Parses log output of which every line must be one JSON record."""
    lines = text.splitlines()
    assert lines, "nothing was logged"
    return [strict_json(line) for line in lines]


def events(entries: list[dict[str, Any]]) -> list[str]:
    return [entry["event"] for entry in entries]


class TestArguments:
    def parse(self, *argv: str) -> Any:
        return noisy.cli._build_parser().parse_args(["--config", "config.json", *argv])

    def test_the_defaults_are_text_on_stderr_only(self):
        args = self.parse()
        assert args.log_format == "text"
        assert args.log_file is None

    @pytest.mark.parametrize(("value", "expected"), [("text", "text"), ("json", "json"), ("JSON", "json")])
    def test_log_format_accepts_text_and_json(self, value: str, expected: str):
        assert self.parse("--log-format", value).log_format == expected

    @pytest.mark.parametrize("value", ["xml", "", "jsonl", "text,json"])
    def test_an_unknown_log_format_is_a_usage_error(self, capsys: pytest.CaptureFixture[str], value: str):
        with pytest.raises(SystemExit) as exc_info:
            self.parse("--log-format", value)
        assert exc_info.value.code == noisy.EXIT_USAGE
        err = capsys.readouterr().err
        assert "--log-format" in err
        assert "invalid choice" in err
        assert "text" in err
        assert "json" in err

    def test_log_file_takes_a_path(self):
        assert self.parse("--log-file", "logs/noisy.log").log_file == "logs/noisy.log"

    @pytest.mark.parametrize("value", ["", "   ", "noisy\x00.log"])
    def test_a_log_file_that_is_no_path_is_a_usage_error(self, capsys: pytest.CaptureFixture[str], value: str):
        with pytest.raises(SystemExit) as exc_info:
            self.parse("--log-file", value)
        assert exc_info.value.code == noisy.EXIT_USAGE
        err = capsys.readouterr().err
        assert "--log-file" in err
        assert "invalid file path" in err

    @pytest.mark.parametrize("option", ["--log-format", "--log-file"])
    def test_an_option_without_its_value_is_a_usage_error(self, capsys: pytest.CaptureFixture[str], option: str):
        with pytest.raises(SystemExit) as exc_info:
            self.parse(option)
        assert exc_info.value.code == noisy.EXIT_USAGE
        assert "expected one argument" in capsys.readouterr().err

    def test_the_new_options_combine_with_every_verbosity_option(self):
        for verbosity in (["-q"], ["-v"], ["--log", "error"], []):
            args = self.parse("--log-format", "json", "--log-file", "noisy.log", *verbosity)
            assert (args.log_format, args.log_file) == ("json", "noisy.log")

    @pytest.mark.parametrize("argv", [["-q", "-v"], ["--log", "debug", "-q"], ["--stats", "--dry-run"]])
    def test_the_existing_conflicts_are_still_usage_errors(
        self, config_file: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
    ):
        with pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_file), "--log-format", "json", *argv])
        assert exc_info.value.code == noisy.EXIT_USAGE
        # a usage error is the argument parser's, printed before logging
        # starts: plain text whatever --log-format says
        err = capsys.readouterr().err
        assert err.startswith("usage: noisy")
        assert "not allowed with" in err


class TestLogFileErrors:
    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    def test_a_log_file_that_cannot_be_opened_ends_the_run_with_exit_code_one(
        self, config_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], log_format: str
    ):
        crawl = mock.Mock()
        log_file = tmp_path / "no-such-directory" / "noisy.log"
        with pytest.raises(SystemExit) as exc_info:
            run_main(
                ["--config", str(config_file), "--log-file", str(log_file), "--log-format", log_format, "-q"], crawl
            )
        assert exc_info.value.code == noisy.EXIT_ERROR
        crawl.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Traceback" not in captured.err
        (line,) = captured.err.splitlines()
        assert f"could not open the log file {log_file}: No such file or directory" in line
        if log_format == "json":
            entry = strict_json(line)
            assert entry["level"] == "ERROR"
            assert entry["event"] == "logging.file_unavailable"
            assert entry["path"] == str(log_file)
            assert entry["reason"] == "No such file or directory"
        else:
            assert TEXT_RECORD.fullmatch(line)
        assert logging.getLogger().handlers  # the test runner's are back: nothing of the run is left behind

    def test_a_directory_is_not_a_log_file(self, config_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        with pytest.raises(SystemExit) as exc_info:
            run_main(["--config", str(config_file), "--log-file", str(tmp_path)])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert "could not open the log file" in capsys.readouterr().err

    def test_the_log_file_is_checked_before_anything_else_happens(self, tmp_path: Path):
        # even with a configuration file that does not exist
        with pytest.raises(SystemExit) as exc_info, mock.patch.object(noisy.cli, "Crawler") as crawler_class:
            run_main(["--config", str(tmp_path / "missing.json"), "--log-file", str(tmp_path)])
        assert exc_info.value.code == noisy.EXIT_ERROR
        crawler_class.assert_not_called()

    def test_an_error_without_a_system_message_is_still_explained(
        self, config_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        with (
            mock.patch.object(logs, "LogFileHandler", side_effect=OSError("synthetic failure")),
            pytest.raises(SystemExit) as exc_info,
        ):
            run_main(["--config", str(config_file), "--log-file", str(tmp_path / "noisy.log")])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert "noisy.log: synthetic failure" in capsys.readouterr().err


class TestStreams:
    def test_the_log_goes_to_stderr_and_the_statistics_to_stdout(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ):
        run_main(["--config", str(config_file), "--stats"])
        captured = capsys.readouterr()
        assert captured.out.startswith("run statistics:\n")
        assert not ISO_8601_UTC.search(captured.out)
        lines = captured.err.splitlines()
        assert len(lines) == 2
        assert all(TEXT_RECORD.fullmatch(line) for line in lines)
        assert "run statistics" not in captured.err

    def test_json_logs_never_mix_with_the_output_of_the_command(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ):
        run_main(["--config", str(config_file), "--stats", "--log-format", "json"])
        captured = capsys.readouterr()
        assert events(json_lines(captured.err)) == ["app.started", "app.stopped"]
        assert captured.out.startswith("run statistics:\n")
        assert "{" not in captured.out

    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    def test_validate_config_prints_its_verdict_and_logs_nothing(
        self, config_file: Path, capsys: pytest.CaptureFixture[str], log_format: str
    ):
        run_main(["--config", str(config_file), "--validate-config", "--log-format", log_format])
        captured = capsys.readouterr()
        assert captured.out == f"OK: {config_file} is a valid noisy configuration\n"
        assert captured.err == ""

    def test_a_configuration_error_is_a_log_record_on_stderr(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        config_path = write_config(tmp_path, max_depth=0)
        with pytest.raises(SystemExit) as exc_info:
            run_main(["--config", str(config_path), "--validate-config", "--log-format", "json"])
        assert exc_info.value.code == noisy.EXIT_ERROR
        captured = capsys.readouterr()
        assert captured.out == ""
        (entry,) = json_lines(captured.err)
        assert entry["level"] == "ERROR"
        assert entry["event"] == "config.invalid"
        assert entry["path"] == str(config_path)
        assert '"max_depth" must be an integer >= 1' in entry["message"]
        assert entry["reason"] == entry["message"]

    @pytest.mark.parametrize(
        ("content", "event", "message"),
        [
            (None, "config.unreadable", "could not read the config file"),
            (b"{not json", "config.invalid", "is not valid JSON"),
            (b'{"a": "\xe9"}', "config.invalid", "is not UTF-8 encoded: invalid continuation byte at byte 7"),
        ],
    )
    def test_every_way_a_configuration_file_fails_has_its_event(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes | None, event: str, message: str
    ):
        config_path = tmp_path / "config.json"
        if content is not None:
            config_path.write_bytes(content)
        with pytest.raises(SystemExit) as exc_info:
            run_main(["--config", str(config_path), "--log-format", "json"])
        assert exc_info.value.code == noisy.EXIT_ERROR
        (entry,) = json_lines(capsys.readouterr().err)
        assert entry["event"] == event
        assert entry["path"] == str(config_path)
        assert message in entry["message"]
        assert entry["reason"] in entry["message"]

    def test_dry_run_shows_the_logging_settings(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        run_main(["--config", str(config_file), "--dry-run"])
        captured = capsys.readouterr()
        assert "log level:         info\n" in captured.out
        assert "log format:        text\n" in captured.out
        assert "log file:          none (stderr only)\n" in captured.out
        assert captured.err == ""

    def test_dry_run_shows_the_log_file_and_its_rotation(
        self, config_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        log_file = tmp_path / "noisy.log"
        run_main(["--config", str(config_file), "--dry-run", "--log-format", "json", "--log-file", str(log_file), "-v"])
        out = capsys.readouterr().out
        assert "log level:         debug\n" in out
        assert "log format:        json\n" in out
        assert f"log file:          {log_file} (rotated at 10 MiB, 5 rotated files kept)\n" in out


class TestVerbosity:
    """--quiet, --verbose and --log keep meaning what they meant, in both
    formats and for both destinations."""

    @staticmethod
    def chatty_crawl(crawler: noisy.Crawler) -> None:
        log = logs.get_logger("noisy.crawler")
        log.debug("test.event", "a debug message")
        log.info("test.event", "an info message")
        log.warning("test.event", "a warning message")
        log.error("test.event", "an error message")
        logging.getLogger("urllib3.connectionpool").debug("a transport debug message")

    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            ([], ["INFO", "INFO", "WARNING", "ERROR", "INFO"]),
            (["--log", "info"], ["INFO", "INFO", "WARNING", "ERROR", "INFO"]),
            (["-v"], ["INFO", "DEBUG", "INFO", "WARNING", "ERROR", "DEBUG", "INFO"]),
            (["--verbose"], ["INFO", "DEBUG", "INFO", "WARNING", "ERROR", "DEBUG", "INFO"]),
            (["--log", "DEBUG"], ["INFO", "DEBUG", "INFO", "WARNING", "ERROR", "DEBUG", "INFO"]),
            (["-q"], ["WARNING", "ERROR"]),
            (["--quiet"], ["WARNING", "ERROR"]),
            (["--log", "warn"], ["WARNING", "ERROR"]),
            (["--log", "error"], ["ERROR"]),
            (["--log", "critical"], []),
        ],
    )
    def test_the_level_applies_to_stderr_and_to_the_log_file(
        self,
        config_file: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        log_format: str,
        argv: list[str],
        expected: list[str],
    ):
        log_file = tmp_path / "noisy.log"
        run_main(
            ["--config", str(config_file), "--log-format", log_format, "--log-file", str(log_file), *argv],
            self.chatty_crawl,
        )
        err = capsys.readouterr().err
        if log_format == "json":
            levels = [strict_json(line)["level"] for line in err.splitlines()]
        else:
            levels = [TEXT_RECORD.fullmatch(line)[1] for line in err.splitlines()]
        assert levels == expected
        assert log_file.read_text(encoding="utf-8") == err

    def test_quiet_still_prints_the_statistics(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        run_main(["--config", str(config_file), "-q", "--stats", "--log-format", "json"])
        captured = capsys.readouterr()
        assert captured.err == ""
        assert "run statistics:" in captured.out


class TestLifecycle:
    def test_a_run_starts_and_stops_with_a_record(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        config_path = write_config(tmp_path, root_urls=["http://example.com/", "http://example.org/?token=abc"])

        def crawl(crawler: noisy.Crawler) -> None:
            crawler.stats.requests_sent = 9
            crawler.stats.pages_attempted = 7
            crawler.stats.successful_pages = 4
            crawler.stats.failed_pages = 2
            crawler.stats.blocked_pages = 1
            crawler.stats.redirects_followed = 3
            crawler.stats.robots_fetches = 2

        run_main(["--config", str(config_path), "--timeout", "60", "--log-format", "json"], crawl)
        started, stopped = json_lines(capsys.readouterr().err)
        assert started == {
            "timestamp": started["timestamp"],
            "level": "INFO",
            "logger": "noisy.cli",
            "event": "app.started",
            "message": f"noisy {noisy.cli.resolve_version()} started, root URLs: 2",
            "version": noisy.cli.resolve_version(),
            "config": str(config_path),
            "root_urls": 2,
            "max_depth": 3,
            "min_sleep": 0,
            "max_sleep": 0,
            "timeout_seconds": 60,
        }
        assert stopped["event"] == "app.stopped"
        assert stopped["reason"] == "timeout"
        assert stopped["message"].endswith("(timeout): 9 requests sent, 4 pages fetched")
        assert 0 <= stopped["elapsed_seconds"] < 60
        counters = {key: stopped[key] for key in noisy.CrawlStats.__dataclass_fields__}
        assert counters == {
            "requests_sent": 9,
            "pages_attempted": 7,
            "successful_pages": 4,
            "failed_pages": 2,
            "blocked_pages": 1,
            "redirects_followed": 3,
            "robots_fetches": 2,
        }

    def test_a_run_without_a_timeout_says_so(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        run_main(["--config", str(config_file), "--log-format", "json"])
        started = json_lines(capsys.readouterr().err)[0]
        assert started["timeout_seconds"] is None

    def test_an_interrupted_run_stops_cleanly_and_says_why(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        def interrupted(crawler: noisy.Crawler) -> None:
            raise KeyboardInterrupt

        run_main(["--config", str(config_file), "--log-format", "json"], interrupted)  # no exception: exit code 0
        entries = json_lines(capsys.readouterr().err)
        assert events(entries) == ["app.started", "app.interrupted", "app.stopped"]
        assert entries[1]["message"] == "Interrupted, shutting down"
        assert entries[2]["reason"] == "interrupted"

    def test_a_signal_during_the_first_record_still_stops_cleanly(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ):
        # Ctrl-C and SIGTERM raise KeyboardInterrupt wherever the program
        # happens to be, which may be the write of the "started" record
        real_emit = logs.StderrHandler.emit
        pending = [KeyboardInterrupt]

        def emit(handler: logging.Handler, record: logging.LogRecord) -> None:
            real_emit(handler, record)
            if pending:
                raise pending.pop()

        crawl = mock.Mock()
        with mock.patch.object(logs.StderrHandler, "emit", emit):
            run_main(["--config", str(config_file), "--log-format", "json"], crawl)  # no exception: exit code 0
        entries = json_lines(capsys.readouterr().err)
        assert events(entries) == ["app.started", "app.interrupted", "app.stopped"]
        assert entries[2]["reason"] == "interrupted"
        crawl.assert_not_called()

    def test_nothing_runs_between_installing_the_stop_handler_and_the_block_that_handles_it(self, config_file: Path):
        # from the moment SIGTERM raises KeyboardInterrupt, anything that is
        # not inside the block that catches it would end in a bare traceback
        calls = mock.Mock()
        with (
            fresh_root_logger(),
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch("noisy.cli.resolve_version", calls.resolve_version),
            mock.patch("noisy.cli.signal.signal", calls.install_handler),
            mock.patch("noisy.cli.log", calls.log),
        ):
            noisy.main(["--config", str(config_file)])
        order = [name for name, _args, _kwargs in calls.mock_calls]
        installed = order.index("install_handler")
        assert calls.install_handler.call_args.args[0] == signal.SIGTERM
        # the version was looked up before; what follows are the "started"
        # and "stopped" records, both written inside the block
        assert "resolve_version" in order[:installed]
        assert order[installed + 1 :] == ["log.info", "log.info"]

    def test_a_configuration_error_found_while_crawling_stops_with_an_error(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ):
        def failing(crawler: noisy.Crawler) -> None:
            raise ValueError("configuration error: broken at crawl time")

        with pytest.raises(SystemExit) as exc_info:
            run_main(["--config", str(config_file), "--log-format", "json"], failing)
        assert exc_info.value.code == noisy.EXIT_ERROR
        entries = json_lines(capsys.readouterr().err)
        assert events(entries) == ["app.started", "config.invalid", "app.stopped"]
        assert entries[1]["level"] == "ERROR"
        assert entries[1]["reason"] == "configuration error: broken at crawl time"
        assert entries[2]["reason"] == "error"

    def test_nothing_is_left_on_the_root_logger_after_a_run(self, config_file: Path, tmp_path: Path):
        log_file = tmp_path / "noisy.log"
        with fresh_root_logger() as root, mock.patch.object(noisy.Crawler, "crawl", lambda self: None):
            root.setLevel(logging.ERROR)
            noisy.main(["--config", str(config_file), "-v", "--log-file", str(log_file)])
            assert root.handlers == []
            assert root.level == logging.ERROR
        # the file was closed with everything in it
        assert log_file.read_text(encoding="utf-8").splitlines()[-1].split(" ")[3] == "app.stopped:"


class TestUnexpectedErrors:
    @staticmethod
    def crashing(crawler: noisy.Crawler) -> None:
        raise RuntimeError("cannot handle https://user:hunter2@example.com/x?token=abc")

    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    def test_a_crash_is_a_redacted_log_record_and_exit_code_one(
        self, config_file: Path, capsys: pytest.CaptureFixture[str], log_format: str
    ):
        with pytest.raises(SystemExit) as exc_info:
            run_main(["--config", str(config_file), "--log-format", log_format, "-q", "--stats"], self.crashing)
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert isinstance(exc_info.value.__cause__, RuntimeError)
        captured = capsys.readouterr()
        assert "run statistics:" in captured.out  # printed on every way out, as before
        assert "hunter2" not in captured.err
        assert "abc" not in captured.err
        if log_format == "json":
            (entry,) = json_lines(captured.err)
            assert entry["level"] == "CRITICAL"
            assert entry["event"] == "app.crashed"
            assert entry["error"] == "RuntimeError"
            assert entry["message"] == "Unexpected error, exiting: RuntimeError"
            assert entry["exception"].startswith("Traceback (most recent call last):\n")
            assert entry["exception"].endswith("RuntimeError: cannot handle https://example.com/x?<redacted>")
        else:
            head, *rows = captured.err.splitlines()
            assert TEXT_RECORD.fullmatch(head)
            assert head.endswith("CRITICAL noisy.cli app.crashed: Unexpected error, exiting: RuntimeError")
            assert rows[0] == "    Traceback (most recent call last):"
            assert rows[-1] == "    RuntimeError: cannot handle https://example.com/x?<redacted>"
            assert all(row.startswith("    ") for row in rows)

    def test_a_crash_outside_the_crawl_is_reported_the_same_way(
        self, config_file: Path, capsys: pytest.CaptureFixture[str]
    ):
        with (
            mock.patch.object(noisy.Crawler, "load_config_file", side_effect=RecursionError("too deep")),
            pytest.raises(SystemExit) as exc_info,
        ):
            run_main(["--config", str(config_file), "--log-format", "json"])
        assert exc_info.value.code == noisy.EXIT_ERROR
        (entry,) = json_lines(capsys.readouterr().err)
        assert entry["event"] == "app.crashed"
        assert entry["error"] == "RecursionError"

    def test_a_host_application_keeps_its_own_error_handling(self, config_file: Path, caplog: pytest.LogCaptureFixture):
        # the root logger has handlers here (the test runner's), as it has
        # in an application that set up logging before calling main()
        with (
            mock.patch.object(noisy.Crawler, "crawl", self.crashing),
            mock.patch("noisy.cli.signal.signal"),
            caplog.at_level(logging.INFO),
            pytest.raises(RuntimeError, match="cannot handle"),
        ):
            noisy.main(["--config", str(config_file)])
        crashed = [record for record in caplog.records if logs.event_of(record) == "app.crashed"]
        assert len(crashed) == 1
        assert crashed[0].levelno == logging.CRITICAL
        assert crashed[0].exc_info is not None


class TestCrawlLogs:
    """A real crawl of the local test server, logged through the handlers of
    the command line."""

    def crawl(self, site: LocalSite, tmp_path: Path, *argv: str, **config: Any) -> None:
        config.setdefault("root_urls", [add_pages_with_secrets(site)])
        config_path = write_config(tmp_path, **config)
        run_real_crawl(["--config", str(config_path), "--timeout", "1", *argv])

    def test_every_line_of_a_verbose_json_log_is_a_record(
        self, site: LocalSite, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        self.crawl(site, tmp_path, "-v", "--log-format", "json")
        captured = capsys.readouterr()
        assert captured.out == ""
        entries = json_lines(captured.err)
        for entry in entries:
            assert tuple(entry)[: len(logs.JSON_CORE_KEYS)] == logs.JSON_CORE_KEYS
            assert ISO_8601_UTC.fullmatch(entry["timestamp"])
            assert entry["level"] in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        seen = set(events(entries))
        assert {"app.started", "root.links_found", "page.visit", "crawl.timeout", "app.stopped"} <= seen
        assert events(entries)[0] == "app.started"
        assert events(entries)[-2:] == ["crawl.timeout", "app.stopped"]

        visits = [entry for entry in entries if entry["event"] == "page.visit"]
        assert visits
        for visit in visits:
            assert visit["logger"] == "noisy.crawler"
            assert visit["message"] == f"Visiting {visit['url']}"
            assert visit["url"].startswith(site.base_url + "/")
            assert isinstance(visit["depth"], int)
        found = next(entry for entry in entries if entry["event"] == "root.links_found")
        assert found["url"] == site.base_url + "/?<redacted>"
        assert found["links"] == 3  # the link with credentials in its authority is not one
        stopped = entries[-1]
        assert stopped["reason"] == "timeout"
        assert stopped["requests_sent"] == len(site.requests)

        # the HTTP stack logs through the same handlers
        transport = [entry for entry in entries if entry["logger"].startswith("urllib3")]
        assert transport
        assert all(entry["event"] == logs.FOREIGN_EVENT and entry["level"] == "DEBUG" for entry in transport)
        assert any('"GET /a?<redacted> HTTP/1.1" 200' in entry["message"] for entry in transport)

    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    def test_no_secret_reaches_stderr_or_the_log_file(
        self, site: LocalSite, tmp_path: Path, capsys: pytest.CaptureFixture[str], log_format: str
    ):
        log_file = tmp_path / "noisy.log"
        self.crawl(site, tmp_path, "-v", "--log-format", log_format, "--log-file", str(log_file))
        err = capsys.readouterr().err
        # the secrets did travel: the server saw them
        assert any("page-s3cret" in path for path in site.requested_paths)
        assert any("root-s3cret" in path for path in site.requested_paths)
        assert "?<redacted>" in err
        for secret in SECRETS:
            assert secret not in err
        assert log_file.read_text(encoding="utf-8") == err

    @pytest.mark.parametrize("log_format", logs.LOG_FORMATS)
    def test_credentials_of_a_url_quoted_in_a_path_are_redacted(
        self, site: LocalSite, tmp_path: Path, capsys: pytest.CaptureFixture[str], log_format: str
    ):
        # the one link of this site, so it is the one that gets visited
        site.add_page("/", f'<a href="{NESTED_LINK}">archived</a>')
        site.add_page(NESTED_LINK, f'<a href="{NESTED_LINK}">again</a>')
        config_path = write_config(tmp_path, root_urls=[site.base_url + "/"])
        log_file = tmp_path / "noisy.log"
        argv = ["--config", str(config_path), "--timeout", "1", "-v", "--log-format", log_format]
        run_real_crawl([*argv, "--log-file", str(log_file)])
        err = capsys.readouterr().err
        # the link was followed as it is, and logged without its credentials:
        # by the crawler (message and field) and by the HTTP stack
        assert NESTED_LINK in site.requested_paths
        assert f"Visiting {site.base_url}/web/2020/https://example.org/x" in err
        assert "GET /web/2020/https://example.org/x HTTP/1.1" in err
        for output in (err, log_file.read_text(encoding="utf-8")):
            assert "nested-user" not in output
            assert "nested-s3cret" not in output

    def test_a_text_log_is_one_record_per_line(
        self, site: LocalSite, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        self.crawl(site, tmp_path, "-v")
        lines = capsys.readouterr().err.splitlines()
        assert all(TEXT_RECORD.fullmatch(line) for line in lines)
        assert any(" INFO noisy.crawler page.visit: Visiting http://127.0.0.1:" in line for line in lines)
        assert any(" DEBUG urllib3.connectionpool: http://127.0.0.1:" in line for line in lines)
        assert lines[-1].split(" ")[1:4] == ["INFO", "noisy.cli", "app.stopped:"]

    def test_failures_carry_their_cause_as_fields(
        self, site: LocalSite, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ):
        # a short pause after a failure, so that one second is enough to try both links
        monkeypatch.setattr(noisy.crawler, "MIN_FAILURE_PAUSE", 0.05)
        site.add_page("/", '<a href="/gone?x=1">a</a> <a href="/limited?x=2">b</a>')
        site.add_page("/limited?x=2", "slow down", status=429, headers={"Retry-After": "0"})
        self.crawl(site, tmp_path, "-v", "--log-format", "json", root_urls=[site.base_url + "/"], max_depth=10)
        entries = json_lines(capsys.readouterr().err)
        failed = {entry["url"]: entry for entry in entries if entry["event"] == "page.failed"}
        gone = failed[site.base_url + "/gone?<redacted>"]
        assert (gone["level"], gone["error"], gone["status"]) == ("DEBUG", "HTTPError", 404)
        backoff = next(entry for entry in entries if entry["event"] == "rate_limit.backoff")
        assert backoff["level"] == "INFO"
        assert backoff["url"] == site.base_url + "/limited?<redacted>"
        assert backoff["delay_seconds"] == 0
        assert backoff["retry_after_seconds"] == 0
        assert failed[site.base_url + "/limited?<redacted>"]["status"] == 429
        dead_end = next(entry for entry in entries if entry["event"] == "crawl.dead_end")
        assert (dead_end["level"], dead_end["depth"]) == ("DEBUG", 2)

    def test_a_root_refused_by_a_policy_is_a_warning_with_the_reason(
        self, site: LocalSite, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        root = site.base_url + "/private?token=abc"
        self.crawl(site, tmp_path, "--log-format", "json", root_urls=[root], blacklisted_urls=["/private"])
        entries = json_lines(capsys.readouterr().err)
        assert events(entries) == ["app.started", "root.refused", "crawl.timeout", "app.stopped"]
        refused = entries[1]
        assert refused["level"] == "WARNING"
        assert refused["url"] == site.base_url + "/private?<redacted>"
        assert refused["error"] == "BlockedRequestError"
        assert refused["reason"] == f"blocked request to {refused['url']}: the URL is blacklisted"
        assert refused["message"] == f"Root URL refused: {refused['reason']}"
        assert entries[-1]["blocked_pages"] == 1
        assert "abc" not in json.dumps(entries)

    def test_a_root_that_fails_is_a_warning_with_the_kind_of_error(
        self, site: LocalSite, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        root = site.base_url + "/missing?token=abc"
        self.crawl(site, tmp_path, "--log-format", "json", root_urls=[root])
        entries = json_lines(capsys.readouterr().err)
        assert events(entries) == ["app.started", "root.failed", "crawl.timeout", "app.stopped"]
        failed = entries[1]
        assert failed["level"] == "WARNING"
        assert failed["message"] == f"Error connecting to root url: {site.base_url}/missing?<redacted>"
        assert failed["url"] == site.base_url + "/missing?<redacted>"
        assert failed["error"] == "HTTPError"
        assert failed["status"] == 404
        assert entries[2]["timeout_seconds"] == 1
        assert "abc" not in json.dumps(entries)


DRIVER = """
import functools, signal, sys
import noisy, noisy.cli, noisy.logs
# Ctrl-C must work as in a terminal, even when the test runner itself was
# started with SIGINT ignored (a background job of a shell)
signal.signal(signal.SIGINT, signal.default_int_handler)
max_bytes = int(sys.argv[1])
if max_bytes:
    noisy.logs.LOG_FILE_MAX_BYTES = max_bytes
noisy.cli.Crawler = functools.partial(noisy.Crawler, allow_non_public_destinations=True)
noisy.main(sys.argv[2:])
"""


def start_noisy(*argv: str, max_bytes: int = 0) -> subprocess.Popen[str]:
    """Starts the command line in a process of its own, able to crawl the
    local test server (and, for the rotation test, with a small log file)."""
    return subprocess.Popen(
        [sys.executable, "-c", DRIVER, str(max_bytes), *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=REPO_ROOT,
    )


def finish(process: subprocess.Popen[str], timeout: float = 30) -> tuple[int, str, str]:
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:  # pragma: no cover - failure reporting only
        process.kill()
        out, err = process.communicate()
        raise AssertionError(f"noisy did not exit within {timeout}s\n{err}") from None
    return process.returncode, out, err


def run_cli(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "noisy.py"), *argv],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=REPO_ROOT,
    )


class TestCommandLineEndToEnd:
    def test_help_documents_the_logging_options(self):
        result = run_cli("--help")
        assert result.returncode == noisy.EXIT_SUCCESS
        for needle in ("--log-format FORMAT", "--log-file FILE", "(default: text)", "rotated at 10 MiB", "json"):
            assert needle in result.stdout, f"--help does not mention {needle}"
        assert result.stderr == ""

    def test_an_unknown_format_is_refused_before_anything_runs(self):
        result = run_cli("--config", "config.json", "--log-format", "yaml")
        assert result.returncode == noisy.EXIT_USAGE
        assert "invalid choice: 'yaml'" in result.stderr
        assert result.stdout == ""

    def test_the_historical_invocation_logs_as_text_on_stderr(self, tmp_path: Path):
        # `python noisy.py --config FILE` with nothing else: the default format
        result = run_cli("--config", str(tmp_path / "missing.json"))
        assert result.returncode == noisy.EXIT_ERROR
        assert result.stdout == ""
        (line,) = result.stderr.splitlines()
        assert TEXT_RECORD.fullmatch(line)
        assert " ERROR noisy.cli config.unreadable: could not read the config file " in line

    def test_a_configuration_error_in_json(self, tmp_path: Path):
        config_path = write_config(tmp_path, min_sleep=5, max_sleep=1)
        result = run_cli("--config", str(config_path), "--validate-config", "--log-format", "json")
        assert result.returncode == noisy.EXIT_ERROR
        assert result.stdout == ""
        (entry,) = json_lines(result.stderr)
        assert entry["event"] == "config.invalid"
        assert "min_sleep" in entry["message"]

    def test_an_unwritable_log_file_is_reported_without_a_traceback(self, tmp_path: Path):
        result = run_cli("--config", "config.json", "--validate-config", "--log-file", str(tmp_path / "no" / "x.log"))
        assert result.returncode == noisy.EXIT_ERROR
        assert "could not open the log file" in result.stderr
        assert "Traceback" not in result.stderr
        assert result.stdout == ""

    def test_a_json_crawl_logs_valid_records_to_stderr_and_to_the_file(self, site: LocalSite, tmp_path: Path):
        config_path = write_config(tmp_path, root_urls=[add_pages_with_secrets(site)])
        log_file = tmp_path / "noisy.log"
        process = start_noisy(
            "--config", str(config_path), "--timeout", "1", "-v", "--stats",
            "--log-format", "json", "--log-file", str(log_file),
        )  # fmt: skip
        code, out, err = finish(process)
        assert code == noisy.EXIT_SUCCESS
        assert out.startswith("run statistics:\n")
        entries = json_lines(err)
        assert events(entries)[0] == "app.started"
        assert events(entries)[-1] == "app.stopped"
        assert "page.visit" in events(entries)
        assert any(entry["logger"] == "urllib3.connectionpool" for entry in entries)
        for secret in SECRETS:
            assert secret not in err
        assert log_file.read_text(encoding="utf-8") == err

    def test_a_long_run_keeps_its_log_file_within_bounds(self, site: LocalSite, tmp_path: Path):
        max_bytes = 2048
        config_path = write_config(tmp_path, root_urls=[add_pages_with_secrets(site)], max_depth=50)
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        process = start_noisy(
            "--config", str(config_path), "--timeout", "2", "-v",
            "--log-format", "json", "--log-file", str(log_dir / "noisy.log"),
            max_bytes=max_bytes,
        )  # fmt: skip
        code, _out, err = finish(process)
        assert code == noisy.EXIT_SUCCESS
        written = len(err.encode())
        assert written > 10 * max_bytes, "the run logged too little to exercise the rotation"

        files = sorted(path.name for path in log_dir.iterdir())
        assert files == ["noisy.log", *(f"noisy.log.{index}" for index in range(1, 6))]
        kept = [log_dir / f"noisy.log.{index}" for index in range(5, 0, -1)] + [log_dir / "noisy.log"]
        assert all(path.stat().st_size <= max_bytes for path in kept)
        assert sum(path.stat().st_size for path in kept) < written
        # the files hold the end of the log, complete records only
        lines = [line for path in kept for line in path.read_text(encoding="utf-8").splitlines()]
        assert lines == err.splitlines()[-len(lines) :]
        assert events(json_lines("\n".join(lines)))[-1] == "app.stopped"

    @pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM cannot be handled on Windows")
    @pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
    def test_a_stop_signal_ends_the_run_cleanly_with_a_complete_log(
        self, site: LocalSite, tmp_path: Path, stop_signal: signal.Signals
    ):
        # the way `docker stop` (SIGTERM) and Ctrl-C (SIGINT) end a container
        config_path = write_config(tmp_path, root_urls=[add_pages_with_secrets(site)], min_sleep=0.05, max_sleep=0.05)
        log_file = tmp_path / "noisy.log"
        process = start_noisy("--config", str(config_path), "--log-format", "json", "--log-file", str(log_file))
        try:
            deadline = time.monotonic() + 30
            while '"event":"page.visit"' not in (log_file.read_text(encoding="utf-8") if log_file.exists() else ""):
                assert process.poll() is None, "noisy exited on its own"
                assert time.monotonic() < deadline, "noisy never started crawling"
                time.sleep(0.05)
            process.send_signal(stop_signal)
            code, out, err = finish(process)
        finally:
            if process.poll() is None:  # pragma: no cover - failure cleanup only
                process.kill()
                process.communicate()
        assert code == noisy.EXIT_SUCCESS
        assert out == ""
        entries = json_lines(err)
        assert events(entries)[-2:] == ["app.interrupted", "app.stopped"]
        assert entries[-1]["reason"] == "interrupted"
        assert entries[-1]["requests_sent"] >= 1
        # nothing was lost on the way down: the file was flushed and closed
        # with the last records in it. The signal may arrive while a record
        # is between the two destinations, so that one record (and no more)
        # may have reached stderr only.
        in_file = log_file.read_text(encoding="utf-8").splitlines()
        on_stderr = err.splitlines()
        assert in_file[-2:] == on_stderr[-2:]
        assert set(in_file) <= set(on_stderr)
        assert len(on_stderr) - len(in_file) <= 1
