"""Regression tests for crawler reliability bugs.

Each test here pins a confirmed bug: the global timeout being ignored on some
execution paths, recursion-based traversal, sleep-range crashes, unbounded
response bodies, missing 429 handling, redirect base URLs, and ungraceful
shutdown. All HTTP interaction is mocked; no network traffic is generated.
"""

from __future__ import annotations

import datetime
from email.utils import format_datetime
from typing import Any
from unittest import mock

import pytest
import requests

import noisy


def make_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "max_depth": 25,
        "min_sleep": 0,
        "max_sleep": 1,
        "timeout": False,
        "root_urls": ["http://example.com"],
        "blacklisted_urls": [],
        "user_agents": ["test-agent"],
    }
    config.update(overrides)
    return config


def make_crawler(**overrides: Any) -> noisy.Crawler:
    crawler = noisy.Crawler()
    crawler.set_config(make_config(**overrides))
    return crawler


def make_request_crawler(**overrides: Any) -> noisy.Crawler:
    """A crawler for unit tests that drive _request with a mocked session:
    the public-destination policy is disabled (tested in test_security.py) so
    the fake hostnames here never cause a DNS lookup, and robots.txt lookups
    answer "allowed" without a fetch."""
    crawler = noisy.Crawler(allow_non_public_destinations=True)
    crawler.set_config(make_config(**overrides))
    crawler._robots_allows = mock.Mock(return_value=True)
    return crawler


def make_response(
    content: bytes,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    url: str | None = None,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response._content_consumed = True  # lets iter_content() replay the canned body
    response.headers["Content-Type"] = "text/html"
    for key, value in (headers or {}).items():
        response.headers[key] = value
    if url is not None:
        response.url = url
    return response


TWO_LINKS = b'<a href="https://a.example/1">1</a><a href="https://a.example/2">2</a>'


class TestGlobalTimeout:
    """The timeout must end crawl() on every path (old code looped forever)."""

    def test_timeout_ends_crawl_when_root_is_unreachable(self):
        crawler = make_crawler(timeout=1)
        # monotonic readings: crawl start, 1st loop check, retry-sleep bound,
        # 2nd loop check (past the deadline)
        clock = iter([0.0, 0.1, 0.2, 5.0])
        with (
            mock.patch("noisy.crawler.time.monotonic", side_effect=clock),
            mock.patch.object(crawler, "_request", side_effect=requests.exceptions.ConnectionError) as mock_request,
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler.crawl()  # old code: infinite loop
        assert mock_request.call_count == 1
        mock_sleep.assert_called_once()  # failed roots are paced, not hammered

    def test_timeout_ends_crawl_when_root_page_has_no_links(self):
        crawler = make_crawler(timeout=1)
        # crawl start, 1st loop check, dead-end-sleep bound, 2nd loop check
        clock = iter([0.0, 0.1, 0.2, 5.0])
        with (
            mock.patch("noisy.crawler.time.monotonic", side_effect=clock),
            mock.patch.object(crawler, "_request", return_value=make_response(b"<html>no links</html>")),
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler.crawl()  # old code: infinite loop

    def test_timeout_zero_ends_crawl_before_any_request(self):
        crawler = make_crawler(timeout=0)
        with mock.patch.object(crawler, "_request") as mock_request:
            crawler.crawl()
        mock_request.assert_not_called()


class TestIterativeTraversal:
    def test_large_max_depth_does_not_hit_the_recursion_limit(self):
        # old code recursed once per visited link and crashed past ~1000
        crawler = make_crawler(max_depth=5000)
        crawler._start_time = 0.0
        crawler._links = ["https://a.example/start"]
        with (
            mock.patch.object(crawler, "_request", return_value=make_response(TWO_LINKS)) as mock_request,
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler._browse_from_links()  # old code: RecursionError
        assert mock_request.call_count == 5000


class TestSleepRange:
    def test_equal_min_and_max_sleep_does_not_crash(self):
        # old code used random.randrange(min, max), which raises ValueError
        # on an empty range such as (3, 3)
        crawler = make_crawler(min_sleep=3, max_sleep=3, max_depth=1)
        crawler._start_time = 0.0
        crawler._links = ["https://a.example/start"]
        with (
            mock.patch.object(crawler, "_request", return_value=make_response(TWO_LINKS)),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler._browse_from_links()  # old code: ValueError
        mock_sleep.assert_called_once_with(3.0)


class TestRateLimiting:
    def test_429_sleeps_for_retry_after_then_raises(self):
        crawler = make_request_crawler()
        response = make_response(b"", status_code=429, headers={"Retry-After": "2"})
        with (
            mock.patch.object(crawler._session, "get", return_value=response),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
            pytest.raises(requests.exceptions.HTTPError),
        ):
            crawler._request("https://a.example/limited")
        mock_sleep.assert_called_once_with(2.0)

    def test_retry_after_is_capped(self):
        crawler = make_crawler()
        response = make_response(b"", status_code=429, headers={"Retry-After": "99999"})
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once_with(noisy.RATE_LIMIT_BACKOFF_CAP)

    def test_unparsable_retry_after_falls_back_to_a_short_pause(self):
        crawler = make_crawler()
        response = make_response(b"", status_code=429, headers={"Retry-After": "soon"})
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once_with(1.0)

    def test_http_date_retry_after_in_the_past_means_no_pause(self):
        crawler = make_crawler()
        response = make_response(b"", status_code=429, headers={"Retry-After": "Fri, 31 Dec 1999 23:59:59 GMT"})
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once_with(0.0)

    def test_http_date_retry_after_in_the_future_is_honored_up_to_the_cap(self):
        crawler = make_crawler()
        retry_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        response = make_response(b"", status_code=429, headers={"Retry-After": format_datetime(retry_at)})
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once_with(noisy.RATE_LIMIT_BACKOFF_CAP)

    def test_backoff_never_exceeds_the_remaining_timeout(self):
        crawler = make_crawler(timeout=10)
        crawler._start_time = 0.0
        response = make_response(b"", status_code=429, headers={"Retry-After": "8"})
        with (
            mock.patch("noisy.crawler.time.monotonic", return_value=7.0),  # 3s left
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once_with(3.0)


class TestResponseSizeLimit:
    def test_body_is_truncated_at_max_response_size(self):
        crawler = make_request_crawler()
        big_body = b"x" * 5000
        with (
            mock.patch.object(crawler._session, "get", return_value=make_response(big_body)),
            mock.patch.object(noisy.crawler, "MAX_RESPONSE_SIZE", 1000),
        ):
            response = crawler._request("https://a.example/huge")
        assert len(response.content) == 1000

    def test_small_body_is_kept_intact(self):
        crawler = make_request_crawler()
        with mock.patch.object(crawler._session, "get", return_value=make_response(b"<html>tiny</html>")):
            response = crawler._request("https://a.example/tiny")
        assert response.content == b"<html>tiny</html>"


class TestRedirectsAndBadUrls:
    def test_relative_links_resolve_against_the_redirected_url(self):
        crawler = make_crawler(max_depth=1)
        crawler._start_time = 0.0
        crawler._links = ["https://orig.example/start"]
        body = b'<a href="one">1</a><a href="two">2</a>'
        response = make_response(body, url="https://final.example/dir/")
        with (
            mock.patch.object(crawler, "_request", return_value=response),
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler._browse_from_links()
        assert crawler._links == ["https://final.example/dir/one", "https://final.example/dir/two"]

    def test_malformed_url_is_blacklisted_instead_of_crashing(self):
        crawler = make_crawler(max_depth=5)
        crawler._start_time = 0.0
        # requests rejects this URL while preparing it, before any connection
        crawler._links = ["http://[invalid-ipv6/"]
        with mock.patch("noisy.crawler.time.sleep"):
            crawler._browse_from_links()
        assert crawler._links == []
        assert "http://[invalid-ipv6/" in crawler._config["blacklisted_urls"]


class TestConfigValidation:
    def test_empty_root_urls_raises_a_clear_error(self):
        crawler = noisy.Crawler()
        with pytest.raises(ValueError, match="root_urls"):
            crawler.set_config(make_config(root_urls=[]))

    def test_crawl_still_guards_against_a_directly_injected_empty_config(self):
        # set_config validates, but crawl() keeps its own guard for configs
        # assigned without validation
        crawler = noisy.Crawler()
        crawler._config = make_config(root_urls=[])
        with pytest.raises(ValueError, match="root_urls"):
            crawler.crawl()


class TestFailurePacing:
    def test_failed_root_retry_is_paced_even_with_zero_sleeps(self):
        # regression test: with min_sleep == max_sleep == 0 a dead root used
        # to be retried in a tight loop; failures now pause at least
        # MIN_FAILURE_PAUSE seconds
        crawler = make_crawler(min_sleep=0, max_sleep=0)
        with (
            mock.patch.object(crawler, "_request", side_effect=requests.exceptions.ConnectionError),
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=[False, True]),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler.crawl()
        mock_sleep.assert_called_once_with(noisy.MIN_FAILURE_PAUSE)


class TestStreamingTimeout:
    def test_streaming_aborts_when_the_timeout_expires_mid_body(self):
        # a server dripping an endless body cannot stall the crawler past its
        # global timeout: the chunk loop re-checks the deadline
        crawler = make_request_crawler(timeout=10)
        crawler._start_time = 0.0
        big_body = b"x" * 200_000
        with (
            mock.patch.object(crawler._session, "get", return_value=make_response(big_body)),
            mock.patch("noisy.crawler.time.monotonic", return_value=100.0),  # deadline passed
            pytest.raises(noisy.Crawler.CrawlerTimedOut),
        ):
            crawler._request("https://a.example/slow-drip")
