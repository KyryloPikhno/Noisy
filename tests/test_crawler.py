"""Pytest unit tests for crawler internals that the unittest suite does not cover.

All HTTP interaction is mocked; no real network traffic is generated.
"""

from __future__ import annotations

import itertools
import json
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import requests
from urllib3.exceptions import LocationParseError

import noisy

REPO_ROOT = Path(__file__).resolve().parent.parent


def make_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "max_depth": 25,
        "min_sleep": 0,
        "max_sleep": 1,
        "timeout": False,
        "root_urls": ["http://example.com"],
        "blacklisted_urls": ["https://blocked.example"],
        "user_agents": ["test-agent"],
    }
    config.update(overrides)
    return config


def make_crawler(**overrides: Any) -> noisy.Crawler:
    crawler = noisy.Crawler()
    crawler.set_config(make_config(**overrides))
    return crawler


def make_response(content: bytes, content_type: str = "text/html") -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = content
    response._content_consumed = True  # lets iter_content() replay the canned body
    response.headers["Content-Type"] = content_type
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    return response


class TestBrowseFromLinks:
    def test_follows_links_and_replaces_link_list(self):
        crawler = make_crawler(max_depth=2)
        crawler._start_time = time.monotonic()
        crawler._links = ["https://a.example/start"]
        body = b'<a href="https://a.example/1">1</a><a href="https://a.example/2">2</a>'
        with (
            mock.patch.object(crawler, "_request", return_value=make_response(body)) as mock_request,
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
            mock.patch.object(crawler, "_extract_urls", wraps=crawler._extract_urls) as extract_spy,
        ):
            crawler._browse_from_links()
        # depth 0 and 1 browsed, traversal stopped at max_depth=2
        assert mock_request.call_count == 2
        assert mock_sleep.call_count == 2
        assert crawler._links == ["https://a.example/1", "https://a.example/2"]
        # regression test: each visited page is parsed exactly once
        assert extract_spy.call_count == 2

    def test_dead_end_link_is_removed_and_blacklisted(self):
        crawler = make_crawler(max_depth=5)
        crawler._start_time = time.monotonic()
        crawler._links = ["https://a.example/only"]
        # a page with a single link is treated as a dead end
        body = b'<a href="https://a.example/other">x</a>'
        with (
            mock.patch.object(crawler, "_request", return_value=make_response(body)),
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler._browse_from_links()
        assert crawler._links == []
        assert "https://a.example/only" in crawler._config["blacklisted_urls"]

    def test_returns_immediately_when_no_links(self):
        crawler = make_crawler()
        crawler._links = []
        with mock.patch.object(crawler, "_request") as mock_request:
            crawler._browse_from_links()
        mock_request.assert_not_called()

    def test_returns_immediately_at_max_depth(self):
        crawler = make_crawler(max_depth=3)
        crawler._links = ["https://a.example/page"]
        with mock.patch.object(crawler, "_request") as mock_request:
            crawler._browse_from_links(depth=3)
        mock_request.assert_not_called()

    def test_raises_crawler_timed_out_when_timeout_reached(self):
        crawler = make_crawler(timeout=0)
        crawler._start_time = time.monotonic()
        crawler._links = ["https://a.example/page"]
        with pytest.raises(noisy.Crawler.CrawlerTimedOut):
            crawler._browse_from_links()


class TestCrawlErrorHandling:
    def _crawl_with_side_effects(self, *side_effects: BaseException) -> noisy.Crawler:
        """Runs crawl() where _request first raises the given errors; the
        timeout check is stubbed to allow one loop per error (plus one healthy
        loop), then to report the timeout as reached."""
        crawler = make_crawler(timeout=60)
        effects = iter(side_effects)
        timeout_checks = itertools.chain([False] * (len(side_effects) + 1), itertools.repeat(True))

        def fake_request(url: str) -> requests.Response:
            try:
                raise next(effects)
            except StopIteration:
                return make_response(b'<a href="https://a.example/1">1</a><a href="https://a.example/2">2</a>')

        with (
            mock.patch.object(crawler, "_request", side_effect=fake_request),
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=timeout_checks),
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler.crawl()
        return crawler

    def test_crawl_survives_memory_error(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level("WARNING"):
            self._crawl_with_side_effects(MemoryError())
        assert any("exhausting the memory" in message for message in caplog.messages)

    def test_crawl_survives_location_parse_error(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level("WARNING"):
            self._crawl_with_side_effects(LocationParseError("bad url"))
        assert any("Error encountered during parsing" in message for message in caplog.messages)

    def test_crawl_logs_timeout_exit(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level("INFO"):
            self._crawl_with_side_effects()
        assert any("Timeout has exceeded" in message for message in caplog.messages)


class TestConfigLoading:
    def test_missing_config_file_raises(self, tmp_path: Path):
        crawler = noisy.Crawler()
        with pytest.raises(FileNotFoundError):
            crawler.load_config_file(str(tmp_path / "does-not-exist.json"))

    def test_invalid_json_config_raises(self, tmp_path: Path):
        config_path = tmp_path / "broken.json"
        config_path.write_text("{not valid json", encoding="utf-8")
        crawler = noisy.Crawler()
        with pytest.raises(json.JSONDecodeError):
            crawler.load_config_file(str(config_path))

    def test_repository_config_is_valid(self):
        crawler = noisy.Crawler()
        crawler.load_config_file(str(REPO_ROOT / "config.json"))
        config = crawler._config

        for key in ("max_depth", "min_sleep", "max_sleep", "timeout", "root_urls", "blacklisted_urls", "user_agents"):
            assert key in config, f"config.json is missing required key {key!r}"

        assert config["root_urls"], "config.json must provide at least one root URL"
        assert config["user_agents"], "config.json must provide at least one user agent"
        assert config["min_sleep"] < config["max_sleep"]
        for url in config["root_urls"]:
            assert noisy.Crawler._is_valid_url(url), f"invalid root URL in config.json: {url!r}"


class TestUrlValidation:
    @pytest.mark.parametrize(
        "url",
        [
            # structurally valid; the non-public address policy is enforced
            # separately (see test_security.py)
            "http://192.168.1.1/admin",
            "https://example.com:8443/path",
        ],
    )
    def test_accepts_valid_urls(self, url: str):
        assert noisy.Crawler._is_valid_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "example.com/no-scheme",
            "data:text/plain;base64,AAAA",
            "tel:+15551234567",
            # security hardening: only http/https may generate traffic
            "ftp://files.example.com/pub",
            "",
        ],
    )
    def test_rejects_invalid_urls(self, url: str):
        assert not noisy.Crawler._is_valid_url(url)
