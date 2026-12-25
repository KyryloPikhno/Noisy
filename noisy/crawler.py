"""The crawler itself: the request path with every security policy enforced,
link extraction, rate-limit cooldowns and the crawl loop."""

from __future__ import annotations

import contextlib
import datetime
import json
import random
import time
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import ParseResult, urljoin, urlparse, urlsplit, urlunsplit

import requests
from urllib3.exceptions import LocationParseError

from noisy import exceptions
from noisy.config import host_matches_domains, url_matches_blacklist, validate_config
from noisy.constants import (
    COOLDOWN_MAX_ENTRIES,
    DEAD_LINKS_MAX,
    DEFAULT_SCHEME_PORTS,
    MAX_REDIRECTS,
    MAX_RESPONSE_SIZE,
    MAX_URL_LENGTH,
    MIN_FAILURE_PAUSE,
    RATE_LIMIT_BACKOFF_CAP,
    RATE_LIMIT_COOLDOWN_CAP,
    RATE_LIMIT_DEFAULT_BACKOFF,
    REQUEST_TIMEOUT,
    STREAM_CHUNK_SIZE,
)
from noisy.exceptions import BlockedRequestError
from noisy.http_client import blocked_cause, build_session
from noisy.links import extract_hrefs
from noisy.logs import get_logger
from noisy.robots import RobotsCache
from noisy.security import (
    ensure_public_destination,
    is_ip_literal,
    is_public_address,
    is_reserved_loopback_name,
    parse_checked_url,
    printable,
    redact_url,
)
from noisy.stats import CrawlStats

log = get_logger(__name__)


def _failure_fields(error: BaseException) -> dict[str, Any]:
    """
    The structured log fields that say why a fetch failed: the kind of
    error, the HTTP status behind an error answer, and the reason of a
    policy refusal (whose text quotes redacted URLs only). The message of
    any other error is left out, since it may quote a URL as it was.
    """
    fields: dict[str, Any] = {"error": type(error).__name__}
    response = getattr(error, "response", None)
    if isinstance(error, requests.exceptions.HTTPError) and response is not None:
        fields["status"] = response.status_code
    if isinstance(error, BlockedRequestError):
        fields["reason"] = printable(str(error))
    return fields


class Crawler:
    # kept as a nested alias so Crawler.CrawlerTimedOut, the long-standing
    # public spelling, keeps working
    CrawlerTimedOut = exceptions.CrawlerTimedOut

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
        # links given up on at run time (unresponsive, refused, or leading
        # nowhere), remembered so they are not picked again: exact URLs in
        # the order they died, bounded by DEAD_LINKS_MAX. They are kept
        # apart from the configured "blacklisted_urls", whose entries match
        # as substrings: a dead "https://site/" must not disable its site.
        self._dead_links: dict[str, None] = {}
        self._start_time: float | None = None
        self.stats = CrawlStats()
        self._allow_non_public_destinations = allow_non_public_destinations
        self._robots = RobotsCache(fetch=self._fetch_robots_resource)
        # per-origin monotonic deadlines before which a 429'd origin's root
        # URLs are not contacted again (Retry-After honored in full)
        self._origin_cooldowns: dict[tuple[str, str, int | None], float] = {}
        self._session = build_session(enforce_public_destinations=not allow_non_public_destinations)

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
        by a security policy), failed (any other error) or successful; only
        an attempt cut short by the global timeout or an interruption is
        left without an outcome.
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
        except (requests.exceptions.RequestException, LocationParseError, ValueError, MemoryError):
            self.stats.failed_pages += 1
            raise
        self.stats.successful_pages += 1
        return response

    def _perform_get(self, url: str, *, check_robots: bool = True) -> requests.Response:
        """
        Performs a GET request, following redirects manually so that every
        hop is re-validated against the security policies before a
        connection to it is attempted. Every request issued on the way, and
        every redirect hop whose request was issued, is counted in the crawl
        statistics by _send (robots.txt fetches included); page outcomes are
        counted by _request.
        :param url: the URL to fetch
        :param check_robots: whether to honor robots.txt (disabled only for
                             fetching robots.txt itself)
        :return: the final response, body read and capped
        """
        hops = 0
        while True:
            if self._is_origin_cooling_down(url):
                # one check for every fetch path — root URLs, discovered
                # links and each redirect hop — before any network activity,
                # robots.txt lookups included
                raise BlockedRequestError(
                    f"request to {redact_url(url)} refused: its origin asked to be left alone (Retry-After)"
                )
            # The robots.txt lookup of a host is not a page visit, so the
            # blacklist does not apply to it: a pattern such as ".txt" would
            # otherwise make every robots.txt "unreachable" and thereby
            # disallow every page of every host. Wherever a server redirects
            # the lookup is an ordinary URL again, blacklist included.
            self._ensure_url_allowed(url, check_robots=check_robots, check_blacklist=check_robots or hops > 0)
            response = self._send(url, redirected=hops > 0)
            try:
                if response.is_redirect or response.is_permanent_redirect:
                    hops += 1
                    if hops > MAX_REDIRECTS:
                        raise requests.exceptions.TooManyRedirects(
                            f"gave up after {MAX_REDIRECTS} redirects fetching {redact_url(url)}"
                        )
                    # the next hop is validated at the top of the loop, and
                    # counted as followed once its request is issued
                    url = self._redirect_target(url, response)
                    continue
                if response.status_code == 429:
                    self._backoff_on_rate_limit(response)
                response.raise_for_status()
                self._read_body_capped(response, url)
                return response
            finally:
                response.close()

    def _send(self, url: str, *, redirected: bool) -> requests.Response:
        """
        Issues one GET request with a random user agent and counts it. A
        request counts as sent from the moment it is handed to the network,
        whether or not an answer ever comes back: timeouts, resets, failed
        connections and interrupted requests are all included. A redirect
        hop counts as followed at that same moment, which is why a redirect
        to a refused destination is never counted.
        Two kinds of failure mean that nothing was handed to the network,
        and are counted as neither sent nor followed: a URL the HTTP stack
        cannot address (a host name it cannot encode, for example), and a
        connection stopped by the transport's own address guard (the last
        line of defense against DNS rebinding), which is raised as the
        policy refusal it is. Every other error counts as sent, including
        the ValueErrors `requests` raises on an answer it received but
        cannot make sense of (a malformed redirect target or header).
        :param url: the already validated URL to request
        :param redirected: whether this request follows a redirect
        :return: the response, headers received and body not yet read
        """
        issued = True
        try:
            return self._session.get(
                url,
                headers={"user-agent": random.choice(self._config["user_agents"])},
                timeout=REQUEST_TIMEOUT,
                stream=True,
                allow_redirects=False,
            )
        except (requests.exceptions.InvalidURL, LocationParseError):
            # how requests and urllib3 report a URL they cannot address;
            # both give up before contacting anyone
            issued = False
            raise
        except requests.exceptions.RequestException as error:
            refusal = blocked_cause(error)
            if refusal is None:
                raise
            issued = False
            raise BlockedRequestError(str(refusal)) from error
        finally:
            if issued:
                self.stats.requests_sent += 1
                if redirected:
                    self.stats.redirects_followed += 1

    @staticmethod
    def _redirect_target(url: str, response: requests.Response) -> str:
        """
        Resolves the Location header of a redirect against the URL that
        answered. Header bytes arrive decoded as ISO-8859-1, but a non-ASCII
        redirect target is in practice sent as raw UTF-8; it is read as
        such when it is valid UTF-8 (as browsers and `requests` itself do),
        instead of being requested as mojibake.
        """
        location = response.headers["location"]
        # anything that is not UTF-8 read as ISO-8859-1 is kept as received
        with contextlib.suppress(UnicodeError):
            location = location.encode("latin-1").decode("utf-8")
        return urljoin(url, location)

    def _read_body_capped(self, response: requests.Response, url: str) -> None:
        """Reads the (streamed) response body, truncated at MAX_RESPONSE_SIZE
        and bounded by the global timeout, and injects it back into the
        response so .content/.text keep working as usual."""
        chunks: list[bytes] = []
        size = 0
        # iter_content yields *decoded* (decompressed) data, so the size
        # cap also protects against compressed bombs
        for chunk in response.iter_content(chunk_size=STREAM_CHUNK_SIZE):
            if self._is_timeout_reached():
                # a slow-dripping server cannot stall us past the timeout
                raise self.CrawlerTimedOut
            chunks.append(chunk)
            size += len(chunk)
            if size >= MAX_RESPONSE_SIZE:
                shown = redact_url(url)
                log.debug(
                    "response.truncated",
                    "Response from %s exceeds %d bytes, truncating",
                    shown,
                    MAX_RESPONSE_SIZE,
                    url=shown,
                    limit_bytes=MAX_RESPONSE_SIZE,
                )
                break
        # requests offers no public way to attach an already-read body
        response._content = b"".join(chunks)[:MAX_RESPONSE_SIZE]

    def _ensure_url_allowed(self, url: str, *, check_robots: bool = True, check_blacklist: bool = True) -> ParseResult:
        """
        Enforces every per-URL security policy and returns the parse result:
        structural validity (scheme, credentials, hostname), the blacklist,
        the optional domain allowlist, the public-destination policy (every
        DNS answer must be a public address) and robots.txt.
        :param url: the URL about to be requested
        :param check_robots: whether to honor robots.txt (disabled only for
                             fetching robots.txt itself)
        :param check_blacklist: whether the blacklist applies (disabled only
                                for the robots.txt lookup of a host, never
                                for a page or for a redirect target)
        :raises BlockedRequestError: when any policy refuses the URL
        """
        try:
            parsed = parse_checked_url(url)
        except ValueError as error:
            raise BlockedRequestError(f"blocked request to {redact_url(url)}: {error}") from error
        host = parsed.hostname or ""
        if check_blacklist and self._is_blacklisted(url):
            raise BlockedRequestError(f"blocked request to {redact_url(url)}: the URL is blacklisted")
        if not self._domain_is_allowed(host):
            raise BlockedRequestError(
                f'blocked request to {redact_url(url)}: host {host!r} does not match "allowed_domains"'
            )
        if not self._allow_non_public_destinations:
            default_port = 443 if parsed.scheme == "https" else 80
            self._ensure_public_destination(host, parsed.port or default_port)
        if check_robots and not self._robots_allows(parsed, url):
            raise BlockedRequestError(f"blocked request to {redact_url(url)}: disallowed by robots.txt")
        return parsed

    def _ensure_public_destination(self, host: str, port: int) -> None:
        """Refuses hosts that are, or resolve to, a non-public address; the
        actual checks live in noisy.security.ensure_public_destination."""
        ensure_public_destination(host, port)

    def _domain_is_allowed(self, host: str) -> bool:
        """
        Checks a hostname against the optional "allowed_domains" allowlist.
        An empty or missing allowlist allows every host; otherwise the host
        must equal an allowed domain or be a subdomain of one (matching on
        label boundaries, so "evil-example.com" never matches "example.com").
        """
        return host_matches_domains(host, self._config.get("allowed_domains"))

    def _robots_allows(self, parsed: ParseResult, url: str) -> bool:
        """Checks a URL against its host's robots.txt through the bounded,
        TTL-expiring cache (see noisy.robots.RobotsCache)."""
        return self._robots.allows(parsed, url)

    def _fetch_robots_resource(self, url: str) -> requests.Response:
        """Fetches robots.txt through the guarded request path; every fetch
        attempt (cache miss) is counted, successful or not."""
        self.stats.robots_fetches += 1
        return self._perform_get(url, check_robots=False)

    def _backoff_on_rate_limit(self, response: requests.Response) -> None:
        """
        Honors an HTTP 429: sleeps for the Retry-After duration, bounded by
        RATE_LIMIT_BACKOFF_CAP and by the time left before the global timeout
        (so a hostile header can never stall the crawler), and records a
        per-origin cooldown for the full requested duration, so root URLs of
        the rate-limited origin are not contacted again before it passes.
        A missing or unusable header means RATE_LIMIT_DEFAULT_BACKOFF.
        :param response: the 429 response
        """
        requested_delay = self._parse_retry_after(response.headers.get("Retry-After", ""))
        self._record_rate_limit_cooldown(response.url or "", requested_delay)
        delay = min(requested_delay, RATE_LIMIT_BACKOFF_CAP)
        remaining = self._remaining_time()
        if remaining is not None:
            delay = min(delay, max(remaining, 0.0))
        shown = redact_url(response.url or "")
        log.info(
            "rate_limit.backoff",
            "Rate limited (429) on %s, backing off for %.1fs",
            shown,
            delay,
            url=shown,
            delay_seconds=delay,
            # what the server asked for, as far as it is honored
            retry_after_seconds=min(requested_delay, RATE_LIMIT_COOLDOWN_CAP),
        )
        time.sleep(delay)

    @staticmethod
    def _parse_retry_after(value: str) -> float:
        """
        Turns a Retry-After header value into a number of seconds to wait.
        Both forms of RFC 9110 are understood: a number of seconds, and an
        HTTP date (taken as GMT when it names no zone, as HTTP dates always
        are). A date in the past means no wait. The result is never negative
        and never NaN, but it may be huge or infinite: the callers cap it.
        Anything unusable (missing, not a number, NaN, negative, an invalid
        or overflowing date) yields RATE_LIMIT_DEFAULT_BACKOFF, so a server
        can never turn its rate limit into "no pause at all" or into a crash.
        :param value: the raw header value
        :return: the requested delay in seconds, >= 0
        """
        try:
            seconds = float(value)
        except ValueError:
            pass  # not a number: maybe an HTTP date
        else:
            # NaN compares false with everything and is refused with the negatives
            return max(0.0, seconds) if seconds >= 0 else RATE_LIMIT_DEFAULT_BACKOFF
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=datetime.UTC)
            return max(0.0, (retry_at - datetime.datetime.now(datetime.UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            # OverflowError: a date field too large for the C integers behind datetime
            return RATE_LIMIT_DEFAULT_BACKOFF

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
            port = DEFAULT_SCHEME_PORTS.get(parsed.scheme)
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
        if key not in self._origin_cooldowns and len(self._origin_cooldowns) >= COOLDOWN_MAX_ENTRIES:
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
        to "https://imgur.com/images". Links are resolved the way a browser
        resolves them: relative paths against the page, "//host/path?query"
        with the scheme of the page, "?query" against the page itself. The
        fragment is dropped: it never reaches a server, so "/page#a" and
        "/page#b" are the same resource.
        :param link: link found in the DOM
        :param root_url: the URL the DOM was loaded from
        :return: absolute link, or None when the link cannot be parsed
        """
        try:
            absolute = urljoin(root_url, link)
            return urlunsplit(urlsplit(absolute)._replace(fragment=""))
        except ValueError:
            # urllib refuses some malformed links outright, for example one
            # with an unbalanced "[", which it takes for a broken IPv6 literal
            return None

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
            parse_checked_url(url)
        except ValueError:
            return False
        return True

    def _is_blacklisted(self, url: str) -> bool:
        """
        Checks is a URL is blacklisted, that is, whether one of the
        configured "blacklisted_urls" patterns occurs in it (see
        noisy.config.url_matches_blacklist). Links given up on at run time
        are not patterns: _should_accept_url matches those exactly.
        :param url: full URL
        :return: boolean indicating whether a URL is blacklisted or not
        """
        return url_matches_blacklist(url, self._config["blacklisted_urls"])

    def _should_accept_url(self, url: str | None) -> bool:
        """
        Filters a URL on everything that can be decided without touching the
        network: length, structural validity, the links already given up
        on, the blacklist, the optional domain allowlist, and (for
        IP-literal hosts) the public-address policy. DNS-dependent checks
        happen again at request time.
        :param url: full url to be checked
        :return: boolean of whether or not the url should be accepted and potentially visited
        """
        if not url or len(url) > MAX_URL_LENGTH or not self._is_valid_url(url):
            return False
        if url in self._dead_links or self._is_blacklisted(url):
            return False
        host = urlparse(url).hostname or ""
        if not self._domain_is_allowed(host):
            return False
        if self._allow_non_public_destinations:
            return True
        if is_reserved_loopback_name(host):
            return False
        if is_ip_literal(host):
            return is_public_address(host)
        return True

    def _extract_urls(self, body: bytes | str, root_url: str) -> list[str]:
        """
        gathers links to be visited in the future from a web page's body.
        does it by finding the "href" attributes of the hyperlinks (<a> and
        <area> elements) in the DOM, see noisy.links.extract_hrefs
        :param body: the HTML body to extract links from
        :param root_url: the root URL of the given body
        :return: list of extracted links: absolute, acceptable, without
                 duplicates, in document order
        """
        if isinstance(body, bytes):
            try:
                body = body.decode("utf-8")
            except UnicodeDecodeError:
                # fall back to a lenient single-byte codec that accepts any byte,
                # so a page with a legacy encoding can't fail the crawl
                body = body.decode("latin-1")

        # a page commonly links to the same URL several times, and spells it
        # in several ways: one resource is one link
        candidates = dict.fromkeys(self._normalize_link(href, root_url) for href in extract_hrefs(body))
        return [url for url in candidates if url is not None and self._should_accept_url(url)]

    def _remove_and_blacklist(self, link: str) -> None:
        """
        Removes a link from our current links list
        and blacklists it so we don't visit it in the future. Only this
        exact URL is given up on (the configuration's "blacklisted_urls" is
        left alone), and no more than DEAD_LINKS_MAX links are remembered:
        the oldest is forgotten first.
        :param link: link to remove and blacklist
        """
        self._dead_links[link] = None
        if len(self._dead_links) > DEAD_LINKS_MAX:
            del self._dead_links[next(iter(self._dead_links))]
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
            shown = redact_url(random_link)
            try:
                log.info("page.visit", "Visiting %s", shown, url=shown, depth=depth)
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

            except (requests.exceptions.RequestException, LocationParseError, ValueError) as error:
                # ValueError covers malformed URLs (e.g. bad IPv6 literals) that
                # urllib raises before requests can wrap them in RequestException
                log.debug(
                    "page.failed",
                    "Exception on URL: %s, removing from list and trying again!",
                    shown,
                    url=shown,
                    **_failure_fields(error),
                )
                self._remove_and_blacklist(random_link)
                # pace failures so a page full of dead or refused links can
                # never cause a burst of rapid-fire attempts
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            depth += 1

        if self._links:
            log.debug("crawl.max_depth_reached", "Reached the maximum depth, moving to the next root URL", depth=depth)
        else:
            log.debug("crawl.dead_end", "Hit a dead end, moving to the next root URL", depth=depth)

    def load_config_file(self, file_path: str) -> None:
        """
        Loads and decodes a JSON config file, validates it, and sets the
        config of the crawler instance to the loaded one. The file is read
        as UTF-8 (the encoding of JSON, with or without a byte order mark)
        whatever the locale of the machine is.
        :param file_path: path of the config file
        :return:
        """
        with open(file_path, encoding="utf-8-sig") as config_file:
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
        validate_config(config, allow_non_public_destinations=self._allow_non_public_destinations)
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
        validate_config(candidate, allow_non_public_destinations=self._allow_non_public_destinations)
        self._config[option] = candidate[option]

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
                    log.debug("rate_limit.roots_cooling_down", "All root URLs are in a rate-limit cooldown, waiting")
                    self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)
                    continue
                url = random.choice(available)
            try:
                response = self._request(url)
                body = self._get_response_text(response)
                # resolve relative links against the final URL after redirects
                self._links = self._extract_urls(body, response.url or url)
                log.debug(
                    "root.links_found",
                    "found %d links",
                    len(self._links),
                    url=redact_url(response.url or url),
                    links=len(self._links),
                )
                self._browse_from_links()
                if not self._links:
                    # the root led to a dead end: pace the retry so a
                    # link-less root is not hammered in a tight loop
                    self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except self.CrawlerTimedOut:
                break

            except BlockedRequestError as refusal:
                # a policy refusal is not a connection problem: say which
                # policy refused what (the message carries redacted URLs only)
                log.warning(
                    "root.refused",
                    "Root URL refused: %s",
                    printable(str(refusal)),
                    url=redact_url(url),
                    **_failure_fields(refusal),
                )
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except requests.exceptions.RequestException as error:
                shown = redact_url(url)
                log.warning(
                    "root.failed", "Error connecting to root url: %s", shown, url=shown, **_failure_fields(error)
                )
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except MemoryError as error:
                shown = redact_url(url)
                log.warning(
                    "root.failed",
                    "Error: content at url: %s is exhausting the memory",
                    shown,
                    url=shown,
                    **_failure_fields(error),
                )
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except (LocationParseError, ValueError) as error:
                shown = redact_url(url)
                log.warning(
                    "root.failed",
                    "Error encountered during parsing of: %s",
                    shown,
                    url=shown,
                    **_failure_fields(error),
                )
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

        log.info("crawl.timeout", "Timeout has exceeded, exiting", timeout_seconds=self._config["timeout"])
