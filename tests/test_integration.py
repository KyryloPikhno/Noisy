"""Integration tests: the crawler runs unmodified against a local HTTP server.

Only loopback traffic is involved; the conftest network guard blocks
everything else. Sleeps are configured to zero so the tests are fast and
deterministic; each crawl also runs under a watchdog thread that fails the
test instead of hanging it.
"""

from __future__ import annotations

import gzip
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock

import pytest

import noisy


class LocalSite:
    """A tiny in-process web site with request recording."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.requests.append((self.path, dict(self.headers)))
                time.sleep(site.delays.get(self.path, 0))
                location = site.redirects.get(self.path)
                if location is not None:
                    self.send_response(302)
                    self.send_header("Location", location)
                    self.end_headers()
                    return
                status, headers, body = site.responses.get(self.path, (404, {}, b"<html>not found</html>"))
                self.send_response(status)
                self.send_header("Content-Type", "text/html")
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass  # keep test output clean

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.responses: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.redirects: dict[str, str] = {}
        # seconds to wait before answering a path, for timeout tests
        self.delays: dict[str, float] = {}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def add_page(self, path: str, body: str | bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.responses[path] = (status, headers or {}, body)

    def add_redirect(self, path: str, location: str) -> None:
        self.redirects[path] = location

    def add_hub_pages(self) -> None:
        """Adds a root page and two hub pages that link to each other forever,
        so the crawler always has links to browse until its timeout."""
        self.add_page("/", '<a href="/hub1">1</a> <a href="/hub2">2</a>')
        self.add_page("/hub1", '<a href="/hub2">2</a> <a href="/">root</a>')
        self.add_page("/hub2", '<a href="/hub1">1</a> <a href="/">root</a>')

    def add_root_targeting(self, target_a: str, target_b: str) -> None:
        """Adds a root page whose only links are two variants of a target, so
        the first browse step deterministically visits the target no matter
        which link the crawler picks at random."""
        self.add_page("/", f'<a href="{target_a}">a</a> <a href="{target_b}">b</a>')

    @property
    def requested_paths(self) -> list[str]:
        return [path for path, _headers in self.requests]

    def __enter__(self) -> LocalSite:
        self.thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def site():
    with LocalSite() as local_site:
        yield local_site


def make_crawler(site: LocalSite, **overrides: Any) -> noisy.Crawler:
    config: dict[str, Any] = {
        "max_depth": 10,
        "min_sleep": 0,
        "max_sleep": 0,
        "timeout": 0.5,
        "root_urls": [site.base_url + "/"],
        "blacklisted_urls": [],
        "user_agents": ["noisy-integration-test"],
    }
    config.update(overrides)
    # the test-only escape hatch: the local test server lives on loopback,
    # which the production public-destination policy would (rightly) block
    crawler = noisy.Crawler(allow_non_public_destinations=True)
    crawler.set_config(config)
    return crawler


def run_crawl(crawler: noisy.Crawler, max_seconds: float = 30) -> None:
    """Runs crawl() with a watchdog so a regression fails the test instead of
    hanging the suite."""
    errors: list[BaseException] = []

    def target() -> None:
        try:
            crawler.crawl()
        except BaseException as error:  # pragma: no cover - failure reporting only
            errors.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(max_seconds)
    assert not thread.is_alive(), f"crawl() did not terminate within {max_seconds}s"
    if errors:  # pragma: no cover - failure reporting only
        raise errors[0]


class TestCrawlAgainstLocalServer:
    def test_crawl_visits_linked_pages_and_exits_on_timeout(self, site: LocalSite):
        site.add_hub_pages()

        run_crawl(make_crawler(site))

        paths = site.requested_paths
        assert "/" in paths
        assert {"/hub1", "/hub2"} & set(paths), "crawler never followed a link off the root page"

    def test_requests_carry_the_configured_user_agent(self, site: LocalSite):
        site.add_hub_pages()

        run_crawl(make_crawler(site))

        assert site.requests, "no requests reached the local server"
        for _path, headers in site.requests:
            assert headers.get("user-agent") == "noisy-integration-test"

    def test_dead_end_pages_are_blacklisted(self, site: LocalSite):
        site.add_root_targeting("/dead-end?a", "/dead-end?b")
        site.add_page("/dead-end?a", "<html>no links here</html>")
        site.add_page("/dead-end?b", "<html>no links here</html>")

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert any("/dead-end" in url for url in crawler._dead_links)

    def test_missing_pages_do_not_crash_the_crawler(self, site: LocalSite):
        # both targets return a 404 page without links
        site.add_root_targeting("/gone?a", "/gone?b")

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert any("/gone" in path for path in site.requested_paths)
        assert any("/gone" in url for url in crawler._dead_links)

    def test_unreachable_links_are_blacklisted(self, site: LocalSite):
        # 127.0.0.1:1 is reserved (tcpmux) and refuses connections in practice
        site.add_root_targeting("http://127.0.0.1:1/a", "http://127.0.0.1:1/b")

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert any(url.startswith("http://127.0.0.1:1/") for url in crawler._dead_links)

    def test_crawl_survives_unreachable_root_until_timeout(self, site: LocalSite):
        site.add_hub_pages()
        dead = "http://127.0.0.1:1/"
        live = site.base_url + "/"
        # timeout 2s leaves room for the dead root's 1s failure pause and a
        # visit to the live root afterwards
        crawler = make_crawler(site, root_urls=[dead, live], timeout=2)

        # make the root choice deterministic: the dead root is tried first,
        # the live one on every later pass; link selection stays untouched
        picks = iter([dead])
        original_choice = random.choice

        def choose(seq: list[str]) -> str:
            if seq is crawler._config["root_urls"]:
                return next(picks, live)
            return original_choice(seq)

        with mock.patch("noisy.crawler.random.choice", side_effect=choose):
            run_crawl(crawler)

        assert "/" in site.requested_paths


class TestReliabilityRegressions:
    def test_timeout_ends_crawl_when_the_only_root_is_unreachable(self, site: LocalSite):
        # regression test: the old crawl() only checked its timeout while it
        # had links to browse, so a dead root URL looped forever at 100% CPU
        crawler = make_crawler(site, root_urls=["http://127.0.0.1:1/"])
        run_crawl(crawler, max_seconds=10)

    def test_timeout_ends_crawl_when_the_root_page_has_no_links(self, site: LocalSite):
        # regression test: a link-less root page also used to loop forever
        site.add_page("/", "<html>nothing to follow here</html>")

        crawler = make_crawler(site)
        run_crawl(crawler, max_seconds=10)

        assert "/" in site.requested_paths

    def test_rate_limited_pages_are_backed_off_and_blacklisted(self, site: LocalSite):
        site.add_root_targeting("/limited?a", "/limited?b")
        site.add_page("/limited?a", "<html>slow down</html>", status=429, headers={"Retry-After": "0"})
        site.add_page("/limited?b", "<html>slow down</html>", status=429, headers={"Retry-After": "0"})

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert any("/limited" in path for path in site.requested_paths)
        assert any("/limited" in url for url in crawler._dead_links)

    def test_redirected_root_resolves_relative_links_against_final_url(self, site: LocalSite):
        # regression test: relative links used to be resolved against the
        # pre-redirect URL, producing links to pages that do not exist
        site.add_redirect("/", "/dir/page")
        site.add_page("/dir/page", '<a href="one">1</a> <a href="two">2</a>')
        site.add_page("/dir/one", '<a href="page">p</a> <a href="two">2</a>')
        site.add_page("/dir/two", '<a href="page">p</a> <a href="one">1</a>')

        run_crawl(make_crawler(site))

        assert {"/dir/one", "/dir/two"} & set(site.requested_paths), (
            "relative links were not resolved against the redirect target"
        )

    def test_oversized_pages_are_truncated_not_fatal(self, site: LocalSite, monkeypatch: pytest.MonkeyPatch):
        # the links sit past the cap, so the crawler sees a link-less page,
        # blacklists it and keeps running instead of exhausting memory
        monkeypatch.setattr(noisy.crawler, "MAX_RESPONSE_SIZE", 4096)
        huge = f"<html>{'x' * 8192}<a href='/hub1'>1</a><a href='/hub2'>2</a></html>"
        site.add_root_targeting("/huge?a", "/huge?b")
        site.add_page("/huge?a", huge)
        site.add_page("/huge?b", huge)

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert any("/huge" in path for path in site.requested_paths)
        assert any("/huge" in url for url in crawler._dead_links)

    def test_size_limit_applies_to_decompressed_gzip_content(self, site: LocalSite, monkeypatch: pytest.MonkeyPatch):
        # regression test: the cap must count decoded bytes, so a small
        # compressed body cannot expand far past MAX_RESPONSE_SIZE in memory
        monkeypatch.setattr(noisy.crawler, "MAX_RESPONSE_SIZE", 4096)
        huge = f"<html>{'x' * 65536}<a href='/hub1'>1</a><a href='/hub2'>2</a></html>".encode()
        compressed = gzip.compress(huge)  # a few hundred bytes on the wire
        site.add_root_targeting("/gz?a", "/gz?b")
        site.add_page("/gz?a", compressed, headers={"Content-Encoding": "gzip"})
        site.add_page("/gz?b", compressed, headers={"Content-Encoding": "gzip"})

        crawler = make_crawler(site)
        run_crawl(crawler)

        # the links sit past the decoded cap, so the page reads as link-less
        assert any("/gz" in path for path in site.requested_paths)
        assert any("/gz" in url for url in crawler._dead_links)


class TestCrawlStatistics:
    def test_requests_successes_and_redirects_are_counted(self, site: LocalSite):
        site.add_redirect("/start", "/")
        site.add_hub_pages()

        crawler = make_crawler(site, root_urls=[site.base_url + "/start"])
        run_crawl(crawler)

        stats = crawler.stats
        # every request the server saw is counted, and exactly once
        assert stats.requests_sent == len(site.requests)
        assert stats.redirects_followed >= 1
        assert stats.successful_pages >= 1
        assert stats.robots_fetches >= 1
        # pages are a subset of requests: redirect hops and robots.txt
        # fetches are counted separately, never as pages
        assert stats.pages_attempted < stats.requests_sent

    def test_every_attempted_page_has_exactly_one_outcome(self, site: LocalSite):
        site.add_redirect("/start", "/")
        site.add_hub_pages()
        site.add_page("/robots.txt", "User-agent: *\nDisallow: /nothing")

        crawler = make_crawler(site, root_urls=[site.base_url + "/start"])
        run_crawl(crawler)

        stats = crawler.stats
        outcomes = stats.successful_pages + stats.failed_pages + stats.blocked_pages
        # the global timeout may abort at most the one in-flight page mid-read,
        # which then counts as attempted without an outcome
        assert outcomes <= stats.pages_attempted <= outcomes + 1

    def test_failed_fetches_are_counted(self, site: LocalSite):
        # the two target links 404; the hub pages keep the root itself healthy
        site.add_root_targeting("/missing?a", "/missing?b")

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert crawler.stats.failed_pages >= 1
        assert crawler.stats.successful_pages >= 1  # the root page itself

    def test_missing_robots_txt_is_not_a_failed_page(self, site: LocalSite):
        # the default LocalSite answers 404 for /robots.txt; that is a normal,
        # allowed-by-convention answer and must not show up as a page failure
        site.add_hub_pages()

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert crawler.stats.robots_fetches >= 1
        assert crawler.stats.failed_pages == 0

    def test_robots_blocked_fetches_are_counted(self, site: LocalSite):
        site.add_page("/robots.txt", "User-agent: *\nDisallow: /secret")
        site.add_root_targeting("/secret?a", "/secret?b")

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert crawler.stats.blocked_pages >= 1
        assert not any("/secret" in path for path in site.requested_paths if path != "/robots.txt"), (
            "a robots.txt-disallowed page was fetched anyway"
        )
