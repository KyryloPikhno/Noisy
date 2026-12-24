"""Unit tests for the noisy package (unittest style). All HTTP interaction is mocked."""

import itertools
import json
import logging
import tempfile
import time
import unittest
from unittest import mock

import requests

import noisy


def make_config(**overrides):
    config = {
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


class NormalizeLinkTests(unittest.TestCase):
    def test_relative_path_is_joined_to_root(self):
        self.assertEqual(
            noisy.Crawler._normalize_link("/images", "https://imgur.com"),
            "https://imgur.com/images",
        )

    def test_protocol_relative_link_keeps_root_scheme(self):
        self.assertEqual(
            noisy.Crawler._normalize_link("//cdn.example.com/a.js", "https://example.com"),
            "https://cdn.example.com/a.js",
        )

    def test_absolute_link_is_returned_unchanged(self):
        self.assertEqual(
            noisy.Crawler._normalize_link("http://other.example/x", "https://example.com"),
            "http://other.example/x",
        )

    def test_unparsable_link_returns_none(self):
        self.assertIsNone(noisy.Crawler._normalize_link("http://[invalid", "https://example.com"))


class IsValidUrlTests(unittest.TestCase):
    def test_accepts_http_and_https(self):
        self.assertTrue(noisy.Crawler._is_valid_url("http://example.com"))
        self.assertTrue(noisy.Crawler._is_valid_url("https://example.com/path?q=1"))

    def test_rejects_javascript_and_fragments(self):
        self.assertFalse(noisy.Crawler._is_valid_url("javascript:void(0)"))
        self.assertFalse(noisy.Crawler._is_valid_url("#section"))
        self.assertFalse(noisy.Crawler._is_valid_url("mailto:a@b.c"))


class UrlFilteringTests(unittest.TestCase):
    def setUp(self):
        self.crawler = noisy.Crawler()
        self.crawler.set_config(make_config())

    def test_blacklisted_url_is_rejected(self):
        self.assertTrue(self.crawler._is_blacklisted("https://blocked.example/page"))
        self.assertFalse(self.crawler._should_accept_url("https://blocked.example/page"))

    def test_valid_url_is_accepted(self):
        self.assertTrue(self.crawler._should_accept_url("https://example.com/ok"))

    def test_none_and_empty_are_rejected(self):
        self.assertFalse(self.crawler._should_accept_url(None))
        self.assertFalse(self.crawler._should_accept_url(""))


class ExtractUrlsTests(unittest.TestCase):
    def setUp(self):
        self.crawler = noisy.Crawler()
        self.crawler.set_config(make_config())

    def test_extracts_and_normalizes_links_from_bytes_body(self):
        body = (
            b'<a href="/relative">a</a>'
            b"<a href='https://absolute.example/page'>b</a>"
            b'<a href="#fragment">c</a>'
            b'<a href="javascript:void(0)">d</a>'
            b'<a href="https://blocked.example/x">e</a>'
        )
        urls = self.crawler._extract_urls(body, "https://example.com")
        self.assertEqual(urls, ["https://example.com/relative", "https://absolute.example/page"])

    def test_extracts_non_ascii_urls_from_utf8_bytes(self):
        # regression test: UTF-8 bodies must be decoded as UTF-8, not byte-by-byte
        body = '<a href="https://ok.example/статья">x</a><a href="/刊行物">y</a>'.encode()
        urls = self.crawler._extract_urls(body, "https://example.com")
        self.assertEqual(urls, ["https://ok.example/статья", "https://example.com/刊行物"])

    def test_extracts_non_ascii_urls_from_str_body(self):
        body = '<a href="https://ok.example/münchen">x</a>'
        urls = self.crawler._extract_urls(body, "https://example.com")
        self.assertEqual(urls, ["https://ok.example/münchen"])

    def test_falls_back_to_latin1_for_non_utf8_bytes(self):
        # \xff\xfe is invalid UTF-8; the body must still be parsed without raising
        body = b'<a href="https://ok.example/\xff\xfe">x</a><a href="https://ok.example/page">y</a>'
        urls = self.crawler._extract_urls(body, "https://example.com")
        self.assertIn("https://ok.example/page", urls)
        self.assertIn("https://ok.example/ÿþ", urls)  # latin-1 decoding of \xff\xfe


def make_request_crawler():
    """A crawler suitable for unit tests of _request: the public-destination
    policy is disabled (its own tests live in test_security.py) so no DNS
    lookup is attempted for the fake hostnames used here."""
    crawler = noisy.Crawler(allow_non_public_destinations=True)
    crawler.set_config(make_config())
    return crawler


class RequestTests(unittest.TestCase):
    def test_request_uses_configured_user_agent_and_timeout(self):
        crawler = make_request_crawler()
        response = make_response(b"<html></html>")
        with (
            mock.patch.object(crawler, "_robots_allows", return_value=True),
            mock.patch.object(crawler._session, "get", return_value=response) as mock_get,
        ):
            result = crawler._request("https://example.com")
        mock_get.assert_called_once_with(
            "https://example.com",
            headers={"user-agent": "test-agent"},
            timeout=5,
            stream=True,
            allow_redirects=False,
        )
        self.assertEqual(result.content, b"<html></html>")

    def test_request_raises_on_http_error_status(self):
        crawler = make_request_crawler()
        response = make_response(b"<html>oops</html>")
        response.status_code = 500
        with (
            mock.patch.object(crawler, "_robots_allows", return_value=True),
            mock.patch.object(crawler._session, "get", return_value=response),
            self.assertRaises(requests.exceptions.HTTPError),
        ):
            crawler._request("https://example.com")


class RemoveAndBlacklistTests(unittest.TestCase):
    def test_link_is_removed_and_blacklisted(self):
        crawler = noisy.Crawler()
        config = make_config()
        crawler.set_config(config)
        crawler._links = ["https://a.example", "https://b.example"]
        crawler._remove_and_blacklist("https://a.example")
        self.assertEqual(crawler._links, ["https://b.example"])
        self.assertIn("https://a.example", crawler._dead_links)
        # the link is given up on exactly; the configured patterns are left alone
        self.assertEqual(config["blacklisted_urls"], ["https://blocked.example"])


class TimeoutTests(unittest.TestCase):
    def test_no_timeout_configured(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config(timeout=False))
        self.assertFalse(crawler._is_timeout_reached())

    def test_timeout_reached(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config(timeout=0))
        crawler._start_time = time.monotonic()
        self.assertTrue(crawler._is_timeout_reached())

    def test_timeout_not_yet_reached(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config(timeout=3600))
        crawler._start_time = time.monotonic()
        self.assertFalse(crawler._is_timeout_reached())

    def test_timeout_configured_but_crawl_not_started(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config(timeout=5))
        self.assertFalse(crawler._is_timeout_reached())

    def test_timeout_uses_monotonic_clock(self):
        # regression test: the timeout must come from time.monotonic(), so a
        # wall-clock jump (NTP sync, DST) can never stall or kill the crawler
        crawler = noisy.Crawler()
        crawler.set_config(make_config(timeout=10))
        crawler._start_time = 1000.0
        with mock.patch("noisy.crawler.time.monotonic", return_value=1005.0):
            self.assertFalse(crawler._is_timeout_reached())
        with mock.patch("noisy.crawler.time.monotonic", return_value=1010.0):
            self.assertTrue(crawler._is_timeout_reached())


class ConfigTests(unittest.TestCase):
    def test_load_config_file(self):
        config = make_config()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(config, f)
            path = f.name
        crawler = noisy.Crawler()
        crawler.load_config_file(path)
        self.assertEqual(crawler._config, config)

    def test_set_option(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config())
        crawler.set_option("timeout", 42)
        self.assertEqual(crawler._config["timeout"], 42)


def make_response(content: bytes, content_type: str = "text/html") -> requests.Response:
    """Builds a real requests.Response, with the encoding derived from the
    Content-Type header exactly as the requests HTTP adapter would set it."""
    response = requests.Response()
    response.status_code = 200
    response._content = content
    response._content_consumed = True  # lets iter_content() replay the canned body
    response.headers["Content-Type"] = content_type
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    return response


class GetResponseTextTests(unittest.TestCase):
    def test_utf8_body_without_declared_charset(self):
        # regression test: plain "text/html" makes requests default to
        # ISO-8859-1, which would turn a UTF-8 "статья" into mojibake
        response = make_response('<a href="/статья">x</a>'.encode(), "text/html")
        self.assertEqual(noisy.Crawler._get_response_text(response), '<a href="/статья">x</a>')

    def test_declared_charset_is_trusted(self):
        body = '<a href="/статья">x</a>'
        response = make_response(body.encode("windows-1251"), "text/html; charset=windows-1251")
        self.assertEqual(noisy.Crawler._get_response_text(response), body)

    def test_non_utf8_body_without_declared_charset_does_not_raise(self):
        response = make_response(b'<a href="/\xff\xfe">x</a>', "text/html")
        text = noisy.Crawler._get_response_text(response)
        self.assertIn('<a href="/', text)


class CrawlTests(unittest.TestCase):
    def test_crawl_exits_on_timeout(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config(timeout=0, max_depth=5))
        body = b'<a href="https://a.example/1">1</a><a href="https://a.example/2">2</a>'
        with (
            mock.patch.object(crawler, "_request", return_value=make_response(body)),
            mock.patch("noisy.crawler.time.sleep"),
        ):
            crawler.crawl()  # returns instead of looping forever thanks to the timeout

    def test_browse_blacklists_failing_links(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config(max_depth=5))
        crawler._start_time = time.monotonic()
        crawler._links = ["https://dead.example/page"]
        with (
            mock.patch.object(crawler, "_request", side_effect=requests.exceptions.ConnectionError),
            mock.patch("noisy.crawler.time.sleep"),  # failures are paced
        ):
            crawler._browse_from_links()
        self.assertEqual(crawler._links, [])
        self.assertIn("https://dead.example/page", crawler._dead_links)

    def test_crawl_logs_warning_on_root_url_error(self):
        crawler = noisy.Crawler()
        crawler.set_config(make_config(timeout=10))
        responses = iter(
            [
                requests.exceptions.ConnectionError(),
                make_response(b'<a href="https://a.example/1">1</a>'),
            ]
        )

        def request(url):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        with (
            mock.patch.object(crawler, "_request", side_effect=request),
            mock.patch("noisy.crawler.time.sleep"),
            # let crawl() loop twice, then report the timeout as reached
            mock.patch.object(
                crawler, "_is_timeout_reached", side_effect=itertools.chain([False, False], itertools.repeat(True))
            ),
            self.assertLogs(level=logging.WARNING) as logs,
        ):
            crawler.crawl()
        self.assertTrue(any("Error connecting to root url" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
