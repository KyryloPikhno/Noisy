"""Tests for the command line interface (noisy.cli.main).

In-process tests drive noisy.main() directly (with crawl() stubbed where a
real crawl is not wanted); the subprocess tests at the bottom exercise the
shipped entry point end to end. No test touches the network: the conftest
guard blocks non-loopback connections, and the no-network tests additionally
fail on any DNS lookup.
"""

from __future__ import annotations

import json
import logging
import signal
import socket
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import noisy

REPO_ROOT = Path(__file__).resolve().parent.parent
NOISY_SCRIPT = REPO_ROOT / "noisy.py"

PYPROJECT_VERSION: str = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def make_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "max_depth": 3,
        "min_sleep": 0,
        "max_sleep": 1,
        "timeout": False,
        # crawl() is stubbed in these tests, so the URL is never fetched; it
        # must simply pass config validation (loopback roots are rejected)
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
def no_dns(monkeypatch: pytest.MonkeyPatch):
    """Fails the test on any DNS lookup: --validate-config and --dry-run
    must not generate any network activity, name resolution included."""

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("DNS lookup attempted during a no-network code path")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def run_main(argv: list[str]) -> list[noisy.Crawler]:
    """Runs noisy.main() with crawl() stubbed out; returns the crawler instances."""
    crawlers: list[noisy.Crawler] = []

    def fake_crawl(self: noisy.Crawler) -> None:
        crawlers.append(self)

    with (
        mock.patch.object(sys, "argv", ["noisy", *argv]),
        mock.patch.object(noisy.Crawler, "crawl", fake_crawl),
        mock.patch.object(noisy.cli.logging, "basicConfig"),
    ):
        noisy.main()
    return crawlers


class TestMain:
    def test_config_argument_is_required(self, capsys: pytest.CaptureFixture[str]):
        with mock.patch.object(sys, "argv", ["noisy"]), pytest.raises(SystemExit) as exc_info:
            noisy.main()
        assert exc_info.value.code == noisy.EXIT_USAGE
        assert "--config" in capsys.readouterr().err

    def test_loads_config_and_starts_crawl(self, config_file: Path):
        crawlers = run_main(["--config", str(config_file)])
        assert len(crawlers) == 1
        assert crawlers[0]._config["root_urls"] == ["http://example.com/"]
        # without --timeout the config value is left untouched
        assert crawlers[0]._config["timeout"] is False

    def test_timeout_option_overrides_config(self, config_file: Path):
        crawlers = run_main(["--config", str(config_file), "--timeout", "42"])
        assert crawlers[0]._config["timeout"] == 42

    def test_main_accepts_an_explicit_argv(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        with (
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig"),
        ):
            noisy.main(["--config", str(config_file)])
        # nothing printed: stats were not requested
        assert "run statistics" not in capsys.readouterr().out


class TestLogLevels:
    def test_log_level_is_applied(self, config_file: Path):
        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file), "--log", "debug"]),
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig") as mock_basic_config,
        ):
            noisy.main()
        mock_basic_config.assert_called_once_with(level=logging.DEBUG, handlers=mock.ANY)

    def test_log_level_is_case_insensitive(self, config_file: Path):
        with (
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig") as mock_basic_config,
        ):
            noisy.main(["--config", str(config_file), "--log", "WARNING"])
        mock_basic_config.assert_called_once_with(level=logging.WARNING, handlers=mock.ANY)

    def test_default_log_level_is_info(self, config_file: Path):
        with (
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig") as mock_basic_config,
        ):
            noisy.main(["--config", str(config_file)])
        mock_basic_config.assert_called_once_with(level=logging.INFO, handlers=mock.ANY)

    def test_quiet_raises_the_level_to_warning(self, config_file: Path):
        with (
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig") as mock_basic_config,
        ):
            noisy.main(["--config", str(config_file), "--quiet"])
        mock_basic_config.assert_called_once_with(level=logging.WARNING, handlers=mock.ANY)

    def test_verbose_lowers_the_level_to_debug(self, config_file: Path):
        with (
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig") as mock_basic_config,
        ):
            noisy.main(["--config", str(config_file), "-v"])
        mock_basic_config.assert_called_once_with(level=logging.DEBUG, handlers=mock.ANY)

    @pytest.mark.parametrize(
        ("alias", "level"),
        [("warn", logging.WARNING), ("WARN", logging.WARNING), ("fatal", logging.CRITICAL)],
    )
    def test_historical_level_aliases_keep_working(self, config_file: Path, alias: str, level: int):
        # backward compatibility: the old CLI resolved levels with
        # getattr(logging, ...), which accepted logging's WARN/FATAL aliases
        with (
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig") as mock_basic_config,
        ):
            noisy.main(["--config", str(config_file), "--log", alias])
        mock_basic_config.assert_called_once_with(level=level, handlers=mock.ANY)

    def test_unknown_log_level_is_a_usage_error(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        with pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_file), "--log", "nosuchlevel"])
        assert exc_info.value.code == noisy.EXIT_USAGE
        err = capsys.readouterr().err
        assert "--log" in err
        assert "choose from" in err


class TestConflictingArguments:
    @pytest.mark.parametrize(
        "argv",
        [
            ["-q", "-v"],
            ["--quiet", "--verbose"],
            ["--log", "debug", "--quiet"],
            ["--log", "error", "--verbose"],
            ["--validate-config", "--dry-run"],
            ["--stats", "--validate-config"],
            ["--stats", "--dry-run"],
        ],
    )
    def test_conflicting_arguments_are_usage_errors(
        self, config_file: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
    ):
        with pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_file), *argv])
        assert exc_info.value.code == noisy.EXIT_USAGE
        assert "not allowed with" in capsys.readouterr().err


class TestInvalidValues:
    @pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5"])
    def test_invalid_timeout_is_a_usage_error(self, config_file: Path, capsys: pytest.CaptureFixture[str], value: str):
        with pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_file), "--timeout", value])
        assert exc_info.value.code == noisy.EXIT_USAGE
        assert "--timeout" in capsys.readouterr().err


class TestConfigFileEncoding:
    def test_a_config_file_that_is_not_utf8_fails_with_an_actionable_message(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        config_file = tmp_path / "config.json"
        config_file.write_bytes(json.dumps(make_config(), ensure_ascii=False).encode("utf-8") + b" \xe9")
        with pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_file), "--validate-config"])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert any("is not UTF-8 encoded" in message for message in caplog.messages)


class TestVersion:
    def test_version_prints_the_package_version_and_exits_cleanly(self, capsys: pytest.CaptureFixture[str]):
        with pytest.raises(SystemExit) as exc_info:
            noisy.main(["--version"])
        assert exc_info.value.code == noisy.EXIT_SUCCESS
        assert capsys.readouterr().out.strip() == f"noisy {PYPROJECT_VERSION}"

    def test_source_checkout_wins_over_an_installed_other_version(self, monkeypatch: pytest.MonkeyPatch):
        # running from a source checkout must report the checkout's version,
        # even when a different noisy version is installed in the environment
        monkeypatch.setattr(noisy.cli.importlib.metadata, "version", lambda name: "9.9.9")
        assert noisy.cli.resolve_version() == PYPROJECT_VERSION

    def test_a_foreign_pyproject_is_ignored_in_favor_of_installed_metadata(self, monkeypatch: pytest.MonkeyPatch):
        # a pyproject.toml of some other project next to noisy.py is not
        # noisy's metadata and must not be trusted for the version
        monkeypatch.setattr(noisy.cli.tomllib, "load", lambda handle: {"project": {"name": "other", "version": "0.1"}})
        monkeypatch.setattr(noisy.cli.importlib.metadata, "version", lambda name: "9.9.9")
        assert noisy.cli.resolve_version() == "9.9.9"

    def test_version_falls_back_to_installed_metadata_without_a_pyproject(self, monkeypatch: pytest.MonkeyPatch):
        def unreadable(*args: object, **kwargs: object) -> None:
            raise noisy.cli.tomllib.TOMLDecodeError("broken", "", 0)

        monkeypatch.setattr(noisy.cli.tomllib, "load", unreadable)
        monkeypatch.setattr(noisy.cli.importlib.metadata, "version", lambda name: "9.9.9")
        assert noisy.cli.resolve_version() == "9.9.9"

    def test_version_is_unknown_when_no_metadata_source_is_readable(self, monkeypatch: pytest.MonkeyPatch):
        def not_installed(name: str) -> str:
            raise noisy.cli.importlib.metadata.PackageNotFoundError(name)

        def unreadable(*args: object, **kwargs: object) -> None:
            raise noisy.cli.tomllib.TOMLDecodeError("broken", "", 0)

        monkeypatch.setattr(noisy.cli.importlib.metadata, "version", not_installed)
        monkeypatch.setattr(noisy.cli.tomllib, "load", unreadable)
        assert noisy.cli.resolve_version() == "unknown"

    def test_a_source_tree_that_was_never_installed_reports_its_pyproject(self, monkeypatch: pytest.MonkeyPatch):
        def not_installed(name: str) -> None:
            raise noisy.cli.importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(noisy.cli.importlib.metadata, "distribution", not_installed)
        monkeypatch.setattr(noisy.cli.importlib.metadata, "version", not_installed)
        assert noisy.cli.resolve_version() == PYPROJECT_VERSION

    def make_installation(
        self, monkeypatch: pytest.MonkeyPatch, root: Path, metadata_dir: str, version: str, record: str | None
    ) -> Path:
        """Lays out a "noisy" package next to a metadata directory, the way
        an installer would, and makes it the first distribution found.
        Returns the path of the laid-out noisy/cli.py."""
        package = root / "noisy"
        package.mkdir(parents=True)
        module = package / "cli.py"
        module.write_text("# a copy of noisy.cli\n", encoding="utf-8")
        metadata = root / metadata_dir
        metadata.mkdir()
        header = f"Metadata-Version: 2.1\nName: noisy\nVersion: {version}\n"
        (metadata / ("METADATA" if metadata_dir.endswith(".dist-info") else "PKG-INFO")).write_text(header, "utf-8")
        (metadata / "SOURCES.txt").write_text("noisy/cli.py\n", encoding="utf-8")
        if record is not None:
            (metadata / "RECORD").write_text(record, encoding="utf-8")
        monkeypatch.syspath_prepend(str(root))
        return module

    def write_stray_pyproject(self, directory: Path, version: str) -> None:
        (directory / "pyproject.toml").write_text(f'[project]\nname = "noisy"\nversion = "{version}"\n', "utf-8")

    def test_a_wheel_installation_is_not_overridden_by_a_pyproject_next_to_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # regression test: any pyproject.toml of a project named "noisy" that
        # happened to sit next to the installed package (a --target directory
        # inside a checkout, a vendored copy, ...) replaced the version of
        # the code actually installed
        site_packages = tmp_path / "site-packages"
        module = self.make_installation(
            monkeypatch, site_packages, "noisy-9.9.9.dist-info", "9.9.9", record="noisy/cli.py,,\nnoisy/__init__.py,,\n"
        )
        self.write_stray_pyproject(site_packages, "0.0.1")
        monkeypatch.setattr(noisy.cli, "__file__", str(module))
        assert noisy.cli.resolve_version() == "9.9.9"

    def test_a_wheel_installation_without_any_pyproject_reports_its_metadata(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        module = self.make_installation(
            monkeypatch, tmp_path / "site-packages", "noisy-9.9.9.dist-info", "9.9.9", record="noisy/cli.py,,\n"
        )
        monkeypatch.setattr(noisy.cli, "__file__", str(module))
        assert noisy.cli.resolve_version() == "9.9.9"

    def test_the_checkout_still_wins_over_another_installed_copy(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        # a wheel of another version is installed, but the code that runs is
        # the checkout: the installation's record does not cover this file
        self.make_installation(
            monkeypatch, tmp_path / "site-packages", "noisy-9.9.9.dist-info", "9.9.9", record="noisy/cli.py,,\n"
        )
        assert noisy.cli.resolve_version() == PYPROJECT_VERSION

    def test_an_editable_installation_reports_the_checkout_version(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # an editable install records only its path hook; the code and its
        # pyproject.toml stay in the checkout, whose version may have moved on
        checkout = tmp_path / "checkout"
        site_packages = tmp_path / "site-packages"
        self.make_installation(
            monkeypatch,
            site_packages,
            "noisy-0.0.1.dist-info",
            "0.0.1",
            record="__editable__.noisy-0.0.1.pth,,\nnoisy-0.0.1.dist-info/METADATA,,\n",
        )
        module = checkout / "noisy" / "cli.py"
        module.parent.mkdir(parents=True)
        module.write_text("# the checkout\n", encoding="utf-8")
        self.write_stray_pyproject(checkout, "2.0.0")
        monkeypatch.setattr(noisy.cli, "__file__", str(module))
        assert noisy.cli.resolve_version() == "2.0.0"

    def test_build_metadata_left_in_a_checkout_does_not_outrank_its_pyproject(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        # an egg-info directory in a source tree lists the sources but is
        # not an installation record, and goes stale when the version is bumped
        checkout = tmp_path / "checkout"
        module = self.make_installation(monkeypatch, checkout, "noisy.egg-info", "0.0.1", record=None)
        self.write_stray_pyproject(checkout, "2.0.0")
        monkeypatch.setattr(noisy.cli, "__file__", str(module))
        assert noisy.cli.resolve_version() == "2.0.0"


class TestValidateConfig:
    def test_valid_config_prints_ok_and_makes_no_requests(
        self, config_file: Path, no_dns: None, capsys: pytest.CaptureFixture[str]
    ):
        with mock.patch.object(noisy.Crawler, "crawl") as mock_crawl:
            noisy.main(["--config", str(config_file), "--validate-config"])
        mock_crawl.assert_not_called()
        out = capsys.readouterr().out
        assert out.startswith("OK:")
        assert str(config_file) in out

    def test_repository_config_validates_without_network(self, no_dns: None, capsys: pytest.CaptureFixture[str]):
        noisy.main(["--config", str(REPO_ROOT / "config.json"), "--validate-config"])
        assert capsys.readouterr().out.startswith("OK:")

    def test_invalid_config_exits_with_an_actionable_error(
        self, tmp_path: Path, no_dns: None, caplog: pytest.LogCaptureFixture
    ):
        config_path = write_config(tmp_path, max_depth=0)
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_path), "--validate-config"])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert any("max_depth" in message for message in caplog.messages)

    def test_validate_config_honors_the_timeout_override(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        # --timeout participates in validation like any other setting
        config_path = write_config(tmp_path)
        with (
            caplog.at_level(logging.ERROR),
            mock.patch.object(noisy.Crawler, "set_option", side_effect=ValueError("configuration error: bad timeout")),
            pytest.raises(SystemExit) as exc_info,
        ):
            noisy.main(["--config", str(config_path), "--timeout", "60", "--validate-config"])
        assert exc_info.value.code == noisy.EXIT_ERROR


class TestConfigErrors:
    def test_missing_config_file_exits_with_a_clear_error(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        missing = tmp_path / "missing.json"
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(missing)])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert any("could not read the config file" in message for message in caplog.messages)

    def test_unreadable_config_file_reports_the_os_error(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ):
        config_path = write_config(tmp_path)

        def unreadable(self: noisy.Crawler, path: str) -> None:
            raise OSError("synthetic failure without strerror")

        monkeypatch.setattr(noisy.Crawler, "load_config_file", unreadable)
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_path)])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert any("synthetic failure" in message for message in caplog.messages)

    def test_invalid_json_exits_with_a_clear_error(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        config_path = tmp_path / "broken.json"
        config_path.write_text("{not valid json", encoding="utf-8")
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_path)])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert any("not valid JSON" in message for message in caplog.messages)

    def test_empty_root_urls_exits_with_a_clear_error(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        config_path = write_config(tmp_path, root_urls=[])
        with (
            mock.patch.object(noisy.cli.logging, "basicConfig"),
            caplog.at_level(logging.ERROR),
            pytest.raises(SystemExit) as exc_info,
        ):
            noisy.main(["--config", str(config_path)])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert any("root_urls" in message for message in caplog.messages)

    def test_config_errors_raised_during_crawl_exit_with_code_one(
        self, config_file: Path, caplog: pytest.LogCaptureFixture
    ):
        def failing_crawl(self: noisy.Crawler) -> None:
            raise ValueError("configuration error: broken at crawl time")

        with (
            mock.patch.object(noisy.Crawler, "crawl", failing_crawl),
            mock.patch.object(noisy.cli.logging, "basicConfig"),
            caplog.at_level(logging.ERROR),
            pytest.raises(SystemExit) as exc_info,
        ):
            noisy.main(["--config", str(config_file)])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert any("broken at crawl time" in message for message in caplog.messages)


class TestDryRun:
    def run_dry_run(self, capsys: pytest.CaptureFixture[str], argv: list[str]) -> str:
        with mock.patch.object(noisy.Crawler, "crawl") as mock_crawl:
            noisy.main([*argv, "--dry-run"])
        mock_crawl.assert_not_called()
        return capsys.readouterr().out

    def test_dry_run_shows_the_effective_configuration(
        self, tmp_path: Path, no_dns: None, capsys: pytest.CaptureFixture[str]
    ):
        config_path = write_config(tmp_path, max_depth=7, min_sleep=2, max_sleep=5)
        out = self.run_dry_run(capsys, ["--config", str(config_path)])
        assert "no network requests will be made" in out
        assert str(config_path) in out
        assert "root URLs (1):" in out
        assert "http://example.com/" in out
        assert "max depth:         7" in out
        assert "sleep per request: 2 to 5 seconds" in out
        assert "none (run until interrupted)" in out
        assert "any public domain" in out
        assert "log level:         info" in out

    def test_dry_run_redacts_sensitive_root_url_parts(
        self, tmp_path: Path, no_dns: None, capsys: pytest.CaptureFixture[str]
    ):
        config_path = write_config(tmp_path, root_urls=["https://example.com/search?token=hunter2#frag"])
        out = self.run_dry_run(capsys, ["--config", str(config_path)])
        assert "https://example.com/search?<redacted>" in out
        assert "hunter2" not in out
        assert "frag" not in out

    def test_dry_run_does_not_echo_blacklist_entries(
        self, tmp_path: Path, no_dns: None, capsys: pytest.CaptureFixture[str]
    ):
        config_path = write_config(tmp_path, blacklisted_urls=["secret-tracker.example/key=abc", "ads."])
        out = self.run_dry_run(capsys, ["--config", str(config_path)])
        assert "blacklisted URLs:  2 entries" in out
        assert "secret-tracker" not in out

    def test_dry_run_marks_a_timeout_override(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        config_path = write_config(tmp_path, timeout=10)
        out = self.run_dry_run(capsys, ["--config", str(config_path), "--timeout", "60"])
        assert "60 seconds (from --timeout)" in out

    def test_dry_run_shows_the_config_file_timeout(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        config_path = write_config(tmp_path, timeout=10)
        out = self.run_dry_run(capsys, ["--config", str(config_path)])
        assert "timeout:           10 seconds" in out
        assert "(from --timeout)" not in out

    def test_dry_run_lists_allowed_domains(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        config_path = write_config(tmp_path, allowed_domains=["example.com", "example.org"])
        out = self.run_dry_run(capsys, ["--config", str(config_path)])
        assert "allowed domains:   example.com, example.org" in out

    def test_dry_run_reflects_the_chosen_verbosity(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        config_path = write_config(tmp_path)
        out = self.run_dry_run(capsys, ["--config", str(config_path), "--quiet"])
        assert "log level:         warning" in out


class TestStats:
    def set_fake_stats(self, crawler: noisy.Crawler) -> None:
        crawler.stats.requests_sent = 9
        crawler.stats.pages_attempted = 7
        crawler.stats.successful_pages = 4
        crawler.stats.failed_pages = 2
        crawler.stats.blocked_pages = 1
        crawler.stats.redirects_followed = 3
        crawler.stats.robots_fetches = 2

    def test_stats_are_printed_after_the_crawl(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        def fake_crawl(crawler: noisy.Crawler) -> None:
            self.set_fake_stats(crawler)

        with mock.patch.object(noisy.Crawler, "crawl", fake_crawl):
            noisy.main(["--config", str(config_file), "--stats", "-q"])
        out = capsys.readouterr().out
        assert "run statistics:" in out
        assert "elapsed time:" in out
        assert "HTTP requests sent:      9" in out
        assert "page fetches attempted:  7" in out
        assert "successful:            4" in out
        assert "failed:                2" in out
        assert "blocked by policy:     1" in out
        assert "redirects followed:      3" in out
        assert "robots.txt fetches:      2" in out

    def test_stats_are_printed_even_when_interrupted(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        def interrupted_crawl(crawler: noisy.Crawler) -> None:
            self.set_fake_stats(crawler)
            raise KeyboardInterrupt

        with mock.patch.object(noisy.Crawler, "crawl", interrupted_crawl):
            noisy.main(["--config", str(config_file), "--stats", "-q"])
        assert "HTTP requests sent:      9" in capsys.readouterr().out

    def test_stats_are_printed_even_on_a_crawl_error(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        def failing_crawl(crawler: noisy.Crawler) -> None:
            raise ValueError("configuration error: broken at crawl time")

        with mock.patch.object(noisy.Crawler, "crawl", failing_crawl), pytest.raises(SystemExit) as exc_info:
            noisy.main(["--config", str(config_file), "--stats", "-q"])
        assert exc_info.value.code == noisy.EXIT_ERROR
        assert "run statistics:" in capsys.readouterr().out

    def test_stats_are_not_printed_without_the_flag(self, config_file: Path, capsys: pytest.CaptureFixture[str]):
        with mock.patch.object(noisy.Crawler, "crawl", lambda crawler: None):
            noisy.main(["--config", str(config_file), "-q"])
        assert "run statistics" not in capsys.readouterr().out

    def test_format_stats_renders_every_counter(self):
        stats = noisy.CrawlStats(
            requests_sent=14,
            pages_attempted=9,
            successful_pages=6,
            failed_pages=2,
            blocked_pages=1,
            redirects_followed=5,
            robots_fetches=3,
        )
        text = noisy.stats.format_stats(stats, 12.34)
        assert "elapsed time:            12.3 seconds" in text
        assert "HTTP requests sent:      14" in text
        assert "page fetches attempted:  9" in text
        assert "successful:            6" in text
        assert "failed:                2" in text
        assert "blocked by policy:     1" in text
        assert "redirects followed:      5" in text
        assert "robots.txt fetches:      3" in text


class TestGracefulShutdown:
    def test_sigterm_handler_raises_keyboard_interrupt(self):
        with pytest.raises(KeyboardInterrupt):
            noisy.cli.handle_stop_signal(signal.SIGTERM, None)

    def test_main_registers_sigterm_handler(self, config_file: Path):
        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file)]),
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.cli.logging, "basicConfig"),
            mock.patch("noisy.cli.signal.signal") as mock_signal,
        ):
            noisy.main()
        mock_signal.assert_called_once_with(signal.SIGTERM, noisy.cli.handle_stop_signal)

    def test_no_signal_handler_is_installed_for_no_network_modes(self, config_file: Path, no_dns: None):
        with (
            mock.patch("noisy.cli.signal.signal") as mock_signal,
            mock.patch.object(sys, "stdout"),
        ):  # silence the dry-run report
            noisy.main(["--config", str(config_file), "--dry-run"])
        mock_signal.assert_not_called()

    def test_keyboard_interrupt_shuts_down_cleanly(self, config_file: Path, caplog: pytest.LogCaptureFixture):
        def interrupted_crawl(self: noisy.Crawler) -> None:
            raise KeyboardInterrupt

        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file)]),
            mock.patch.object(noisy.Crawler, "crawl", interrupted_crawl),
            mock.patch.object(noisy.cli.logging, "basicConfig"),
            caplog.at_level(logging.INFO),
        ):
            noisy.main()  # must not propagate KeyboardInterrupt
        assert any("shutting down" in message for message in caplog.messages)

    def test_session_is_closed_on_every_path(self, config_file: Path):
        with (
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.Crawler, "close") as mock_close,
            mock.patch.object(noisy.cli.logging, "basicConfig"),
        ):
            noisy.main(["--config", str(config_file)])
        mock_close.assert_called_once_with()


def run_cli(*argv: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(NOISY_SCRIPT), *argv],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=REPO_ROOT,
    )


class TestCliSubprocess:
    def test_help_exits_cleanly_and_documents_everything(self):
        result = run_cli("--help")
        assert result.returncode == noisy.EXIT_SUCCESS
        for needle in (
            "--config",
            "--timeout",
            "--log",
            "--version",
            "--validate-config",
            "--dry-run",
            "--stats",
            "--quiet",
            "--verbose",
            "examples:",
            "exit codes:",
        ):
            assert needle in result.stdout, f"--help does not mention {needle}"

    def test_missing_config_fails_with_usage_error(self):
        result = run_cli()
        assert result.returncode == noisy.EXIT_USAGE
        assert "required" in result.stderr

    def test_version_flag(self):
        result = run_cli("--version")
        assert result.returncode == noisy.EXIT_SUCCESS
        assert result.stdout.strip() == f"noisy {PYPROJECT_VERSION}"

    def test_validate_config_succeeds_on_the_repository_config(self):
        result = run_cli("--config", "config.json", "--validate-config")
        assert result.returncode == noisy.EXIT_SUCCESS
        assert result.stdout.startswith("OK:")

    def test_validate_config_reports_errors_without_a_traceback(self, tmp_path: Path):
        config_path = write_config(tmp_path, min_sleep=5, max_sleep=1)
        result = run_cli("--config", str(config_path), "--validate-config")
        assert result.returncode == noisy.EXIT_ERROR
        assert "min_sleep" in result.stderr
        assert "Traceback" not in result.stderr

    def test_missing_config_file_reports_no_traceback(self, tmp_path: Path):
        result = run_cli("--config", str(tmp_path / "missing.json"))
        assert result.returncode == noisy.EXIT_ERROR
        assert "could not read the config file" in result.stderr
        assert "Traceback" not in result.stderr

    def test_dry_run_prints_redacted_settings_and_exits(self, tmp_path: Path):
        config_path = write_config(tmp_path, root_urls=["https://example.com/?apikey=sekret"])
        result = run_cli("--config", str(config_path), "--dry-run", "--timeout", "120")
        assert result.returncode == noisy.EXIT_SUCCESS
        assert "sekret" not in result.stdout
        assert "https://example.com/?<redacted>" in result.stdout
        assert "120 seconds (from --timeout)" in result.stdout

    def test_conflicting_flags_exit_with_usage_error(self):
        result = run_cli("--config", "config.json", "--quiet", "--verbose")
        assert result.returncode == noisy.EXIT_USAGE
        assert "not allowed with" in result.stderr
