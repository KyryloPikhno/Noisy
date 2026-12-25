"""The command line interface: argument parsing, logging setup, version
resolution, the no-network modes (--validate-config, --dry-run), signal
handling and the main() entry point."""

from __future__ import annotations

import argparse
import dataclasses
import importlib.metadata
import json
import logging
import signal
import time
import tomllib
from pathlib import Path
from types import FrameType
from typing import Any

from noisy.constants import EXIT_ERROR, LOG_FILE_BACKUP_COUNT, LOG_FILE_MAX_BYTES
from noisy.crawler import Crawler
from noisy.logs import LOG_FORMATS, LoggingSession, configure_logging, get_logger
from noisy.security import redact_url
from noisy.stats import format_stats

log = get_logger(__name__)


def _runs_from_installed_distribution() -> bool:
    """
    Tells whether this very file was put in place by installing the "noisy"
    distribution (a regular wheel installation), going by the files the
    installation recorded. It is not for a source checkout, nor for an
    editable installation (whose record does not cover the package's code),
    nor when the only metadata found is build output without an
    installation record (an egg-info directory left in a source tree).
    """
    try:
        distribution = importlib.metadata.distribution("noisy")
    except importlib.metadata.PackageNotFoundError:
        return False
    if distribution.read_text("RECORD") is None:
        return False
    this_file = Path(__file__).resolve()
    return any(Path(str(file.locate())).resolve() == this_file for file in distribution.files or ())


def resolve_version() -> str:
    """
    Returns the version of noisy from existing project metadata.

    For an installed copy the installed package's metadata is authoritative:
    a pyproject.toml that merely happens to sit next to the installation
    directory says nothing about the code in it, whatever project it names.

    Otherwise a source checkout wins: when a pyproject.toml for the "noisy"
    project sits next to this package, its version describes the code
    actually running, even if a different noisy version is installed (and
    for an editable installation, whose metadata goes stale when the
    checkout moves on). Failing that, the installed package's metadata is
    used, and "unknown" when neither can be read.
    """
    if not _runs_from_installed_distribution():
        try:
            pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
            with pyproject.open("rb") as handle:
                project = tomllib.load(handle)["project"]
            if project["name"] == "noisy":
                return str(project["version"])
        except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError):
            pass
    try:
        return importlib.metadata.version("noisy")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def handle_stop_signal(signum: int, frame: FrameType | None) -> None:
    """
    Converts SIGTERM into a KeyboardInterrupt so the crawler shuts down
    cleanly through the same path as Ctrl-C.
    """
    raise KeyboardInterrupt


_LOG_LEVEL_NAMES = ("debug", "info", "warning", "error", "critical")
# long-standing aliases of the logging module, kept for backward compatibility
_LOG_LEVEL_ALIASES = {"warn": "warning", "fatal": "critical"}


def _log_level(text: str) -> str:
    """argparse type for --log: a canonical level name, case-insensitively,
    with the historical "warn" and "fatal" aliases still accepted."""
    name = text.lower()
    name = _LOG_LEVEL_ALIASES.get(name, name)
    if name not in _LOG_LEVEL_NAMES:
        valid = ", ".join((*_LOG_LEVEL_NAMES, *_LOG_LEVEL_ALIASES))
        raise argparse.ArgumentTypeError(f"invalid level: {text!r} (choose from {valid})")
    return name


def _log_file(text: str) -> str:
    """argparse type for --log-file: something that can be the path of a
    file. Whether it can be written to shows when it is opened."""
    if not text.strip() or "\x00" in text:
        raise argparse.ArgumentTypeError(f"invalid file path: {text!r}")
    return text


# the rotation of --log-file, in words, for --help and --dry-run
_LOG_FILE_ROTATION = f"rotated at {LOG_FILE_MAX_BYTES // (1024 * 1024)} MiB, {LOG_FILE_BACKUP_COUNT} rotated files kept"

_CLI_DESCRIPTION = """\
Generate random HTTP/DNS traffic noise by crawling the public web, starting
from the root URLs of the configuration file. The log goes to standard error;
standard output only carries what a command prints (--version,
--validate-config, --dry-run, --stats)."""

_CLI_EPILOG = """\
examples:
  noisy --config config.json                     run until interrupted (Ctrl-C)
  noisy --config config.json --timeout 300       stop after five minutes
  noisy --config config.json --stats             print run statistics at the end
  noisy --config config.json --validate-config   check the config file and exit
  noisy --config config.json --dry-run           show what would run; no network activity
  noisy --config config.json -q --timeout 3600   an hour of noise, warnings and errors only
  noisy --config config.json -v                  detailed debug logging
  noisy --config config.json --log-format json   one JSON object per log record
  noisy --config config.json --log-file noisy.log
                                                 also log to a size-rotated file

exit codes:
  0  clean run (timeout reached, or stopped by Ctrl-C / SIGTERM)
  1  configuration or runtime error
  2  command-line usage error
"""


def _positive_int(text: str) -> int:
    """argparse type for --timeout: a whole number of seconds >= 1."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer value: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds, got {value}")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="noisy",
        description=_CLI_DESCRIPTION,
        epilog=_CLI_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {resolve_version()}")
    parser.add_argument("--config", metavar="FILE", required=True, help="path to the JSON configuration file")
    parser.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=_positive_int,
        default=None,
        help="stop crawling after this many seconds (overrides the config file's timeout)",
    )
    parser.add_argument(
        "--log",
        metavar="LEVEL",
        type=_log_level,
        default=None,
        help=f"logging level: {', '.join(_LOG_LEVEL_NAMES)} (default: info)",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-q", "--quiet", action="store_true", help="suppress non-essential output (warnings and errors only)"
    )
    verbosity.add_argument("-v", "--verbose", action="store_true", help="enable detailed debug logging")
    parser.add_argument(
        "--log-format",
        metavar="FORMAT",
        type=str.lower,
        choices=LOG_FORMATS,
        default="text",
        help="log format: text (one readable line per record) or json (one JSON object per line) (default: text)",
    )
    parser.add_argument(
        "--log-file",
        metavar="FILE",
        type=_log_file,
        default=None,
        help=f"also write the log to this file ({_LOG_FILE_ROTATION})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--validate-config",
        action="store_true",
        help="validate the configuration and exit; no network activity (not even DNS lookups)",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="show the effective configuration (sensitive values redacted) and exit; no network activity",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="print final run statistics when the crawl ends (elapsed time, requests sent, page successes, "
        "failures and blocked URLs, redirects, robots.txt fetches)",
    )
    return parser


def _check_argument_conflicts(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Rejects (exit code 2) argument combinations that argparse's
    mutually-exclusive groups cannot express."""
    if args.log is not None and (args.quiet or args.verbose):
        parser.error("argument --log: not allowed with --quiet or --verbose")
    if args.stats and (args.validate_config or args.dry_run):
        parser.error("argument --stats: not allowed with --validate-config or --dry-run (no requests are made)")


def _resolve_log_level(args: argparse.Namespace) -> int:
    if args.verbose:
        return logging.DEBUG
    if args.quiet:
        return logging.WARNING
    return getattr(logging, (args.log or "info").upper())


def _format_effective_config(config: dict[str, Any], args: argparse.Namespace) -> str:
    """
    Renders the effective configuration for --dry-run. Sensitive data is
    redacted: root URLs lose credentials, query strings and fragments, and
    blacklist entries (which may carry tokens) are only counted.
    """
    root_urls = config["root_urls"]
    allowed_domains = config.get("allowed_domains")
    timeout = config["timeout"]
    if timeout is False:
        timeout_text = "none (run until interrupted)"
    else:
        timeout_text = f"{timeout} seconds" + (" (from --timeout)" if args.timeout is not None else "")
    lines = [
        f"noisy {resolve_version()} dry run: no network requests will be made",
        "",
        f"config file:       {args.config}",
        f"root URLs ({len(root_urls)}):",
        *(f"  {redact_url(url)}" for url in root_urls),
        f"allowed domains:   {', '.join(allowed_domains) if allowed_domains else 'any public domain'}",
        f"blacklisted URLs:  {len(config['blacklisted_urls'])} entries (values not shown)",
        f"user agents:       {len(config['user_agents'])} entries (picked at random per request)",
        f"max depth:         {config['max_depth']}",
        f"sleep per request: {config['min_sleep']} to {config['max_sleep']} seconds",
        f"timeout:           {timeout_text}",
        f"log level:         {logging.getLevelName(_resolve_log_level(args)).lower()}",
        f"log format:        {args.log_format}",
        f"log file:          {f'{args.log_file} ({_LOG_FILE_ROTATION})' if args.log_file else 'none (stderr only)'}",
        "security:          public destinations only, robots.txt honored, TLS verification on",
    ]
    return "\n".join(lines)


def _start_logging(args: argparse.Namespace) -> LoggingSession:
    """Sets up logging as the command line asks for it. A log file that
    cannot be opened ends the run like a configuration file that cannot be
    read does: with an error record on stderr and exit code 1."""
    level = _resolve_log_level(args)
    try:
        return configure_logging(level, args.log_format, args.log_file)
    except OSError as error:
        reason = error.strerror or str(error)
        with configure_logging(level, args.log_format):
            log.error(
                "logging.file_unavailable",
                "could not open the log file %s: %s",
                args.log_file,
                reason,
                path=args.log_file,
                reason=reason,
            )
        raise SystemExit(EXIT_ERROR) from error


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _check_argument_conflicts(parser, args)

    session = _start_logging(args)
    try:
        _run(args)
    except Exception as error:
        # the last resort: an error nobody expected is reported like every
        # other record, on one redacted line in the format of the log, not
        # as a bare traceback in the middle of it
        log.critical(
            "app.crashed",
            "Unexpected error, exiting: %s",
            type(error).__name__,
            exc_info=True,
            error=type(error).__name__,
        )
        if not session.installed:
            raise  # the logging belongs to a host application, and so does its error handling
        raise SystemExit(EXIT_ERROR) from error
    finally:
        session.close()


def _run(args: argparse.Namespace) -> None:
    crawler = Crawler()
    try:
        try:
            crawler.load_config_file(args.config)
            if args.timeout is not None:
                crawler.set_option("timeout", args.timeout)
        except OSError as error:
            reason = error.strerror or str(error)
            log.error(
                "config.unreadable",
                "could not read the config file %s: %s",
                args.config,
                reason,
                path=args.config,
                reason=reason,
            )
            raise SystemExit(EXIT_ERROR) from error
        except json.JSONDecodeError as error:
            log.error(
                "config.invalid",
                "the config file %s is not valid JSON: %s",
                args.config,
                error,
                path=args.config,
                reason=str(error),
            )
            raise SystemExit(EXIT_ERROR) from error
        except UnicodeDecodeError as error:
            reason = f"{error.reason} at byte {error.start}"
            log.error(
                "config.invalid",
                "the config file %s is not UTF-8 encoded: %s",
                args.config,
                reason,
                path=args.config,
                reason=reason,
            )
            raise SystemExit(EXIT_ERROR) from error
        except ValueError as error:
            log.error("config.invalid", "%s", error, path=args.config, reason=str(error))
            raise SystemExit(EXIT_ERROR) from error

        if args.validate_config:
            print(f"OK: {args.config} is a valid noisy configuration")
            return
        if args.dry_run:
            print(_format_effective_config(crawler._config, args))
            return

        config = crawler._config
        version = resolve_version()
        # from here on a stop signal is a KeyboardInterrupt, wherever it
        # arrives: nothing but the block that handles it may follow
        signal.signal(signal.SIGTERM, handle_stop_signal)
        started = time.monotonic()
        # how the crawl ended: "timeout" (the only way crawl() returns),
        # "interrupted" (Ctrl-C or SIGTERM) or "error"
        outcome = "error"
        try:
            # inside the block, so that a signal that arrives while this
            # record is being written still ends the run cleanly
            log.info(
                "app.started",
                "noisy %s started, root URLs: %d",
                version,
                len(config["root_urls"]),
                version=version,
                config=args.config,
                root_urls=len(config["root_urls"]),
                max_depth=config["max_depth"],
                min_sleep=config["min_sleep"],
                max_sleep=config["max_sleep"],
                timeout_seconds=None if config["timeout"] is False else config["timeout"],
            )
            crawler.crawl()
            outcome = "timeout"
        except KeyboardInterrupt:
            outcome = "interrupted"
            log.info("app.interrupted", "Interrupted, shutting down")
        except ValueError as error:
            log.error("config.invalid", "%s", error, path=args.config, reason=str(error))
            raise SystemExit(EXIT_ERROR) from error
        finally:
            elapsed = time.monotonic() - started
            if args.stats:
                print(format_stats(crawler.stats, elapsed))
            log.info(
                "app.stopped",
                "Stopped after %.1f seconds (%s): %d requests sent, %d pages fetched",
                elapsed,
                outcome,
                crawler.stats.requests_sent,
                crawler.stats.successful_pages,
                reason=outcome,
                elapsed_seconds=round(elapsed, 3),
                **dataclasses.asdict(crawler.stats),
            )
    finally:
        crawler.close()
