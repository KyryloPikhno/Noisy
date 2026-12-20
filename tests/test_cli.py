"""Tests for the command line interface (noisy.main)."""

from __future__ import annotations

import json
import logging
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import noisy

REPO_ROOT = Path(__file__).resolve().parent.parent
NOISY_SCRIPT = REPO_ROOT / "noisy.py"


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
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
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def run_main(argv: list[str]) -> list[noisy.Crawler]:
    """Runs noisy.main() with crawl() stubbed out; returns the crawler instances."""
    crawlers: list[noisy.Crawler] = []

    def fake_crawl(self: noisy.Crawler) -> None:
        crawlers.append(self)

    with (
        mock.patch.object(sys, "argv", ["noisy", *argv]),
        mock.patch.object(noisy.Crawler, "crawl", fake_crawl),
        mock.patch.object(noisy.logging, "basicConfig"),
    ):
        noisy.main()
    return crawlers


class TestMain:
    def test_config_argument_is_required(self, capsys: pytest.CaptureFixture[str]):
        with mock.patch.object(sys, "argv", ["noisy"]), pytest.raises(SystemExit) as exc_info:
            noisy.main()
        assert exc_info.value.code == 2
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

    def test_log_level_is_applied(self, config_file: Path):
        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file), "--log", "debug"]),
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.logging, "basicConfig") as mock_basic_config,
        ):
            noisy.main()
        mock_basic_config.assert_called_once_with(level=logging.DEBUG)

    def test_unknown_log_level_raises(self, config_file: Path):
        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file), "--log", "nosuchlevel"]),
            pytest.raises(AttributeError),
        ):
            noisy.main()

    def test_missing_config_file_raises(self, tmp_path: Path):
        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(tmp_path / "missing.json")]),
            mock.patch.object(noisy.logging, "basicConfig"),
            pytest.raises(FileNotFoundError),
        ):
            noisy.main()


class TestConfigErrors:
    def test_empty_root_urls_exits_with_a_clear_error(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        config_path = tmp_path / "empty-roots.json"
        config: dict[str, Any] = {
            "max_depth": 3,
            "min_sleep": 0,
            "max_sleep": 1,
            "timeout": False,
            "root_urls": [],
            "blacklisted_urls": [],
            "user_agents": ["test-agent"],
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")

        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_path)]),
            mock.patch.object(noisy.logging, "basicConfig"),
            caplog.at_level(logging.ERROR),
            pytest.raises(SystemExit) as exc_info,
        ):
            noisy.main()
        assert exc_info.value.code == 1
        assert any("root_urls" in message for message in caplog.messages)

    def test_config_errors_raised_during_crawl_exit_with_code_one(
        self, config_file: Path, caplog: pytest.LogCaptureFixture
    ):
        def failing_crawl(self: noisy.Crawler) -> None:
            raise ValueError("configuration error: broken at crawl time")

        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file)]),
            mock.patch.object(noisy.Crawler, "crawl", failing_crawl),
            mock.patch.object(noisy.logging, "basicConfig"),
            caplog.at_level(logging.ERROR),
            pytest.raises(SystemExit) as exc_info,
        ):
            noisy.main()
        assert exc_info.value.code == 1
        assert any("broken at crawl time" in message for message in caplog.messages)


class TestGracefulShutdown:
    def test_sigterm_handler_raises_keyboard_interrupt(self):
        with pytest.raises(KeyboardInterrupt):
            noisy._handle_stop_signal(signal.SIGTERM, None)

    def test_main_registers_sigterm_handler(self, config_file: Path):
        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file)]),
            mock.patch.object(noisy.Crawler, "crawl", lambda self: None),
            mock.patch.object(noisy.logging, "basicConfig"),
            mock.patch("noisy.signal.signal") as mock_signal,
        ):
            noisy.main()
        mock_signal.assert_called_once_with(signal.SIGTERM, noisy._handle_stop_signal)

    def test_keyboard_interrupt_shuts_down_cleanly(self, config_file: Path, caplog: pytest.LogCaptureFixture):
        def interrupted_crawl(self: noisy.Crawler) -> None:
            raise KeyboardInterrupt

        with (
            mock.patch.object(sys, "argv", ["noisy", "--config", str(config_file)]),
            mock.patch.object(noisy.Crawler, "crawl", interrupted_crawl),
            mock.patch.object(noisy.logging, "basicConfig"),
            caplog.at_level(logging.INFO),
        ):
            noisy.main()  # must not propagate KeyboardInterrupt
        assert any("shutting down" in message for message in caplog.messages)


class TestCliSmoke:
    def test_help_exits_cleanly(self):
        result = subprocess.run(
            [sys.executable, str(NOISY_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=REPO_ROOT,
        )
        assert result.returncode == 0
        assert "--config" in result.stdout
        assert "--timeout" in result.stdout

    def test_missing_config_fails_with_usage_error(self):
        result = subprocess.run(
            [sys.executable, str(NOISY_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=REPO_ROOT,
        )
        assert result.returncode == 2
        assert "required" in result.stderr
