"""Regression tests for crawler correctness edge cases.

Each test pins a confirmed bug: Retry-After values that crashed or silently
disabled the backoff, run statistics that miscounted requests and redirects,
dead links poisoning whole sites through the substring blacklist,
configuration values that passed validation and then crashed the crawl,
mangled non-ASCII redirect targets, and misleading or unsafe log output.
HTTP is mocked or served by the local loopback test server; the conftest
guard blocks everything else.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import math
import os
import subprocess
import sys
import time
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import requests
from test_integration import LocalSite
from test_integration import make_crawler as make_integration_crawler
from test_security import make_config, make_crawler, make_redirect, make_response
from urllib3.exceptions import LocationParseError, ProtocolError

import noisy
from noisy import http_client
from noisy.security import printable, redact_url

REPO_ROOT = Path(__file__).resolve().parent.parent

TWO_LINKS = b'<a href="https://a.example/1">1</a><a href="https://a.example/2">2</a>'


@pytest.fixture
def site():
    with LocalSite() as local_site:
        yield local_site


def make_mocked_crawler(**overrides: Any) -> noisy.Crawler:
    """A crawler whose session is going to be mocked: the DNS pre-flight is
    off (fake hostnames) and robots.txt answers "allowed" without a fetch."""
    crawler = make_crawler(allow_non_public=True, **overrides)
    crawler._robots_allows = mock.Mock(return_value=True)
    return crawler


def http_date(moment: datetime.datetime) -> str:
    return format_datetime(moment, usegmt=True)


def in_one_hour() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)


class TestRetryAfterParsing:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("0", 0.0),
            ("5", 5.0),
            ("2.5", 2.5),
            (" 7 ", 7.0),
            ("99999999999999999999", 1e20),
            # float() spells these out; they mean "longer than any cap"
            ("inf", math.inf),
            ("Infinity", math.inf),
            ("1e400", math.inf),
        ],
    )
    def test_delay_seconds_are_taken_as_given(self, value: str, expected: float):
        assert noisy.Crawler._parse_retry_after(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "   ",
            "soon",
            "nan",
            "NaN",
            "-nan",
            "-1",
            "-0.5",
            "-inf",
            "5, 10",
            "0x10",
            # date fields that overflow the C integers behind datetime
            "Fri, 31 Dec 99999999999999999999 23:59:59 GMT",
            "Fri, 31 Dec 2099 23:59:59 +99999999999999999999",
            "Fri, 32 Dec 2099 23:59:59 GMT",
            "Fri, 31 Dec 2099 25:61:61 GMT",
        ],
    )
    def test_unusable_values_fall_back_to_the_default_pause(self, value: str):
        assert noisy.Crawler._parse_retry_after(value) == noisy.constants.RATE_LIMIT_DEFAULT_BACKOFF

    def test_a_future_http_date_is_the_time_left_until_then(self):
        delay = noisy.Crawler._parse_retry_after(http_date(in_one_hour()))
        assert 3590 < delay <= 3600

    @pytest.mark.parametrize("value", ["Fri, 31 Dec 1999 23:59:59 GMT", "Sunday, 06-Nov-94 08:49:37 GMT"])
    def test_a_past_http_date_means_no_wait(self, value: str):
        assert noisy.Crawler._parse_retry_after(value) == 0.0

    def test_a_far_future_http_date_is_finite_and_left_to_the_caps(self):
        assert noisy.Crawler._parse_retry_after("Fri, 31 Dec 9999 23:59:59 GMT") > noisy.RATE_LIMIT_COOLDOWN_CAP

    @pytest.mark.parametrize("zone", ["", " -0000"])
    def test_an_http_date_without_a_zone_is_gmt(self, zone: str):
        # HTTP dates are always GMT (RFC 9110); the obsolete asctime form does
        # not even carry a zone. These used to be discarded as unparsable.
        value = in_one_hour().strftime("%a, %d %b %Y %H:%M:%S") + zone
        delay = noisy.Crawler._parse_retry_after(value)
        assert 3590 < delay <= 3600

    def test_the_asctime_form_is_understood(self):
        value = in_one_hour().strftime("%a %b %d %H:%M:%S %Y")
        delay = noisy.Crawler._parse_retry_after(value)
        assert 3590 < delay <= 3600


class TestRetryAfterBackoff:
    def backoff(self, value: str | None, **overrides: Any) -> tuple[noisy.Crawler, float]:
        crawler = make_crawler(**overrides)
        headers = {} if value is None else {"Retry-After": value}
        response = make_response(status_code=429, headers=headers, url="https://a.example/x")
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once()
        return crawler, mock_sleep.call_args.args[0]

    def cooldown_left(self, crawler: noisy.Crawler) -> float:
        return crawler._origin_cooldowns[("https", "a.example", 443)] - time.monotonic()

    @pytest.mark.parametrize("value", ["nan", "-5", "-inf", "garbage", None])
    def test_unusable_headers_get_the_default_pause_and_cooldown(self, value: str | None):
        # "nan" and negative numbers used to mean "no pause and no cooldown"
        crawler, slept = self.backoff(value)
        assert slept == noisy.constants.RATE_LIMIT_DEFAULT_BACKOFF
        assert 0 < self.cooldown_left(crawler) <= noisy.constants.RATE_LIMIT_DEFAULT_BACKOFF

    @pytest.mark.parametrize("value", ["inf", "1e400", "99999999999999999999", "Fri, 31 Dec 9999 23:59:59 GMT"])
    def test_oversized_values_are_capped(self, value: str):
        crawler, slept = self.backoff(value)
        assert slept == noisy.RATE_LIMIT_BACKOFF_CAP
        assert noisy.RATE_LIMIT_COOLDOWN_CAP - 5 < self.cooldown_left(crawler) <= noisy.RATE_LIMIT_COOLDOWN_CAP

    def test_zero_means_no_pause_and_no_cooldown(self):
        crawler, slept = self.backoff("0")
        assert slept == 0.0
        assert crawler._origin_cooldowns == {}

    def test_oversized_values_stay_within_the_global_deadline(self):
        crawler = make_crawler(timeout=10)
        crawler._start_time = 0.0
        response = make_response(status_code=429, headers={"Retry-After": "inf"}, url="https://a.example/x")
        with (
            mock.patch("noisy.crawler.time.monotonic", return_value=8.0),  # 2s left
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler._backoff_on_rate_limit(response)
        mock_sleep.assert_called_once_with(2.0)

    @pytest.mark.parametrize(
        "value",
        [
            "Fri, 31 Dec 99999999999999999999 23:59:59 GMT",
            "Fri, 31 Dec 2099 23:59:59 +99999999999999999999",
        ],
    )
    def test_an_overflowing_date_cannot_crash_the_crawl(self, value: str):
        # regression test: these raised OverflowError, which no handler up
        # the stack caught, so a single response header killed the crawler
        crawler = make_mocked_crawler(timeout=60)
        response = make_response(status_code=429, headers={"Retry-After": value}, url="http://example.com/")
        with (
            mock.patch.object(crawler._session, "get", return_value=response),
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=[False, True]),
            mock.patch("noisy.crawler.time.sleep") as mock_sleep,
        ):
            crawler.crawl()  # old code: OverflowError
        assert mock.call(noisy.constants.RATE_LIMIT_DEFAULT_BACKOFF) in mock_sleep.call_args_list
        assert crawler.stats.failed_pages == 1


def stats_of(crawler: noisy.Crawler) -> dict[str, int]:
    return {name: count for name, count in dataclasses.asdict(crawler.stats).items() if count}


class TestRequestAccounting:
    """requests_sent counts every request that is issued, at the moment it is
    issued; redirects_followed counts the hops whose request was issued."""

    @pytest.mark.parametrize(
        "failure",
        [
            requests.exceptions.ReadTimeout("no answer in time"),
            requests.exceptions.ConnectTimeout("no connection in time"),
            requests.exceptions.ConnectionError("connection reset"),
            requests.exceptions.SSLError("handshake failed"),
            requests.exceptions.ChunkedEncodingError("connection broken"),
        ],
    )
    def test_requests_that_get_no_answer_are_still_counted_as_sent(self, failure: Exception):
        # regression test: the counter was only bumped once a response had
        # arrived, so timeouts and resets were missing from the wire total
        crawler = make_mocked_crawler()
        with mock.patch.object(crawler._session, "get", side_effect=failure), pytest.raises(type(failure)):
            crawler._request("https://a.example/page")
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "failed_pages": 1}

    def test_an_interrupted_request_is_counted_as_sent_but_has_no_outcome(self):
        crawler = make_mocked_crawler()
        with (
            mock.patch.object(crawler._session, "get", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            crawler._request("https://a.example/page")
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1}

    @pytest.mark.parametrize(
        "failure",
        [
            requests.exceptions.InvalidURL("URL has an invalid label."),
            LocationParseError("'host', label empty or too long"),
        ],
    )
    def test_a_request_to_an_unusable_url_is_not_counted_as_sent(self, failure: Exception):
        crawler = make_mocked_crawler()
        answers = [make_redirect("/next"), failure]
        with mock.patch.object(crawler._session, "get", side_effect=answers), pytest.raises(type(failure)):
            crawler._request("https://a.example/start")
        # the first request was sent; the hop that could not be addressed was neither sent nor followed
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "failed_pages": 1}

    @pytest.mark.parametrize("location", ["/caf\u00e9", "http://[bad/"])
    def test_a_redirect_the_http_library_cannot_read_was_still_sent(self, site: LocalSite, location: str):
        # requests does its own bookkeeping on a redirect answer and raises
        # a ValueError on a target that is not UTF-8 or cannot be parsed;
        # the request had been sent and answered all the same
        site.add_redirect("/start", location)
        crawler = make_integration_crawler(site)
        crawler._robots_allows = mock.Mock(return_value=True)
        with pytest.raises(ValueError):  # whichever ValueError: the library's choice, not ours
            crawler._request(site.base_url + "/start")
        assert site.requested_paths == ["/start"]
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "failed_pages": 1}

    def test_an_answer_with_contradictory_headers_was_still_sent(self, site: LocalSite):
        site.add_page("/odd", "x", headers={"Content-Length": "1, 2"})
        crawler = make_integration_crawler(site)
        crawler._robots_allows = mock.Mock(return_value=True)
        with pytest.raises(requests.exceptions.InvalidHeader):
            crawler._request(site.base_url + "/odd")
        assert site.requested_paths == ["/odd"]
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "failed_pages": 1}

    def test_the_http_stack_refuses_an_unusable_host_before_sending_anything(self):
        # the real session this time: an empty host label passes the URL
        # checks and is rejected while the request is being prepared
        crawler = make_mocked_crawler()
        with pytest.raises(requests.exceptions.InvalidURL):
            crawler._request("http://.example.com/")
        assert stats_of(crawler) == {"pages_attempted": 1, "failed_pages": 1}

    def test_a_request_refused_by_policy_is_not_sent(self):
        crawler = make_mocked_crawler()
        with mock.patch.object(crawler._session, "get") as mock_get, pytest.raises(noisy.BlockedRequestError):
            crawler._request("https://blocked.example/page")
        mock_get.assert_not_called()
        assert stats_of(crawler) == {"pages_attempted": 1, "blocked_pages": 1}

    def test_a_followed_redirect_is_counted_once(self):
        crawler = make_mocked_crawler()
        answers = [make_redirect("/next"), make_response(TWO_LINKS, url="https://a.example/next")]
        with mock.patch.object(crawler._session, "get", side_effect=answers):
            crawler._request("https://a.example/start")
        assert stats_of(crawler) == {
            "requests_sent": 2,
            "pages_attempted": 1,
            "successful_pages": 1,
            "redirects_followed": 1,
        }

    @pytest.mark.parametrize(
        "location",
        [
            "ftp://files.example/pub",
            "http://user:secret@a.example/",
            "https://blocked.example/promo",
            "http://outside.example/",
        ],
    )
    def test_a_refused_redirect_is_not_counted_as_followed(self, location: str):
        # regression test: the hop was counted before its target had been
        # validated, so refused redirects were reported as followed
        crawler = make_mocked_crawler(allowed_domains=["a.example", "blocked.example", "example.com"])
        with (
            mock.patch.object(crawler._session, "get", return_value=make_redirect(location)) as mock_get,
            pytest.raises(noisy.BlockedRequestError),
        ):
            crawler._request("https://a.example/start")
        mock_get.assert_called_once()
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "blocked_pages": 1}

    def test_a_redirect_into_a_cooling_origin_is_not_counted_as_followed(self):
        crawler = make_mocked_crawler()
        crawler._record_rate_limit_cooldown("https://cooling.example/", 300)
        with (
            mock.patch.object(crawler._session, "get", return_value=make_redirect("https://cooling.example/x")),
            pytest.raises(noisy.BlockedRequestError, match="left alone"),
        ):
            crawler._request("https://a.example/start")
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "blocked_pages": 1}

    def test_a_redirect_whose_request_fails_was_still_followed(self):
        crawler = make_mocked_crawler()
        answers = [make_redirect("/next"), requests.exceptions.ReadTimeout("no answer")]
        with (
            mock.patch.object(crawler._session, "get", side_effect=answers),
            pytest.raises(requests.exceptions.Timeout),
        ):
            crawler._request("https://a.example/start")
        assert stats_of(crawler) == {
            "requests_sent": 2,
            "pages_attempted": 1,
            "failed_pages": 1,
            "redirects_followed": 1,
        }

    def test_an_abandoned_redirect_chain_counts_only_the_hops_taken(self):
        crawler = make_mocked_crawler()
        with (
            mock.patch.object(crawler._session, "get", return_value=make_redirect("/again")) as mock_get,
            pytest.raises(requests.exceptions.TooManyRedirects),
        ):
            crawler._request("https://a.example/start")
        assert mock_get.call_count == noisy.MAX_REDIRECTS + 1
        assert stats_of(crawler) == {
            "requests_sent": noisy.MAX_REDIRECTS + 1,
            "pages_attempted": 1,
            "failed_pages": 1,
            "redirects_followed": noisy.MAX_REDIRECTS,
        }

    def test_every_request_is_a_page_a_redirect_hop_or_a_robots_lookup(self):
        # no double counting: the wire total is exactly the sum of its parts
        crawler = make_crawler(allow_non_public=True)
        answers = [
            make_response(b"User-agent: *\nDisallow:\n"),  # robots.txt of a.example
            make_redirect("https://b.example/landing"),
            requests.exceptions.HTTPError(response=make_response(status_code=404)),  # robots.txt of b.example
            make_response(TWO_LINKS, url="https://b.example/landing"),
        ]
        with mock.patch.object(crawler._session, "get", side_effect=answers):
            crawler._request("https://a.example/start")
        assert stats_of(crawler) == {
            "requests_sent": 4,
            "pages_attempted": 1,
            "successful_pages": 1,
            "redirects_followed": 1,
            "robots_fetches": 2,
        }

    def test_a_failed_robots_lookup_blocks_the_page_without_double_counting(self):
        crawler = make_crawler(allow_non_public=True)
        with (
            mock.patch.object(crawler._session, "get", side_effect=requests.exceptions.ConnectTimeout("down")),
            pytest.raises(noisy.BlockedRequestError, match=r"robots\.txt"),
        ):
            crawler._request("https://a.example/page")
        # one request went out (the lookup); the page itself was never requested
        assert stats_of(crawler) == {
            "requests_sent": 1,
            "pages_attempted": 1,
            "blocked_pages": 1,
            "robots_fetches": 1,
        }

    def test_a_page_that_exhausts_memory_counts_as_failed(self):
        # crawl() survives a MemoryError and carries on, so the attempt must
        # not be left without an outcome
        crawler = make_mocked_crawler()
        with mock.patch.object(crawler, "_perform_get", side_effect=MemoryError), pytest.raises(MemoryError):
            crawler._request("https://a.example/huge")
        assert stats_of(crawler) == {"pages_attempted": 1, "failed_pages": 1}

    def test_timeouts_against_a_real_server_match_what_the_server_saw(
        self, site: LocalSite, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(noisy.crawler, "REQUEST_TIMEOUT", 0.5)
        site.add_page("/slow", "<html>too late</html>")
        site.delays["/slow"] = 3.0
        crawler = make_integration_crawler(site)
        crawler._robots_allows = mock.Mock(return_value=True)  # keep the wire to the one slow request
        with pytest.raises(requests.exceptions.Timeout):
            crawler._request(site.base_url + "/slow")
        assert site.requested_paths == ["/slow"]  # the server did receive it
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "failed_pages": 1}

    def test_refused_connections_are_counted_as_sent_and_failed(self, site: LocalSite):
        crawler = make_integration_crawler(site)
        crawler._robots_allows = mock.Mock(return_value=True)
        with pytest.raises(requests.exceptions.ConnectionError):
            crawler._request("http://127.0.0.1:1/unreachable")
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "failed_pages": 1}

    def test_blocked_redirects_against_a_real_server_are_not_followed(self, site: LocalSite):
        site.add_redirect("/start", "ftp://files.example/pub")
        crawler = make_integration_crawler(site)
        with pytest.raises(noisy.BlockedRequestError, match="only http and https"):
            crawler._request(site.base_url + "/start")
        assert site.requested_paths == ["/robots.txt", "/start"]
        assert crawler.stats.requests_sent == 2
        assert crawler.stats.redirects_followed == 0
        assert crawler.stats.blocked_pages == 1


class TestConnectTimeRefusals:
    """A connection stopped by the transport's own address guard is a policy
    block: nothing was sent, and it must not be reported as a network
    failure."""

    def test_the_refusal_is_found_behind_the_transport_wrappers(self):
        refusal = noisy.BlockedRequestError("blocked connection to non-public address 10.0.0.1")
        try:
            try:
                try:
                    raise refusal
                except OSError as inner:
                    raise ProtocolError("Connection aborted.", inner)  # noqa: B904 - urllib3 chains implicitly
            except ProtocolError as middle:
                raise requests.exceptions.ConnectionError(middle)  # noqa: B904 - so does requests
        except requests.exceptions.ConnectionError as outer:
            assert http_client.blocked_cause(outer) is refusal

    def test_an_explicit_cause_is_followed_too(self):
        refusal = noisy.BlockedRequestError("blocked")
        wrapper = requests.exceptions.ConnectionError("wrapped")
        wrapper.__cause__ = refusal
        assert http_client.blocked_cause(wrapper) is refusal
        assert http_client.blocked_cause(refusal) is refusal

    def test_ordinary_network_failures_have_no_refusal_behind_them(self):
        try:
            try:
                raise OSError("connection reset by peer")
            except OSError as inner:
                raise requests.exceptions.ConnectionError(inner)  # noqa: B904
        except requests.exceptions.ConnectionError as outer:
            assert http_client.blocked_cause(outer) is None
        assert http_client.blocked_cause(None) is None

    def test_the_search_is_bounded(self):
        # a chain that loops back on itself must not be walked forever
        first, second = OSError("first"), OSError("second")
        first.__cause__, second.__cause__ = second, first
        assert http_client.blocked_cause(first) is None

    def test_a_rebinding_block_is_counted_as_blocked_not_as_a_sent_request(self, site: LocalSite):
        # the DNS pre-flight is bypassed, as if its answer had been public;
        # the guarded transport then refuses the loopback peer on its own
        site.add_page("/", "<html>internal</html>")
        crawler = make_crawler()
        crawler._robots_allows = mock.Mock(return_value=True)
        with (
            mock.patch.object(crawler, "_ensure_public_destination"),
            pytest.raises(noisy.BlockedRequestError, match="non-public"),
        ):
            crawler._request(site.base_url + "/")
        assert site.requests == []
        assert stats_of(crawler) == {"pages_attempted": 1, "blocked_pages": 1}

    def test_a_refused_redirect_hop_at_connect_time_is_not_counted_as_followed(self):
        crawler = make_mocked_crawler()
        refusal = noisy.BlockedRequestError("blocked connection to non-public address 10.0.0.1")
        wrapped = requests.exceptions.ConnectionError("Connection aborted.")
        wrapped.__context__ = refusal
        with (
            mock.patch.object(crawler._session, "get", side_effect=[make_redirect("/next"), wrapped]),
            pytest.raises(
                noisy.BlockedRequestError, match=r"^blocked connection to non-public address 10\.0\.0\.1$"
            ) as raised,
        ):
            crawler._request("https://a.example/start")
        assert raised.value.__cause__ is wrapped  # the transport's own error stays available for debugging
        assert stats_of(crawler) == {"requests_sent": 1, "pages_attempted": 1, "blocked_pages": 1}


class TestDeadLinks:
    """Links given up on at run time are remembered exactly; they used to be
    appended to the substring blacklist of the configuration."""

    def test_a_dead_link_does_not_take_its_whole_site_down(self):
        crawler = make_crawler()
        crawler._links = ["https://news.example/", "https://news.example/world"]
        crawler._remove_and_blacklist("https://news.example/")
        assert crawler._links == ["https://news.example/world"]
        assert not crawler._should_accept_url("https://news.example/")
        # regression test: every URL containing the dead link was refused too
        assert crawler._should_accept_url("https://news.example/world")
        assert crawler._should_accept_url("https://news.example/robots.txt")
        assert crawler._should_accept_url("https://other.example/?next=https://news.example/")

    def test_dead_links_are_dropped_from_later_pages(self):
        crawler = make_crawler()
        crawler._links = ["https://news.example/dead"]
        crawler._remove_and_blacklist("https://news.example/dead")
        body = '<a href="/dead">again</a><a href="/dead-or-alive">longer path</a><a href="/dead#frag">fragment</a>'
        assert crawler._extract_urls(body, "https://news.example/") == ["https://news.example/dead-or-alive"]

    def test_the_configuration_is_not_rewritten_at_run_time(self):
        config = make_config(blacklisted_urls=["https://blocked.example"])
        crawler = noisy.Crawler()
        crawler.set_config(config)
        crawler._links = ["https://a.example/dead"]
        crawler._remove_and_blacklist("https://a.example/dead")
        assert config["blacklisted_urls"] == ["https://blocked.example"]

    def test_a_dead_link_cannot_disable_a_root_url(self):
        # regression test: the home page link of a root site failing once
        # (or answering 429) blacklisted the root itself for the whole run
        root = "https://news.example/"
        crawler = make_mocked_crawler(root_urls=[root], max_depth=1)
        home = make_response(b'<a href="/">home</a><a href="/world">world</a>', url=root)
        outcomes = iter([home, requests.exceptions.ReadTimeout("slow"), home])
        fetched: list[str] = []

        def fake_get(url: str, **kwargs: Any) -> requests.Response:
            fetched.append(url)
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def two_roots_settled() -> bool:
            # stop once the root has been attempted a second time, whatever came of it
            return crawler.stats.successful_pages + crawler.stats.blocked_pages >= 2

        with (
            mock.patch.object(crawler._session, "get", side_effect=fake_get),
            mock.patch("noisy.crawler.random.choice", side_effect=lambda seq: seq[0]),
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=two_roots_settled),
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler.crawl()
        # root, the failing home link, then the root again on the next pass
        assert fetched == [root, root, root]
        assert crawler.stats.blocked_pages == 0
        assert crawler.stats.successful_pages == 2

    def test_a_dead_robots_txt_link_does_not_disable_its_host(self):
        # a page may link to robots.txt; visiting it is a dead end, and the
        # host's later robots.txt lookups must not be refused because of it
        crawler = make_crawler(allow_non_public=True)
        crawler._links = ["https://a.example/robots.txt"]
        crawler._remove_and_blacklist("https://a.example/robots.txt")
        answers = [make_response(b"User-agent: *\nDisallow:\n"), make_response(TWO_LINKS)]
        with mock.patch.object(crawler._session, "get", side_effect=answers):
            crawler._request("https://a.example/page")
        assert crawler.stats.successful_pages == 1

    def test_the_memory_of_dead_links_is_bounded(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(noisy.crawler, "DEAD_LINKS_MAX", 3)
        crawler = make_crawler()
        dead = [f"https://a.example/{index}" for index in range(5)]
        crawler._links = list(dead)
        for link in dead:
            crawler._remove_and_blacklist(link)
        assert list(crawler._dead_links) == dead[2:]  # the oldest are forgotten first
        assert crawler._should_accept_url(dead[0])
        assert not crawler._should_accept_url(dead[4])

    def test_giving_up_on_a_link_twice_keeps_one_entry(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(noisy.crawler, "DEAD_LINKS_MAX", 2)
        crawler = make_crawler()
        for link in ("https://a.example/1", "https://a.example/2", "https://a.example/2"):
            crawler._links = [link]
            crawler._remove_and_blacklist(link)
        assert list(crawler._dead_links) == ["https://a.example/1", "https://a.example/2"]

    def test_filtering_stays_cheap_however_many_links_have_died(self):
        # regression test: every dead link became one more substring to test
        # against every link of every page, so long runs slowed down forever
        crawler = make_crawler()
        crawler._dead_links = dict.fromkeys(
            f"https://dead.example/{index}" for index in range(noisy.crawler.DEAD_LINKS_MAX)
        )
        with mock.patch("noisy.crawler.url_matches_blacklist", wraps=noisy.crawler.url_matches_blacklist) as matcher:
            assert crawler._should_accept_url("https://alive.example/page")
        (_url, patterns), _kwargs = matcher.call_args
        assert patterns == ["https://blocked.example"]  # only the configured patterns are scanned


class TestOversizedLinks:
    """A link can be as long as the page it sits on (megabytes). Following,
    logging and remembering such links is unbounded work for no benefit:
    servers refuse request lines of that size anyway."""

    def test_links_longer_than_the_limit_are_not_followed(self):
        crawler = make_crawler()
        longest = "https://ok.example/" + "a" * (noisy.constants.MAX_URL_LENGTH - len("https://ok.example/"))
        assert len(longest) == noisy.constants.MAX_URL_LENGTH
        assert crawler._should_accept_url(longest)
        assert not crawler._should_accept_url(longest + "a")

    def test_a_page_of_giant_links_yields_only_the_usable_ones(self):
        crawler = make_crawler()
        giant = "x" * 1_000_000
        body = f'<a href="/{giant}">1</a><a href="/ok">2</a><a href="/?q={giant}">3</a>'
        assert crawler._extract_urls(body, "https://ok.example/") == ["https://ok.example/ok"]


class TestBlacklistMatching:
    def test_configured_patterns_keep_their_substring_semantics(self):
        # documented behavior, kept as it is: a pattern matches anywhere
        crawler = make_crawler(blacklisted_urls=["bit.ly", ".iso", "dialog/feed?", "https://t.co"])
        for url in (
            "https://bit.ly/abc",
            "https://rabbit.ly/",
            "https://mirror.example/image.iso",
            "https://www.iso.org/standards",
            "https://social.example/dialog/feed?x=1",
            "https://t.co/xyz",
            "https://t.com/",
        ):
            assert crawler._is_blacklisted(url), url
        assert not crawler._is_blacklisted("https://example.com/page")

    @pytest.mark.parametrize(
        "url",
        [
            "https://BIT.LY/abc",
            "https://Bit.Ly/abc",
            "HTTPS://T.CO/xyz",
            "Https://T.co/xyz",
            "hTTp://www.BIT.ly:8080/x",
        ],
    )
    def test_scheme_and_host_are_matched_case_insensitively(self, url: str):
        # regression test: host names are case-insensitive, so a link merely
        # written in capitals slipped past the blacklist
        crawler = make_crawler(blacklisted_urls=["bit.ly", "https://t.co"])
        assert crawler._is_blacklisted(url)
        assert not crawler._should_accept_url(url)

    def test_paths_and_queries_stay_case_sensitive(self):
        crawler = make_crawler(blacklisted_urls=["/Private/", "token=ABC"])
        assert crawler._is_blacklisted("https://example.com/Private/x")
        assert not crawler._is_blacklisted("https://example.com/private/x")
        assert crawler._is_blacklisted("https://EXAMPLE.com/x?token=ABC")
        assert not crawler._is_blacklisted("https://example.com/x?token=abc")

    def test_a_pattern_written_in_capitals_still_matches_urls_as_written(self):
        crawler = make_crawler(blacklisted_urls=["Example.COM/Path"])
        assert crawler._is_blacklisted("https://Example.COM/Path")

    def test_unparsable_urls_are_matched_as_written(self):
        crawler = make_crawler(blacklisted_urls=["blocked.example"])
        assert crawler._is_blacklisted("http://[broken/blocked.example")
        assert not crawler._is_blacklisted("http://[broken/fine.example")

    def test_redirects_written_in_capitals_are_refused(self):
        crawler = make_mocked_crawler()
        with (
            mock.patch.object(crawler._session, "get", return_value=make_redirect("HTTPS://BLOCKED.EXAMPLE/promo")),
            pytest.raises(noisy.BlockedRequestError, match="blacklisted"),
        ):
            crawler._request("https://a.example/start")

    def test_an_empty_pattern_is_rejected_at_startup(self):
        # "" is a substring of every URL: it silently blocked the whole crawl
        with pytest.raises(ValueError, match=r'"blacklisted_urls" entries must be non-empty'):
            make_crawler(blacklisted_urls=["bit.ly", ""])


class TestRobotsLookupAndTheBlacklist:
    def test_a_pattern_matching_robots_txt_does_not_block_every_page(self):
        # regression test: with a pattern such as ".txt" the robots.txt
        # lookup itself was refused, which reads as "robots.txt unreachable"
        # and disallowed every page of every host without a single request
        crawler = make_crawler(allow_non_public=True, blacklisted_urls=[".txt", "robots"])
        answers = [make_response(b"User-agent: *\nDisallow: /private\n"), make_response(TWO_LINKS)]
        with mock.patch.object(crawler._session, "get", side_effect=answers) as mock_get:
            crawler._request("https://a.example/page")
        assert [call.args[0] for call in mock_get.call_args_list] == [
            "https://a.example/robots.txt",
            "https://a.example/page",
        ]
        assert stats_of(crawler) == {
            "requests_sent": 2,
            "pages_attempted": 1,
            "successful_pages": 1,
            "robots_fetches": 1,
        }

    def test_the_rules_are_still_honored(self):
        crawler = make_crawler(allow_non_public=True, blacklisted_urls=[".txt"])
        robots = make_response(b"User-agent: *\nDisallow: /private\n")
        with (
            mock.patch.object(crawler._session, "get", return_value=robots),
            pytest.raises(noisy.BlockedRequestError, match=r"disallowed by robots\.txt"),
        ):
            crawler._request("https://a.example/private/page")

    def test_a_blacklisted_page_is_refused_before_any_robots_lookup(self):
        crawler = make_crawler(allow_non_public=True, blacklisted_urls=[".txt"])
        with (
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError, match="blacklisted"),
        ):
            crawler._request("https://a.example/notes.txt")
        mock_get.assert_not_called()
        assert crawler.stats.robots_fetches == 0

    def test_a_robots_txt_redirect_to_a_blacklisted_url_is_not_followed(self):
        # only the lookup itself is exempt; wherever a server redirects it
        # is an ordinary URL again
        crawler = make_crawler(allow_non_public=True, blacklisted_urls=["blocked.example"])
        redirect = make_redirect("https://blocked.example/robots.txt")
        with (
            mock.patch.object(crawler._session, "get", return_value=redirect) as mock_get,
            pytest.raises(noisy.BlockedRequestError, match=r"disallowed by robots\.txt"),
        ):
            crawler._request("https://a.example/page")
        mock_get.assert_called_once()

    def test_the_lookup_still_obeys_every_other_policy(self):
        crawler = make_crawler(blacklisted_urls=[".txt"])  # production policy: public destinations only
        with (
            mock.patch("noisy.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 80))]),
            mock.patch.object(crawler._session, "get") as mock_get,
            pytest.raises(noisy.BlockedRequestError, match="non-public"),
        ):
            crawler._perform_get("http://internal.example/robots.txt", check_robots=False)
        mock_get.assert_not_called()


class TestConfigurationEdgeCases:
    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"max_sleep": math.nan}, '"max_sleep" must be a finite number'),
            ({"max_sleep": math.inf}, '"max_sleep" must be a finite number'),
            ({"min_sleep": math.nan}, '"min_sleep" must be a finite number'),
            ({"min_sleep": math.inf, "max_sleep": math.inf}, '"min_sleep" must be a finite number'),
            ({"timeout": math.nan}, '"timeout" must be false or a number'),
            ({"timeout": -math.inf}, '"timeout" must be false or a number'),
        ],
    )
    def test_non_finite_numbers_are_rejected(self, overrides: dict[str, Any], match: str):
        # regression test: these passed validation and crashed the crawl at
        # its first pause (time.sleep refuses NaN and overflows on infinity)
        with pytest.raises(ValueError, match=match):
            make_crawler(**overrides)

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"max_sleep": 1e10}, '"max_sleep" must be a finite number of seconds between 0 and 31536000'),
            ({"max_sleep": 1e300}, '"max_sleep" must be a finite number'),
            ({"max_sleep": 10**400}, '"max_sleep" must be a finite number'),
            ({"min_sleep": 10**400, "max_sleep": 10**400}, '"min_sleep" must be a finite number'),
            ({"max_sleep": noisy.constants.MAX_SLEEP_SECONDS + 1}, '"max_sleep" must be a finite number'),
            ({"timeout": 10**400}, '"timeout" must be false or a number'),
        ],
    )
    def test_numbers_too_large_for_the_clock_are_rejected(self, overrides: dict[str, Any], match: str):
        # regression test: time.sleep overflows on such pauses, and an
        # integer of that size cannot even be compared with the clock; both
        # passed validation and crashed the crawl
        with pytest.raises(ValueError, match=match):
            make_crawler(**overrides)

    def test_the_longest_accepted_values_do_work(self):
        crawler = make_crawler(
            min_sleep=noisy.constants.MAX_SLEEP_SECONDS, max_sleep=noisy.constants.MAX_SLEEP_SECONDS, timeout=1e300
        )
        crawler._start_time = time.monotonic()
        assert not crawler._is_timeout_reached()
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._sleep_between_requests()
        mock_sleep.assert_called_once_with(noisy.constants.MAX_SLEEP_SECONDS)

    def test_json_files_spelling_out_nan_are_rejected(self, tmp_path: Path):
        # Python's JSON parser accepts NaN and Infinity, which JSON does not have
        path = tmp_path / "config.json"
        path.write_text(json.dumps(make_config()).replace('"max_sleep": 1', '"max_sleep": NaN'), encoding="utf-8")
        with pytest.raises(ValueError, match='"max_sleep" must be a finite number'):
            noisy.Crawler().load_config_file(str(path))

    def test_an_infinite_timeout_keeps_meaning_no_timeout(self):
        crawler = make_crawler(timeout=math.inf)
        crawler._start_time = time.monotonic() - 10**9
        assert not crawler._is_timeout_reached()
        with mock.patch("noisy.crawler.time.sleep") as mock_sleep:
            crawler._sleep_between_requests(minimum=2.0)
        mock_sleep.assert_called_once()
        assert 2.0 <= mock_sleep.call_args.args[0] < math.inf

    @pytest.mark.parametrize(
        "agent",
        [
            " Mozilla/5.0 (leading space)",
            "\tMozilla/5.0",
            "Mozilla/5.0\r\nX-Injected: 1",
            "Mozilla/5.0\n",
            "Mozilla/5.0 (snowman \u2603)",
        ],
    )
    def test_user_agents_that_cannot_be_sent_are_rejected(self, agent: str):
        # regression test: the HTTP stack refuses these, so every request
        # that picked such an agent failed without ever reaching the network
        with pytest.raises(ValueError, match=r"user_agents\[1\] cannot be sent as an HTTP header") as raised:
            make_crawler(user_agents=["fine/1.0", agent])
        assert "Injected" not in str(raised.value)

    @pytest.mark.parametrize("agent", ["Mozilla/5.0 (trailing space) ", "Mozilla/5.0 (caf\u00e9)", "tab\tinside"])
    def test_unusual_but_sendable_user_agents_stay_valid(self, agent: str, site: LocalSite):
        site.add_page("/", "<html>ok</html>")
        crawler = make_integration_crawler(site, user_agents=[agent])
        crawler._request(site.base_url + "/")
        assert crawler.stats.successful_pages == 1

    def test_a_config_file_with_a_byte_order_mark_is_accepted(self, tmp_path: Path):
        # some Windows editors save "UTF-8" with a BOM, which JSON parsers
        # may ignore (RFC 8259); it used to fail as a JSON syntax error
        path = tmp_path / "config.json"
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps(make_config()).encode("utf-8"))
        crawler = noisy.Crawler()
        crawler.load_config_file(str(path))
        assert crawler._config["root_urls"] == ["http://example.com"]

    def test_config_files_are_read_as_utf8_whatever_the_locale(self, tmp_path: Path):
        # regression test: the file was opened with the locale's encoding, so
        # a valid UTF-8 config failed (or turned into mojibake) elsewhere
        path = tmp_path / "config.json"
        path.write_text(json.dumps(make_config(user_agents=["Mozilla/5.0 (caf\u00e9)"]), ensure_ascii=False), "utf-8")
        script = (
            "import sys, noisy\n"
            "crawler = noisy.Crawler()\n"
            "crawler.load_config_file(sys.argv[1])\n"
            "print(ascii(crawler._config['user_agents'][0]))\n"
        )
        environment = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
        result = subprocess.run(
            [sys.executable, "-c", script, str(path)],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=REPO_ROOT,
            env=environment,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == r"'Mozilla/5.0 (caf\xe9)'"


class TestRedirectTargets:
    def test_a_utf8_location_header_is_followed_to_the_right_page(self, site: LocalSite):
        # regression test: header bytes arrive decoded as Latin-1, so a raw
        # UTF-8 path was requested as mojibake ("/caf%C3%83%C2%A9")
        site.add_redirect("/start", "/café".encode().decode("latin-1"))  # raw UTF-8 bytes on the wire
        site.add_page("/caf%C3%A9", "<html>bonjour</html>")
        crawler = make_integration_crawler(site)
        response = crawler._request(site.base_url + "/start")
        assert site.requested_paths == ["/robots.txt", "/start", "/caf%C3%A9"]
        assert response.content == b"<html>bonjour</html>"

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ("/plain", "https://a.example/plain"),
            ("next?x=1", "https://a.example/dir/next?x=1"),
            ("//other.example/x?y=1", "https://other.example/x?y=1"),
            ("/caf\u00c3\u00a9", "https://a.example/café"),  # UTF-8 bytes read as Latin-1
            ("/caf\u00e9", "https://a.example/café"),  # genuine Latin-1: not valid UTF-8, kept
            ("/\u0441\u0442\u0430\u0442\u044c\u044f", "https://a.example/статья"),  # already text, kept
        ],
    )
    def test_locations_are_resolved_against_the_answering_url(self, header: str, expected: str):
        response = make_redirect(header)
        assert noisy.Crawler._redirect_target("https://a.example/dir/page", response) == expected


class TestLogOutput:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("plain text, spaces and ünïcödé stay", "plain text, spaces and ünïcödé stay"),
            ("esc\x1b[2Jape", "esc%1B[2Jape"),
            ("line\nbreak\rs", "line%0Abreak%0Ds"),
            ("bidi\u202eoverride", "bidi%E2%80%AEoverride"),
            ("nul\x00byte", "nul%00byte"),
            ("lone\ud800surrogate", "lone%3Fsurrogate"),
        ],
    )
    def test_unprintable_characters_are_escaped(self, text: str, expected: str):
        assert printable(text) == expected

    def test_logged_urls_cannot_carry_terminal_escape_sequences(self):
        # regression test: a link from a hostile page was logged verbatim,
        # control characters included
        assert (
            redact_url("https://a.example/x\x1b[2J\x1b[31mFAKE?q=1")
            == "https://a.example/x%1B[2J%1B[31mFAKE?<redacted>"
        )
        assert redact_url("https://a\x1bb.example/") == "https://a%1Bb.example/"

    def test_visited_links_are_logged_without_control_characters(self, caplog: pytest.LogCaptureFixture):
        crawler = make_mocked_crawler(max_depth=1)
        crawler._links = ["https://a.example/x\x1b[2Jy"]
        with (
            mock.patch.object(crawler._session, "get", return_value=make_response(b"<html></html>")),
            mock.patch("noisy.crawler.time.sleep"),
            caplog.at_level(logging.DEBUG),
        ):
            crawler._browse_from_links()
        assert "\x1b" not in caplog.text
        assert "Visiting https://a.example/x%1B[2Jy" in caplog.text

    def crawl_once(self, crawler: noisy.Crawler, caplog: pytest.LogCaptureFixture, **patches: Any) -> None:
        with (
            mock.patch.object(crawler._session, "get", **patches),
            mock.patch.object(crawler, "_is_timeout_reached", side_effect=[False, True]),
            mock.patch("noisy.crawler.time.sleep"),
            caplog.at_level(logging.WARNING),
        ):
            crawler.crawl()

    def test_a_root_refused_by_policy_is_reported_with_the_reason(self, caplog: pytest.LogCaptureFixture):
        # regression test: this was logged as "Error connecting to root url"
        # although nothing had been connected to
        crawler = make_mocked_crawler(root_urls=["https://blocked.example/?session=secret"])
        self.crawl_once(crawler, caplog)
        assert "Root URL refused: blocked request to https://blocked.example/?<redacted>" in caplog.text
        assert "the URL is blacklisted" in caplog.text
        assert "Error connecting" not in caplog.text
        assert "secret" not in caplog.text

    def test_a_root_redirected_somewhere_refused_is_reported_safely(self, caplog: pytest.LogCaptureFixture):
        crawler = make_mocked_crawler(allowed_domains=["example.com"])
        self.crawl_once(crawler, caplog, return_value=make_redirect("http://evil.example/\x1b[2J?token=secret"))
        assert "Root URL refused: blocked request to http://evil.example/%1B[2J?<redacted>" in caplog.text
        assert "allowed_domains" in caplog.text
        assert "\x1b" not in caplog.text
        assert "secret" not in caplog.text

    def test_a_root_that_cannot_be_reached_keeps_its_connection_error(self, caplog: pytest.LogCaptureFixture):
        crawler = make_mocked_crawler()
        self.crawl_once(crawler, caplog, side_effect=requests.exceptions.ConnectionError("https://x/?token=secret"))
        assert "Error connecting to root url: http://example.com" in caplog.text
        assert "secret" not in caplog.text

    def browse(self, crawler: noisy.Crawler, caplog: pytest.LogCaptureFixture, body: bytes) -> None:
        crawler._links = ["https://a.example/start"]
        with (
            mock.patch.object(crawler._session, "get", return_value=make_response(body, url="https://a.example/start")),
            mock.patch("noisy.crawler.time.sleep"),
            caplog.at_level(logging.DEBUG),
        ):
            crawler._browse_from_links()

    def test_running_out_of_depth_is_not_reported_as_a_dead_end(self, caplog: pytest.LogCaptureFixture):
        crawler = make_mocked_crawler(max_depth=1)
        self.browse(crawler, caplog, TWO_LINKS)
        assert crawler._links  # there was more to browse
        assert "Reached the maximum depth" in caplog.text
        assert "dead end" not in caplog.text

    def test_a_dead_end_is_still_reported_as_one(self, caplog: pytest.LogCaptureFixture):
        crawler = make_mocked_crawler(max_depth=5)
        self.browse(crawler, caplog, b"<html>nothing to follow</html>")
        assert crawler._links == []
        assert "Hit a dead end" in caplog.text
        assert "maximum depth" not in caplog.text
