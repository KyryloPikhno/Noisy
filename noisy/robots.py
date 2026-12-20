"""robots.txt handling: a bounded, TTL-expiring per-origin verdict cache.

The cache does not fetch on its own: it is handed a fetch callable by the
crawler, so robots.txt itself travels through the same guarded request path
(and the same security policies) as every other URL.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from urllib import robotparser
from urllib.parse import ParseResult

import requests

from noisy.constants import ROBOTS_CACHE_MAX, ROBOTS_CACHE_TTL

_CacheKey = tuple[str, str, int | None]


class RobotsCache:
    """Per-(scheme, host, port) robots.txt verdicts with bounded caching."""

    def __init__(self, fetch: Callable[[str], requests.Response]) -> None:
        """
        :param fetch: fetches a URL and returns its response, raising the
            usual requests exceptions on failure; the crawler passes its own
            guarded request path here
        """
        self._fetch = fetch
        self._cache: dict[_CacheKey, tuple[robotparser.RobotFileParser, float]] = {}

    def allows(self, parsed: ParseResult, url: str) -> bool:
        """
        Checks a URL against its host's robots.txt, fetching and caching the
        rules per (scheme, host, port). The cache is bounded by
        ROBOTS_CACHE_MAX (oldest entry evicted) and entries expire after
        ROBOTS_CACHE_TTL (24 hours, the RFC 9309 cap), so a long run picks
        up robots.txt changes. Verdicts that came from a fetch failure are
        not cached, so a transient outage can never disallow a host for the
        rest of the run.
        """
        host = (parsed.hostname or "").lower()
        cache_key = (parsed.scheme, host, parsed.port)
        entry = self._cache.get(cache_key)
        if entry is not None:
            parser, fetched_at = entry
            if time.monotonic() - fetched_at <= ROBOTS_CACHE_TTL:
                return parser.can_fetch("*", url)
            del self._cache[cache_key]
        parser, cacheable = self._fetch_parser(parsed.scheme, host, parsed.port)
        if cacheable:
            if len(self._cache) >= ROBOTS_CACHE_MAX:
                self._cache.pop(next(iter(self._cache)))
            self._cache[cache_key] = (parser, time.monotonic())
        return parser.can_fetch("*", url)

    def _fetch_parser(self, scheme: str, host: str, port: int | None) -> tuple[robotparser.RobotFileParser, bool]:
        """
        Fetches and parses a host's robots.txt through the crawler's guarded
        request path. A missing file (4xx) allows everything, the web-wide
        convention; an unreachable host, a server error (5xx) or a rate-limit
        answer (429) conservatively disallows the attempted request, but that
        verdict is marked non-cacheable so the next request to the host
        re-checks robots.txt.
        :return: the parser and whether its verdict may be cached
        """
        parser = robotparser.RobotFileParser()
        host_for_url = f"[{host}]" if ":" in host else host
        origin = f"{scheme}://{host_for_url}" if port is None else f"{scheme}://{host_for_url}:{port}"
        try:
            response = self._fetch(f"{origin}/robots.txt")
        except requests.exceptions.HTTPError as error:
            status = error.response.status_code if error.response is not None else None
            if status is not None and 400 <= status < 500 and status != 429:
                parser.allow_all = True
                return parser, True
            parser.disallow_all = True
            return parser, False
        except requests.exceptions.RequestException:
            parser.disallow_all = True
            return parser, False
        parser.parse(response.content.decode("utf-8", errors="replace").splitlines())
        return parser, True
