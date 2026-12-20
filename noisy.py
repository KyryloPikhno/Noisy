"""Noisy: a simple random HTTP/DNS traffic noise generator.

Created by Itay Hury (https://github.com/1tayH/noisy).
Licensed under the GNU GPLv3 License, see the LICENSE file for details.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import importlib.metadata
import ipaddress
import json
import logging
import random
import re
import signal
import socket
import time
import tomllib
from email.utils import parsedate_to_datetime
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn
from urllib import robotparser
from urllib.parse import ParseResult, urljoin, urlparse

import requests
from requests.adapters import DEFAULT_POOLBLOCK, HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import LocationParseError

# Hard cap on how much of a response body is read, so a single huge page
# cannot exhaust memory (upstream issue #13).
MAX_RESPONSE_SIZE = 5 * 1024 * 1024  # 5 MiB
# Longest single in-line pause for an HTTP 429 Retry-After header; the full
# (longer) duration is honored through a per-origin cooldown instead.
RATE_LIMIT_BACKOFF_CAP = 10.0  # seconds
# Longest per-origin cooldown honored from a Retry-After header: root URLs of
# a rate-limited origin are not contacted again until it passes, while other
# origins stay unaffected. The cap keeps a hostile header from parking an
# origin forever.
RATE_LIMIT_COOLDOWN_CAP = 3600.0  # seconds
# Upper bound on the number of cooling-down origins tracked in memory.
_COOLDOWN_MAX_ENTRIES = 256
# Default ports per scheme, so an origin is the same whether the URL spells
# its default port out or leaves it implicit.
_DEFAULT_SCHEME_PORTS = {"http": 80, "https": 443}
# Shortest pause after a failed or dead-end root URL, so zero sleep settings
# cannot turn a failing root into a tight retry loop.
MIN_FAILURE_PAUSE = 1.0  # seconds
# Per-request network timeout (connect and read), in seconds.
REQUEST_TIMEOUT = 5
# Redirects are followed manually so every hop can be validated; a chain
# longer than this is abandoned.
MAX_REDIRECTS = 5
# Upper bound on the number of per-host robots.txt verdicts kept in memory.
ROBOTS_CACHE_MAX = 512
# How long a cached robots.txt verdict stays valid; RFC 9309 allows caching
# for up to 24 hours.
ROBOTS_CACHE_TTL = 24 * 60 * 60  # seconds
_STREAM_CHUNK_SIZE = 64 * 1024

_ALLOWED_SCHEMES = ("http", "https")

# Exit codes of the command line interface (documented in --help):
# argparse itself exits with EXIT_USAGE on command-line usage errors.
EXIT_SUCCESS = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


def _resolve_version() -> str:
    """
    Returns the version of noisy from existing project metadata. A source
    checkout wins: when a pyproject.toml for the "noisy" project sits next
    to this file, its version describes the code actually running, even if
    a different noisy version is installed. Otherwise the installed
    package's metadata is used, and "unknown" when neither can be read.
    """
    try:
        pyproject = Path(__file__).resolve().with_name("pyproject.toml")
        with pyproject.open("rb") as handle:
            project = tomllib.load(handle)["project"]
        if project["name"] == "noisy":
            return str(project["version"])
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError):
        pass
    try:
        return importlib.metadata.version("noisy")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


@dataclasses.dataclass
class CrawlStats:
    """Counters of what a crawl actually did, reported by --stats.

    "Pages" are the fetch attempts of root URLs and discovered links; each
    attempt ends as exactly one of successful, failed or blocked (unless the
    global timeout aborts it mid-flight). robots.txt lookups and redirect
    hops are deliberately kept out of the page counters — they only show in
    requests_sent and in their own counters — so no event is double-counted.
    """

    requests_sent: int = 0  # every HTTP request sent (pages, redirect hops, robots.txt)
    pages_attempted: int = 0  # fetch attempts of root URLs and discovered links
    successful_pages: int = 0  # page fetches whose body was read
    failed_pages: int = 0  # page fetches that ended in a network/HTTP error
    blocked_pages: int = 0  # page fetches refused by a security policy
    redirects_followed: int = 0  # redirect hops that were followed
    robots_fetches: int = 0  # robots.txt fetch attempts (cache misses)


class BlockedRequestError(requests.exceptions.ConnectionError):
    """Raised when a request is refused by a security policy (non-public
    destination, blacklisted or non-allowlisted URL, bad scheme, embedded
    credentials, or a robots.txt disallow rule)."""


def _is_ip_literal(host: str) -> bool:
    """Tells whether a hostname is an IPv4/IPv6 address literal."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_public_address(address_text: str) -> bool:
    """
    Tells whether an IP address is a public (globally routable) unicast
    address. Loopback, private, link-local, carrier-grade NAT, multicast,
    reserved, unspecified and otherwise non-global addresses all fail, as do
    IPv6 addresses that embed a non-public IPv4 address (IPv4-mapped, 6to4
    and Teredo forms).
    :param address_text: the address to check; an IPv6 zone suffix ("%eth0")
                         is ignored
    :return: True only for a public unicast address
    """
    try:
        address = ipaddress.ip_address(address_text.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _is_public_address(str(address.ipv4_mapped))
        if address.sixtofour is not None and not _is_public_address(str(address.sixtofour)):
            return False
        if address.teredo is not None and not _is_public_address(str(address.teredo[1])):
            return False
    return address.is_global and not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def _ensure_socket_is_public(sock: socket.socket) -> socket.socket:
    """
    Validates the peer address of a just-connected socket and returns the
    socket; closes it and raises BlockedRequestError otherwise. This runs
    before any TLS handshake or HTTP bytes are sent, so a DNS answer that
    changes between validation and connection (DNS rebinding) is still caught.
    """
    try:
        peer = sock.getpeername()
    except OSError:
        sock.close()
        raise BlockedRequestError("blocked: could not determine the connection's peer address") from None
    address = str(peer[0]) if isinstance(peer, tuple) and peer else ""
    if not _is_public_address(address):
        sock.close()
        raise BlockedRequestError(f"blocked connection to non-public address {address or '<unknown>'}")
    return sock


def _refuse_non_public_target_before_connect(host: str, port: int | None) -> None:
    """
    Pre-connect checks, so a prohibited destination is refused before any
    TCP packet is sent: IP literals and reserved loopback names are decided
    directly, and hostnames have every DNS answer validated immediately
    before the connection is attempted. A resolver whose answer changes
    between this check and the connection itself is still caught by the
    post-connect peer check, which closes the socket before any TLS
    handshake or HTTP bytes.
    """
    bare = str(host).strip("[]")
    if _is_reserved_loopback_name(bare):
        raise BlockedRequestError(f"blocked connection to reserved loopback name {bare}")
    if _is_ip_literal(bare):
        if not _is_public_address(bare):
            raise BlockedRequestError(f"blocked connection to non-public address {bare}")
        return
    try:
        address_infos = socket.getaddrinfo(bare, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return  # let the transport surface the DNS failure on its own attempt
    for info in address_infos:
        address = str(info[4][0])
        if not _is_public_address(address):
            raise BlockedRequestError(f"blocked: {bare} resolves to the non-public address {address}")


class _PublicOnlyHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        _refuse_non_public_target_before_connect(getattr(self, "_dns_host", self.host), self.port)
        return _ensure_socket_is_public(super()._new_conn())


class _PublicOnlyHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        _refuse_non_public_target_before_connect(getattr(self, "_dns_host", self.host), self.port)
        return _ensure_socket_is_public(super()._new_conn())


class _PublicOnlyHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicOnlyHTTPConnection


class _PublicOnlyHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicOnlyHTTPSConnection


_GUARDED_POOL_CLASSES = {
    "http": _PublicOnlyHTTPConnectionPool,
    "https": _PublicOnlyHTTPSConnectionPool,
}


class _PublicDestinationAdapter(HTTPAdapter):
    """A transport adapter whose connections refuse to talk to non-public
    peer addresses, whatever hostname or DNS answer led to them."""

    def init_poolmanager(
        self, connections: int, maxsize: int, block: bool = DEFAULT_POOLBLOCK, **pool_kwargs: Any
    ) -> None:
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = dict(_GUARDED_POOL_CLASSES)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        # proxied connections must be guarded too: here the socket-level check
        # validates the proxy's own address (the destination is then the
        # proxy's responsibility). SOCKS proxies use dedicated connection
        # classes that cannot be swapped for the guarded ones, so they are
        # refused outright instead of running unguarded.
        if proxy.lower().startswith("socks"):
            raise BlockedRequestError("SOCKS proxies are not supported: their connections cannot be address-checked")
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        manager.pool_classes_by_scheme = dict(_GUARDED_POOL_CLASSES)
        return manager


def _build_session(*, enforce_public_destinations: bool) -> requests.Session:
    """Builds the HTTP session. TLS certificate verification is always on,
    cookies are never stored (the generated traffic stays stateless and
    cannot be linked together by a tracking cookie), and the environment is
    not trusted: proxy variables, .netrc credentials and CA-bundle overrides
    are ignored, so the environment cannot silently reroute the traffic or
    attach credentials to it."""
    _install_transport_log_redaction()
    session = requests.Session()
    session.verify = True  # requests' default, stated explicitly: never disable it
    session.trust_env = False  # ignore HTTP(S)_PROXY, .netrc and CA-bundle environment variables
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))  # reject every cookie
    if enforce_public_destinations:
        adapter = _PublicDestinationAdapter()
        session.mount("http://", adapter)
        session.mount("https://", adapter)
    return session


def _is_reserved_loopback_name(host: str) -> bool:
    """RFC 6761 reserves "localhost" (and its subdomains) for loopback, so
    these names can be refused without a DNS lookup."""
    host = host.lower().rstrip(".")
    return host == "localhost" or host.endswith(".localhost")


def _parse_checked_url(url: str) -> ParseResult:
    """
    Parses a URL and enforces its structure: only http/https schemes, a
    usable hostname, a sane port and no embedded credentials.
    :param url: the URL to check
    :return: the parse result
    :raises ValueError: with the reason the URL is unacceptable
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        parsed.port  # noqa: B018 - accessing the property validates the port
    except ValueError as error:
        raise ValueError("the URL is malformed") from error
    if parsed.scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"only http and https URLs are allowed, got scheme {parsed.scheme or '<none>'!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs with embedded credentials are not allowed")
    if not host or any(char.isspace() for char in host):
        raise ValueError("the URL has no usable hostname")
    return parsed


def _redact_url(url: str) -> str:
    """
    Returns a form of the URL that is safe to log: credentials, the query
    string and the fragment are dropped, since they may carry tokens or
    session identifiers.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "<unparsable URL>"
    if not parsed.scheme or not host:
        return "<unparsable URL>"
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    suffix = "?<redacted>" if parsed.query else ""
    return f"{parsed.scheme}://{netloc}{parsed.path}{suffix}"


class _RedactQueryLogFilter(logging.Filter):
    """Redacts query strings in log records of the HTTP transport library,
    whose DEBUG request lines would otherwise echo tokens or session
    identifiers from visited URLs."""

    _QUERY = re.compile(r"\?\S+")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # never break logging over a malformed record
            return True
        redacted = self._QUERY.sub("?<redacted>", message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


_TRANSPORT_LOGGER_NAMES = (
    "urllib3",
    "urllib3.connection",
    "urllib3.connectionpool",
    "urllib3.poolmanager",
    "urllib3.util.retry",
)


def _install_transport_log_redaction() -> None:
    """Attaches the query-redaction filter to the transport library's
    loggers. Logger filters do not apply to child loggers, so each known
    urllib3 logger gets its own; installing twice adds nothing."""
    for name in _TRANSPORT_LOGGER_NAMES:
        logger = logging.getLogger(name)
        if not any(isinstance(existing, _RedactQueryLogFilter) for existing in logger.filters):
            logger.addFilter(_RedactQueryLogFilter())


_REQUIRED_CONFIG_KEYS = ("root_urls", "user_agents", "max_depth", "min_sleep", "max_sleep", "timeout")
_KNOWN_CONFIG_KEYS = frozenset((*_REQUIRED_CONFIG_KEYS, "blacklisted_urls", "allowed_domains"))


class Crawler:
    def __init__(self, allow_non_public_destinations: bool = False) -> None:
        """
        Initializes the Crawl class
        :param allow_non_public_destinations: disables the public-address-only
            policy (the DNS pre-flight check and the connect-time peer check).
            This exists ONLY so tests can talk to a server on localhost; it is
            deliberately not a configuration-file option, and production code
            must keep the default.
        """
        self._config: dict[str, Any] = {}
        self._links: list[str] = []
        self._start_time: float | None = None
        self.stats = CrawlStats()
        self._allow_non_public_destinations = allow_non_public_destinations
        self._robots_cache: dict[tuple[str, str, int | None], tuple[robotparser.RobotFileParser, float]] = {}
        # per-origin monotonic deadlines before which a 429'd origin's root
        # URLs are not contacted again (Retry-After honored in full)
        self._origin_cooldowns: dict[tuple[str, str, int | None], float] = {}
        self._session = _build_session(enforce_public_destinations=not allow_non_public_destinations)

    class CrawlerTimedOut(Exception):
        """
        Raised when the specified timeout is exceeded
        """

    def close(self) -> None:
        """Releases the pooled HTTP connections held by the crawler."""
        self._session.close()

    def _request(self, url: str) -> requests.Response:
        """
        Fetches a URL with a random user agent, enforcing every security
        policy: the URL and each redirect hop are validated (scheme,
        credentials, blacklist, allowlist, public destination, robots.txt)
        before any connection is made. The body is streamed and truncated at
        MAX_RESPONSE_SIZE; HTTP error statuses raise, and a 429 answer is
        honored with a bounded Retry-After pause before raising. This applies
        to root URLs and discovered links alike. Each call counts as one
        attempted page in the crawl statistics, ending as blocked (refused
        by a security policy), failed (any other error) or successful.
        :param url: the url to visit
        :return: the response Requests object, with its (possibly truncated)
                 body already read and the connection released
        """
        self.stats.pages_attempted += 1
        try:
            response = self._perform_get(url)
        except BlockedRequestError:
            self.stats.blocked_pages += 1
            raise
        except (requests.exceptions.RequestException, LocationParseError, ValueError):
            self.stats.failed_pages += 1
            raise
        self.stats.successful_pages += 1
        return response

    def _perform_get(self, url: str, *, check_robots: bool = True) -> requests.Response:
        """
        Performs a GET request, following redirects manually so that every
        hop is re-validated against the security policies before a
        connection to it is attempted. Counts every request actually sent
        and every redirect hop followed in the crawl statistics (robots.txt
        fetches included); page outcomes are counted by _request.
        :param url: the URL to fetch
        :param check_robots: whether to honor robots.txt (disabled only for
                             fetching robots.txt itself)
        :return: the final response, body read and capped
        """
        redirects_followed = 0
        while True:
            if self._is_origin_cooling_down(url):
                # one check for every fetch path — root URLs, discovered
                # links and each redirect hop — before any network activity,
                # robots.txt lookups included
                raise BlockedRequestError(
                    f"request to {_redact_url(url)} refused: its origin asked to be left alone (Retry-After)"
                )
            self._ensure_url_allowed(url, check_robots=check_robots)
            random_user_agent = random.choice(self._config["user_agents"])
            headers = {"user-agent": random_user_agent}
            response = self._session.get(
                url, headers=headers, timeout=REQUEST_TIMEOUT, stream=True, allow_redirects=False
            )
            self.stats.requests_sent += 1
            try:
                if response.is_redirect or response.is_permanent_redirect:
                    redirects_followed += 1
                    if redirects_followed > MAX_REDIRECTS:
                        raise requests.exceptions.TooManyRedirects(
                            f"gave up after {MAX_REDIRECTS} redirects fetching {_redact_url(url)}"
                        )
                    self.stats.redirects_followed += 1
                    # the next hop is validated at the top of the loop
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code == 429:
                    self._backoff_on_rate_limit(response)
                response.raise_for_status()
                self._read_body_capped(response, url)
                return response
            finally:
                response.close()

    def _read_body_capped(self, response: requests.Response, url: str) -> None:
        """Reads the (streamed) response body, truncated at MAX_RESPONSE_SIZE
        and bounded by the global timeout, and injects it back into the
        response so .content/.text keep working as usual."""
        chunks: list[bytes] = []
        size = 0
        # iter_content yields *decoded* (decompressed) data, so the size
        # cap also protects against compressed bombs
        for chunk in response.iter_content(chunk_size=_STREAM_CHUNK_SIZE):
            if self._is_timeout_reached():
                # a slow-dripping server cannot stall us past the timeout
                raise self.CrawlerTimedOut
            chunks.append(chunk)
            size += len(chunk)
            if size >= MAX_RESPONSE_SIZE:
                logging.debug("Response from %s exceeds %d bytes, truncating", _redact_url(url), MAX_RESPONSE_SIZE)
                break
        # requests offers no public way to attach an already-read body
        response._content = b"".join(chunks)[:MAX_RESPONSE_SIZE]

    def _ensure_url_allowed(self, url: str, *, check_robots: bool = True) -> ParseResult:
        """
        Enforces every per-URL security policy and returns the parse result:
        structural validity (scheme, credentials, hostname), the blacklist,
        the optional domain allowlist, the public-destination policy (every
        DNS answer must be a public address) and robots.txt.
        :param url: the URL about to be requested
        :raises BlockedRequestError: when any policy refuses the URL
        """
        try:
            parsed = _parse_checked_url(url)
        except ValueError as error:
            raise BlockedRequestError(f"blocked request to {_redact_url(url)}: {error}") from error
        host = parsed.hostname or ""
        if self._is_blacklisted(url):
            raise BlockedRequestError(f"blocked request to {_redact_url(url)}: the URL is blacklisted")
        if not self._domain_is_allowed(host):
            raise BlockedRequestError(
                f'blocked request to {_redact_url(url)}: host {host!r} does not match "allowed_domains"'
            )
        if not self._allow_non_public_destinations:
            default_port = 443 if parsed.scheme == "https" else 80
            self._ensure_public_destination(host, parsed.port or default_port)
        if check_robots and not self._robots_allows(parsed, url):
            raise BlockedRequestError(f"blocked request to {_redact_url(url)}: disallowed by robots.txt")
        return parsed

    def _ensure_public_destination(self, host: str, port: int) -> None:
        """
        Refuses hosts that are, or resolve to, a non-public address. For a
        hostname every DNS answer is checked; this is advisory (a later
        answer could differ), and the connect-time socket check in
        _ensure_socket_is_public is what actually prevents DNS rebinding.
        :param host: hostname or IP literal (no brackets)
        :param port: the port that would be connected to
        :raises BlockedRequestError: when a non-public address is involved
        """
        if _is_ip_literal(host):
            if not _is_public_address(host):
                raise BlockedRequestError(f"blocked connection to non-public address {host}")
            return
        if _is_reserved_loopback_name(host):
            raise BlockedRequestError(f"blocked connection to reserved loopback name {host}")
        try:
            address_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as error:
            raise requests.exceptions.ConnectionError(f"DNS resolution failed for {host}") from error
        if not address_infos:
            raise requests.exceptions.ConnectionError(f"DNS resolution returned no addresses for {host}")
        for info in address_infos:
            address = str(info[4][0])
            if not _is_public_address(address):
                raise BlockedRequestError(f"blocked: {host} resolves to the non-public address {address}")

    def _domain_is_allowed(self, host: str) -> bool:
        """
        Checks a hostname against the optional "allowed_domains" allowlist.
        An empty or missing allowlist allows every host; otherwise the host
        must equal an allowed domain or be a subdomain of one (matching on
        label boundaries, so "evil-example.com" never matches "example.com").
        """
        return self._host_matches_domains(host, self._config.get("allowed_domains"))

    @staticmethod
    def _host_matches_domains(host: str, domains: list[str] | None) -> bool:
        if not domains:
            return True
        host = host.lower().rstrip(".")
        return any(host == domain or host.endswith("." + domain) for domain in domains)

    def _robots_allows(self, parsed: ParseResult, url: str) -> bool:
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
        entry = self._robots_cache.get(cache_key)
        if entry is not None:
            parser, fetched_at = entry
            if time.monotonic() - fetched_at <= ROBOTS_CACHE_TTL:
                return parser.can_fetch("*", url)
            del self._robots_cache[cache_key]
        parser, cacheable = self._fetch_robots_parser(parsed.scheme, host, parsed.port)
        if cacheable:
            if len(self._robots_cache) >= ROBOTS_CACHE_MAX:
                self._robots_cache.pop(next(iter(self._robots_cache)))
            self._robots_cache[cache_key] = (parser, time.monotonic())
        return parser.can_fetch("*", url)

    def _fetch_robots_parser(
        self, scheme: str, host: str, port: int | None
    ) -> tuple[robotparser.RobotFileParser, bool]:
        """
        Fetches and parses a host's robots.txt through the same guarded
        request path as every other URL. A missing file (4xx) allows
        everything, the web-wide convention; an unreachable host, a server
        error (5xx) or a rate-limit answer (429) conservatively disallows
        the attempted request, but that verdict is marked non-cacheable so
        the next request to the host re-checks robots.txt.
        :return: the parser and whether its verdict may be cached
        """
        self.stats.robots_fetches += 1
        parser = robotparser.RobotFileParser()
        host_for_url = f"[{host}]" if ":" in host else host
        origin = f"{scheme}://{host_for_url}" if port is None else f"{scheme}://{host_for_url}:{port}"
        try:
            response = self._perform_get(f"{origin}/robots.txt", check_robots=False)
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

    def _backoff_on_rate_limit(self, response: requests.Response) -> None:
        """
        Honors an HTTP 429: sleeps for the Retry-After duration, bounded by
        RATE_LIMIT_BACKOFF_CAP and by the time left before the global timeout
        (so a hostile header can never stall the crawler), and records a
        per-origin cooldown for the full requested duration, so root URLs of
        the rate-limited origin are not contacted again before it passes.
        :param response: the 429 response
        """
        retry_after = response.headers.get("Retry-After", "")
        try:
            requested_delay = float(retry_after)
        except ValueError:
            try:
                # Retry-After may also be an HTTP-date (RFC 9110)
                retry_at = parsedate_to_datetime(retry_after)
                requested_delay = (retry_at - datetime.datetime.now(datetime.UTC)).total_seconds()
            except (ValueError, TypeError):
                # missing or unparsable header
                requested_delay = 1.0
        requested_delay = max(0.0, requested_delay)
        self._record_rate_limit_cooldown(response.url or "", requested_delay)
        delay = min(requested_delay, RATE_LIMIT_BACKOFF_CAP)
        remaining = self._remaining_time()
        if remaining is not None:
            delay = min(delay, max(remaining, 0.0))
        logging.info("Rate limited (429) on %s, backing off for %.1fs", _redact_url(response.url or ""), delay)
        time.sleep(delay)

    @staticmethod
    def _origin_key(url: str) -> tuple[str, str, int | None] | None:
        """Returns the (scheme, host, port) origin of a URL, or None when the
        URL has no usable origin. Implicit and explicit default ports yield
        the same key, so http://host/ and http://host:80/ share one origin."""
        try:
            parsed = urlparse(url)
            host = parsed.hostname
            port = parsed.port
        except ValueError:
            return None
        if not parsed.scheme or not host:
            return None
        if port is None:
            port = _DEFAULT_SCHEME_PORTS.get(parsed.scheme)
        return (parsed.scheme, host.lower(), port)

    def _record_rate_limit_cooldown(self, url: str, requested_delay: float) -> None:
        """Remembers until when a 429'd origin asked to be left alone, bounded
        by RATE_LIMIT_COOLDOWN_CAP; the map is purged of expired entries and
        bounded in size. A new 429 can only extend an existing cooldown,
        never shorten it."""
        key = self._origin_key(url)
        if key is None or requested_delay <= 0:
            return
        now = time.monotonic()
        self._origin_cooldowns = {k: deadline for k, deadline in self._origin_cooldowns.items() if deadline > now}
        if key not in self._origin_cooldowns and len(self._origin_cooldowns) >= _COOLDOWN_MAX_ENTRIES:
            self._origin_cooldowns.pop(next(iter(self._origin_cooldowns)))
        deadline = now + min(requested_delay, RATE_LIMIT_COOLDOWN_CAP)
        self._origin_cooldowns[key] = max(self._origin_cooldowns.get(key, deadline), deadline)

    def _is_origin_cooling_down(self, url: str) -> bool:
        """Tells whether the URL's origin is still inside a Retry-After
        cooldown; expired entries are dropped on the way."""
        key = self._origin_key(url)
        if key is None:
            return False
        deadline = self._origin_cooldowns.get(key)
        if deadline is None:
            return False
        if time.monotonic() >= deadline:
            del self._origin_cooldowns[key]
            return False
        return True

    @staticmethod
    def _get_response_text(response: requests.Response) -> str:
        """
        Decodes a response body to text. Trusts the charset declared by the
        server; when none is declared, tries UTF-8 (the dominant web encoding,
        which `requests` would otherwise fall back from to ISO-8859-1 for
        text/* responses) before deferring to the `requests` fallback.
        :param response: the response whose body should be decoded
        :return: the decoded response body
        """
        content_type = response.headers.get("content-type", "")
        if "charset" in content_type.lower():
            return response.text

        try:
            return response.content.decode("utf-8")
        except UnicodeDecodeError:
            return response.text

    @staticmethod
    def _normalize_link(link: str, root_url: str) -> str | None:
        """
        Normalizes links extracted from the DOM by making them all absolute, so
        we can request them, for example, turns a "/images" link extracted from https://imgur.com
        to "https://imgur.com/images"
        :param link: link found in the DOM
        :param root_url: the URL the DOM was loaded from
        :return: absolute link
        """
        try:
            parsed_url = urlparse(link)
        except ValueError:
            # urlparse can get confused about urls with the ']'
            # character and thinks it must be a malformed IPv6 URL
            return None
        parsed_root_url = urlparse(root_url)

        # '//' means keep the current protocol used to access this URL
        if link.startswith("//"):
            return f"{parsed_root_url.scheme}://{parsed_url.netloc}{parsed_url.path}"

        # possibly a relative path
        if not parsed_url.scheme:
            return urljoin(root_url, link)

        return link

    @staticmethod
    def _is_valid_url(url: str) -> bool:
        """
        Checks whether a URL is structurally acceptable: an http or https
        URL with a usable hostname and no embedded credentials. Used to
        filter out invalid values found in "href" attributes, for example
        "javascript:void(0)", "mailto:", "ftp://" or "data:" URLs.
        :param url: url to be checked
        :return: boolean indicating whether the URL is valid or not
        """
        try:
            _parse_checked_url(url)
        except ValueError:
            return False
        return True

    def _is_blacklisted(self, url: str) -> bool:
        """
        Checks is a URL is blacklisted
        :param url: full URL
        :return: boolean indicating whether a URL is blacklisted or not
        """
        return any(blacklisted_url in url for blacklisted_url in self._config["blacklisted_urls"])

    def _should_accept_url(self, url: str | None) -> bool:
        """
        Filters a URL on everything that can be decided without touching the
        network: structural validity, the blacklist, the optional domain
        allowlist, and (for IP-literal hosts) the public-address policy.
        DNS-dependent checks happen again at request time.
        :param url: full url to be checked
        :return: boolean of whether or not the url should be accepted and potentially visited
        """
        if not url or not self._is_valid_url(url):
            return False
        if self._is_blacklisted(url):
            return False
        host = urlparse(url).hostname or ""
        if not self._domain_is_allowed(host):
            return False
        if self._allow_non_public_destinations:
            return True
        if _is_reserved_loopback_name(host):
            return False
        if _is_ip_literal(host):
            return _is_public_address(host)
        return True

    def _extract_urls(self, body: bytes | str, root_url: str) -> list[str]:
        """
        gathers links to be visited in the future from a web page's body.
        does it by finding "href" attributes in the DOM
        :param body: the HTML body to extract links from
        :param root_url: the root URL of the given body
        :return: list of extracted links
        """
        if isinstance(body, bytes):
            try:
                body = body.decode("utf-8")
            except UnicodeDecodeError:
                # fall back to a lenient single-byte codec that accepts any byte,
                # so a page with a legacy encoding can't fail the crawl
                body = body.decode("latin-1")

        pattern = r"href=[\"'](?!#)(.*?)[\"'].*?"  # ignore links starting with #, no point in re-visiting the same page
        urls = re.findall(pattern, body)

        normalize_urls = (self._normalize_link(url, root_url) for url in urls)
        return [url for url in normalize_urls if url is not None and self._should_accept_url(url)]

    def _remove_and_blacklist(self, link: str) -> None:
        """
        Removes a link from our current links list
        and blacklists it so we don't visit it in the future
        :param link: link to remove and blacklist
        """
        self._config["blacklisted_urls"].append(link)
        self._links.remove(link)

    def _sleep_between_requests(self, minimum: float = 0.0) -> None:
        """
        Sleeps for a random duration between min_sleep and max_sleep, raised
        to at least `minimum` and bounded by the time left before the global
        timeout. min_sleep == max_sleep is allowed (a fixed pace).
        :param minimum: a floor for the pause, used by failure paths so zero
                        sleep settings cannot cause a tight retry loop
        """
        delay = max(random.uniform(self._config["min_sleep"], self._config["max_sleep"]), minimum)
        remaining = self._remaining_time()
        if remaining is not None:
            delay = min(delay, max(remaining, 0.0))
        time.sleep(delay)

    def _browse_from_links(self, depth: int = 0) -> None:
        """
        Selects a random link out of the available link list and visits it,
        iteratively, until a dead end is reached, the maximum depth is hit or
        the timeout expires. Blacklists any link that is not responsive,
        refused by a security policy, or that contains no other links.
        :param depth: our current link depth
        """
        while self._links and depth < self._config["max_depth"]:
            if self._is_timeout_reached():
                raise self.CrawlerTimedOut

            random_link = random.choice(self._links)
            if self._is_origin_cooling_down(random_link):
                # a cooling origin is skipped, not blacklisted: the cooldown
                # is temporary while the blacklist is permanent
                self._links.remove(random_link)
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)
                continue
            try:
                logging.info("Visiting %s", _redact_url(random_link))
                response = self._request(random_link)
                sub_page = self._get_response_text(response)
                # resolve relative links against the final URL after redirects
                base_url = response.url or random_link
                sub_links = self._extract_urls(sub_page, base_url)

                # sleep for a random amount of time
                self._sleep_between_requests()

                # make sure we have more than 1 link to pick from
                if len(sub_links) > 1:
                    self._links = sub_links
                else:
                    # dead end: remove the link from our list and blacklist it
                    self._remove_and_blacklist(random_link)

            except (requests.exceptions.RequestException, LocationParseError, ValueError):
                # ValueError covers malformed URLs (e.g. bad IPv6 literals) that
                # urllib raises before requests can wrap them in RequestException
                logging.debug("Exception on URL: %s, removing from list and trying again!", _redact_url(random_link))
                self._remove_and_blacklist(random_link)
                # pace failures so a page full of dead or refused links can
                # never cause a burst of rapid-fire attempts
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            depth += 1

        logging.debug("Hit a dead end, moving to the next root URL")

    def load_config_file(self, file_path: str) -> None:
        """
        Loads and decodes a JSON config file, validates it, and sets the
        config of the crawler instance to the loaded one
        :param file_path: path of the config file
        :return:
        """
        with open(file_path) as config_file:
            config = json.load(config_file)
            self.set_config(config)

    def set_config(self, config: dict[str, Any]) -> None:
        """
        Validates and sets the config of the crawler instance to the provided
        dict. Missing optional fields are filled in on the dict in place
        ("blacklisted_urls" defaults to an empty list) and "allowed_domains"
        entries are normalized to lowercase.
        :param config: dict of configuration options, for example:
        {
            "root_urls": [],
            "blacklisted_urls": [],
            "click_depth": 5
            ...
        }
        :raises ValueError: with an actionable message when the configuration
                            is invalid
        """
        self._validate_config(config)
        self._config = config

    def set_option(self, option: str, value: Any) -> None:
        """
        Sets a specific key in the config dict, re-validating the resulting
        configuration first.
        :param option: the option key in the config, for example: "max_depth"
        :param value: value for the option
        :raises ValueError: when the new value makes the configuration invalid
        """
        candidate = dict(self._config)
        candidate[option] = value
        self._validate_config(candidate)
        self._config[option] = candidate[option]

    def _validate_config(self, config: dict[str, Any]) -> None:
        """
        Checks configuration fields, types, ranges and required values, and
        raises ValueError with an actionable message on the first problem.
        Unknown keys are kept but reported with a warning.
        """

        def fail(message: str) -> NoReturn:
            raise ValueError(f"configuration error: {message}")

        if not isinstance(config, dict):
            fail("the configuration must be a JSON object")
        for key in _REQUIRED_CONFIG_KEYS:
            if key not in config:
                fail(f'"{key}" is required')
        unknown_keys = sorted(set(config) - _KNOWN_CONFIG_KEYS)
        if unknown_keys:
            logging.warning("Unknown configuration keys are ignored: %s", ", ".join(unknown_keys))

        def check_string_list(key: str, values: Any, *, allow_empty: bool) -> None:
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                fail(f'"{key}" must be a list of strings')
            if not allow_empty and not values:
                fail(f'"{key}" must contain at least one entry')

        check_string_list("root_urls", config["root_urls"], allow_empty=False)
        check_string_list("user_agents", config["user_agents"], allow_empty=False)
        if any(not agent.strip() for agent in config["user_agents"]):
            fail('"user_agents" entries must be non-empty strings')
        check_string_list("blacklisted_urls", config.setdefault("blacklisted_urls", []), allow_empty=True)

        allowed_domains = config.get("allowed_domains")
        if allowed_domains is not None:
            check_string_list("allowed_domains", allowed_domains, allow_empty=True)
            normalized_domains = []
            for index, domain in enumerate(allowed_domains):
                cleaned = domain.strip().lower().rstrip(".")
                if not cleaned or any(char in cleaned for char in "/:@?#") or any(c.isspace() for c in cleaned):
                    # the entry itself is not echoed: it could carry credentials
                    fail(f'"allowed_domains" entries must be bare hostnames like "example.com" (entry {index})')
                normalized_domains.append(cleaned)
            config["allowed_domains"] = normalized_domains

        for key in ("min_sleep", "max_sleep"):
            value = config[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                fail(f'"{key}" must be a number of seconds >= 0, got {value!r}')
        if config["min_sleep"] > config["max_sleep"]:
            fail(f'"min_sleep" ({config["min_sleep"]!r}) must not exceed "max_sleep" ({config["max_sleep"]!r})')

        max_depth = config["max_depth"]
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
            fail(f'"max_depth" must be an integer >= 1, got {max_depth!r}')

        timeout = config["timeout"]
        if timeout is not False and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 0):
            fail(f'"timeout" must be false or a number of seconds >= 0, got {timeout!r}')

        for index, url in enumerate(config["root_urls"]):
            try:
                parsed = _parse_checked_url(url)
            except ValueError as error:
                fail(f"root_urls[{index}] ({_redact_url(url)}): {error}")
            host = parsed.hostname or ""
            if not self._host_matches_domains(host, config.get("allowed_domains")):
                fail(f'root_urls[{index}] ({_redact_url(url)}) does not match "allowed_domains"')
            if not self._allow_non_public_destinations and (
                _is_reserved_loopback_name(host) or (_is_ip_literal(host) and not _is_public_address(host))
            ):
                fail(
                    f"root_urls[{index}] ({_redact_url(url)}) points at a non-public address, "
                    "which is blocked by default"
                )

    def _remaining_time(self) -> float | None:
        """
        Computes how many seconds are left before the global timeout.
        :return: remaining seconds (may be negative), or None when no timeout
                 is configured or the crawl has not started
        """
        if self._config["timeout"] is False:  # False is set when no timeout is desired
            return None
        if self._start_time is None:
            return None
        return self._config["timeout"] - (time.monotonic() - self._start_time)

    def _is_timeout_reached(self) -> bool:
        """
        Determines whether the specified timeout has reached, if no timeout
        is specified then return false
        :return: boolean indicating whether the timeout has reached
        """
        remaining = self._remaining_time()
        return remaining is not None and remaining <= 0

    def crawl(self) -> None:
        """
        Collects links from our root urls, stores them and then calls
        `_browse_from_links` to browse them. The configured timeout is honored
        on every path, including unreachable root URLs and pages without
        links; failed root fetches are paced to avoid busy-looping.
        :raises ValueError: when the configuration contains no root URLs
        """
        if not self._config.get("root_urls"):
            raise ValueError('configuration error: "root_urls" must contain at least one URL')

        self._start_time = time.monotonic()

        while not self._is_timeout_reached():
            url = random.choice(self._config["root_urls"])
            if self._is_origin_cooling_down(url):
                # this origin asked (via Retry-After) to be left alone: pick
                # another root if one is available, otherwise just wait
                available = [root for root in self._config["root_urls"] if not self._is_origin_cooling_down(root)]
                if not available:
                    logging.debug("All root URLs are in a rate-limit cooldown, waiting")
                    self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)
                    continue
                url = random.choice(available)
            try:
                response = self._request(url)
                body = self._get_response_text(response)
                # resolve relative links against the final URL after redirects
                self._links = self._extract_urls(body, response.url or url)
                logging.debug("found %d links", len(self._links))
                self._browse_from_links()
                if not self._links:
                    # the root led to a dead end: pace the retry so a
                    # link-less root is not hammered in a tight loop
                    self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except self.CrawlerTimedOut:
                break

            except requests.exceptions.RequestException:
                logging.warning("Error connecting to root url: %s", _redact_url(url))
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except MemoryError:
                logging.warning("Error: content at url: %s is exhausting the memory", _redact_url(url))
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except (LocationParseError, ValueError):
                logging.warning("Error encountered during parsing of: %s", _redact_url(url))
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

        logging.info("Timeout has exceeded, exiting")


def _handle_stop_signal(signum: int, frame: FrameType | None) -> None:
    """
    Converts SIGTERM into a KeyboardInterrupt so the crawler shuts down
    cleanly through the same path as Ctrl-C.
    """
    raise KeyboardInterrupt


_LOG_LEVEL_NAMES = ("debug", "info", "warning", "error", "critical")
# long-standing aliases of the logging module, kept for backward compatibility
_LOG_LEVEL_ALIASES = {"warn": "warning", "fatal": "critical"}


def _log_level(text: str) -> str:
    """argparse type for --log: a canonical level name, case-insensitively,
    with the historical "warn" and "fatal" aliases still accepted."""
    name = text.lower()
    name = _LOG_LEVEL_ALIASES.get(name, name)
    if name not in _LOG_LEVEL_NAMES:
        valid = ", ".join((*_LOG_LEVEL_NAMES, *_LOG_LEVEL_ALIASES))
        raise argparse.ArgumentTypeError(f"invalid level: {text!r} (choose from {valid})")
    return name


_CLI_DESCRIPTION = """\
Generate random HTTP/DNS traffic noise by crawling the public web, starting
from the root URLs of the configuration file."""

_CLI_EPILOG = """\
examples:
  noisy --config config.json                     run until interrupted (Ctrl-C)
  noisy --config config.json --timeout 300       stop after five minutes
  noisy --config config.json --stats             print run statistics at the end
  noisy --config config.json --validate-config   check the config file and exit
  noisy --config config.json --dry-run           show what would run; no network activity
  noisy --config config.json -q --timeout 3600   an hour of noise, warnings and errors only
  noisy --config config.json -v                  detailed debug logging

exit codes:
  0  clean run (timeout reached, or stopped by Ctrl-C / SIGTERM)
  1  configuration or runtime error
  2  command-line usage error
"""


def _positive_int(text: str) -> int:
    """argparse type for --timeout: a whole number of seconds >= 1."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer value: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds, got {value}")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="noisy",
        description=_CLI_DESCRIPTION,
        epilog=_CLI_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_resolve_version()}")
    parser.add_argument("--config", metavar="FILE", required=True, help="path to the JSON configuration file")
    parser.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=_positive_int,
        default=None,
        help="stop crawling after this many seconds (overrides the config file's timeout)",
    )
    parser.add_argument(
        "--log",
        metavar="LEVEL",
        type=_log_level,
        default=None,
        help=f"logging level: {', '.join(_LOG_LEVEL_NAMES)} (default: info)",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-q", "--quiet", action="store_true", help="suppress non-essential output (warnings and errors only)"
    )
    verbosity.add_argument("-v", "--verbose", action="store_true", help="enable detailed debug logging")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--validate-config",
        action="store_true",
        help="validate the configuration and exit; no network activity (not even DNS lookups)",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="show the effective configuration (sensitive values redacted) and exit; no network activity",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="print final run statistics when the crawl ends (elapsed time, requests sent, page successes, "
        "failures and blocked URLs, redirects, robots.txt fetches)",
    )
    return parser


def _check_argument_conflicts(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Rejects (exit code 2) argument combinations that argparse's
    mutually-exclusive groups cannot express."""
    if args.log is not None and (args.quiet or args.verbose):
        parser.error("argument --log: not allowed with --quiet or --verbose")
    if args.stats and (args.validate_config or args.dry_run):
        parser.error("argument --stats: not allowed with --validate-config or --dry-run (no requests are made)")


def _resolve_log_level(args: argparse.Namespace) -> int:
    if args.verbose:
        return logging.DEBUG
    if args.quiet:
        return logging.WARNING
    return getattr(logging, (args.log or "info").upper())


def _format_effective_config(config: dict[str, Any], args: argparse.Namespace) -> str:
    """
    Renders the effective configuration for --dry-run. Sensitive data is
    redacted: root URLs lose credentials, query strings and fragments, and
    blacklist entries (which may carry tokens) are only counted.
    """
    root_urls = config["root_urls"]
    allowed_domains = config.get("allowed_domains")
    timeout = config["timeout"]
    if timeout is False:
        timeout_text = "none (run until interrupted)"
    else:
        timeout_text = f"{timeout} seconds" + (" (from --timeout)" if args.timeout is not None else "")
    lines = [
        f"noisy {_resolve_version()} dry run: no network requests will be made",
        "",
        f"config file:       {args.config}",
        f"root URLs ({len(root_urls)}):",
        *(f"  {_redact_url(url)}" for url in root_urls),
        f"allowed domains:   {', '.join(allowed_domains) if allowed_domains else 'any public domain'}",
        f"blacklisted URLs:  {len(config['blacklisted_urls'])} entries (values not shown)",
        f"user agents:       {len(config['user_agents'])} entries (picked at random per request)",
        f"max depth:         {config['max_depth']}",
        f"sleep per request: {config['min_sleep']} to {config['max_sleep']} seconds",
        f"timeout:           {timeout_text}",
        f"log level:         {logging.getLevelName(_resolve_log_level(args)).lower()}",
        "security:          public destinations only, robots.txt honored, TLS verification on",
    ]
    return "\n".join(lines)


def _format_stats(stats: CrawlStats, elapsed: float) -> str:
    """Renders the final runtime statistics for --stats. HTTP requests count
    everything sent on the wire; the page counters classify each attempted
    page fetch by its outcome, with redirect hops and robots.txt lookups
    reported separately so nothing is double-counted."""
    lines = [
        "run statistics:",
        f"  elapsed time:            {elapsed:.1f} seconds",
        f"  HTTP requests sent:      {stats.requests_sent} (pages, redirect hops and robots.txt)",
        f"  page fetches attempted:  {stats.pages_attempted}",
        f"    successful:            {stats.successful_pages}",
        f"    failed:                {stats.failed_pages}",
        f"    blocked by policy:     {stats.blocked_pages}",
        f"  redirects followed:      {stats.redirects_followed}",
        f"  robots.txt fetches:      {stats.robots_fetches}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _check_argument_conflicts(parser, args)

    logging.basicConfig(level=_resolve_log_level(args))

    crawler = Crawler()
    try:
        try:
            crawler.load_config_file(args.config)
            if args.timeout is not None:
                crawler.set_option("timeout", args.timeout)
        except OSError as error:
            logging.error("could not read the config file %s: %s", args.config, error.strerror or error)
            raise SystemExit(EXIT_ERROR) from error
        except json.JSONDecodeError as error:
            logging.error("the config file %s is not valid JSON: %s", args.config, error)
            raise SystemExit(EXIT_ERROR) from error
        except ValueError as error:
            logging.error("%s", error)
            raise SystemExit(EXIT_ERROR) from error

        if args.validate_config:
            print(f"OK: {args.config} is a valid noisy configuration")
            return
        if args.dry_run:
            print(_format_effective_config(crawler._config, args))
            return

        signal.signal(signal.SIGTERM, _handle_stop_signal)
        started = time.monotonic()
        try:
            crawler.crawl()
        except KeyboardInterrupt:
            logging.info("Interrupted, shutting down")
        except ValueError as error:
            logging.error("%s", error)
            raise SystemExit(EXIT_ERROR) from error
        finally:
            if args.stats:
                print(_format_stats(crawler.stats, time.monotonic() - started))
    finally:
        crawler.close()


if __name__ == "__main__":
    main()
