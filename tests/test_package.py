"""Regression tests for the package layout and backward compatibility.

The refactoring from a single noisy.py module into the noisy package must
keep every historical entry point working: ``import noisy`` public names,
the ``noisy`` console script (tested via test_cli), ``python -m noisy`` and
the repo-root ``python noisy.py`` launcher.
"""

from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

import noisy

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestPublicApi:
    def test_all_exported_names_exist(self):
        for name in noisy.__all__:
            assert hasattr(noisy, name), f"noisy.__all__ names {name!r} but the package does not provide it"

    def test_the_historical_public_names_are_importable(self):
        # the pre-package flat module exposed these; existing user code
        # (including the CI smoke test) relies on them
        assert noisy.Crawler is noisy.crawler.Crawler
        assert noisy.CrawlStats is noisy.stats.CrawlStats
        assert noisy.BlockedRequestError is noisy.exceptions.BlockedRequestError
        assert noisy.main is noisy.cli.main
        assert (noisy.EXIT_SUCCESS, noisy.EXIT_ERROR, noisy.EXIT_USAGE) == (0, 1, 2)

    def test_crawler_timed_out_keeps_its_nested_spelling(self):
        assert noisy.Crawler.CrawlerTimedOut is noisy.exceptions.CrawlerTimedOut
        assert issubclass(noisy.Crawler.CrawlerTimedOut, Exception)

    def test_blocked_request_error_is_a_connection_error(self):
        # callers that catch requests.exceptions.RequestException must keep
        # catching policy blocks too
        import requests

        assert issubclass(noisy.BlockedRequestError, requests.exceptions.ConnectionError)


class TestEntryPoints:
    def test_python_dash_m_noisy_runs_the_cli(self):
        result = subprocess.run(
            [sys.executable, "-m", "noisy", "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=REPO_ROOT,
        )
        assert result.returncode == noisy.EXIT_SUCCESS
        assert result.stdout.startswith("noisy ")

    def test_dunder_main_invokes_the_cli_in_process(self, capsys: pytest.CaptureFixture[str]):
        with (
            mock.patch.object(sys, "argv", ["noisy", "--version"]),
            pytest.raises(SystemExit) as exc_info,
        ):
            runpy.run_module("noisy", run_name="__main__")
        assert exc_info.value.code == noisy.EXIT_SUCCESS
        assert capsys.readouterr().out.startswith("noisy ")

    def test_repo_root_launcher_script_still_works(self):
        # `python noisy.py --config ...` is the documented historical
        # invocation (and what the systemd example uses)
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "noisy.py"), "--config", "config.json", "--validate-config"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=REPO_ROOT,
        )
        assert result.returncode == noisy.EXIT_SUCCESS
        assert result.stdout.startswith("OK:")
