"""Integration tests: the crawler runs unmodified against a local HTTP server.

Only loopback traffic is involved; the conftest network guard blocks
everything else.

Note: ``crawl()`` only checks its timeout inside ``_browse_from_links`` while
links are available, so every root page here keeps at least two always-alive
"hub" links. Each crawl also runs under a watchdog thread that fails the test
instead of hanging it.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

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
                body = site.pages.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html>not found</html>")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass  # keep test output clean

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.pages: dict[str, bytes] = {}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def add_page(self, path: str, html: str) -> None:
        self.pages[path] = html.encode("utf-8")

    def add_hub_pages(self, *extra_links: str) -> None:
        """Adds a root page and two hub pages that link to each other forever,
        so the crawler always has links left and keeps checking its timeout.
        Any extra links are advertised on every page."""
        extras = "".join(f'<a href="{link}">extra</a>' for link in extra_links)
        self.add_page("/", f'<a href="/hub1">1</a> <a href="/hub2">2</a> {extras}')
        self.add_page("/hub1", f'<a href="/hub2">2</a> <a href="/">root</a> {extras}')
        self.add_page("/hub2", f'<a href="/hub1">1</a> <a href="/">root</a> {extras}')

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
        "max_sleep": 1,
        "timeout": 1,
        "root_urls": [site.base_url + "/"],
        "blacklisted_urls": [],
        "user_agents": ["noisy-integration-test"],
    }
    config.update(overrides)
    crawler = noisy.Crawler()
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
        site.add_hub_pages("/dead-end")
        site.add_page("/dead-end", "<html>no links here</html>")

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert any(url.endswith("/dead-end") for url in crawler._config["blacklisted_urls"])

    def test_missing_pages_do_not_crash_the_crawler(self, site: LocalSite):
        site.add_hub_pages("/gone")
        # /gone returns a 404 page without links

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert "/gone" in site.requested_paths
        assert any(url.endswith("/gone") for url in crawler._config["blacklisted_urls"])

    def test_unreachable_links_are_blacklisted(self, site: LocalSite):
        # 127.0.0.1:1 is reserved (tcpmux) and refuses connections in practice
        dead_url = "http://127.0.0.1:1/"
        site.add_hub_pages(dead_url)

        crawler = make_crawler(site)
        run_crawl(crawler)

        assert dead_url in crawler._config["blacklisted_urls"]

    def test_crawl_survives_unreachable_root_until_timeout(self, site: LocalSite):
        site.add_hub_pages()

        crawler = make_crawler(site, root_urls=["http://127.0.0.1:1/", site.base_url + "/"])
        run_crawl(crawler)  # the dead root logs a warning; the live root reaches the timeout

        assert "/" in site.requested_paths
