"""Noisy: a simple random HTTP/DNS traffic noise generator.

Created by Itay Hury (https://github.com/1tayH/noisy).
Licensed under the GNU GPLv3 License, see the LICENSE file for details.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import random
import re
import signal
import time
from email.utils import parsedate_to_datetime
from types import FrameType
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from urllib3.exceptions import LocationParseError

# Hard cap on how much of a response body is read, so a single huge page
# cannot exhaust memory (upstream issue #13).
MAX_RESPONSE_SIZE = 5 * 1024 * 1024  # 5 MiB
# Longest pause honored for an HTTP 429 Retry-After header.
RATE_LIMIT_BACKOFF_CAP = 10.0  # seconds
# Shortest pause after a failed or dead-end root URL, so zero sleep settings
# cannot turn a failing root into a tight retry loop.
MIN_FAILURE_PAUSE = 1.0  # seconds
_STREAM_CHUNK_SIZE = 64 * 1024


class Crawler:
    def __init__(self) -> None:
        """
        Initializes the Crawl class
        """
        self._config: dict[str, Any] = {}
        self._links: list[str] = []
        self._start_time: float | None = None

    class CrawlerTimedOut(Exception):
        """
        Raised when the specified timeout is exceeded
        """

    def _request(self, url: str) -> requests.Response:
        """
        Sends a GET request using a random user agent. The body is streamed and
        truncated at MAX_RESPONSE_SIZE; HTTP error statuses raise, and a 429
        answer is honored with a bounded Retry-After pause before raising.
        :param url: the url to visit
        :return: the response Requests object, with its (possibly truncated)
                 body already read and the connection released
        """
        random_user_agent = random.choice(self._config["user_agents"])
        headers = {"user-agent": random_user_agent}

        response = requests.get(url, headers=headers, timeout=5, stream=True)
        try:
            if response.status_code == 429:
                self._backoff_on_rate_limit(response)
            response.raise_for_status()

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
                    logging.debug("Response from %s exceeds %d bytes, truncating", url, MAX_RESPONSE_SIZE)
                    break
            # inject the capped body so .content/.text keep working as usual;
            # requests offers no public way to attach an already-read body
            response._content = b"".join(chunks)[:MAX_RESPONSE_SIZE]
        finally:
            response.close()

        return response

    def _backoff_on_rate_limit(self, response: requests.Response) -> None:
        """
        Honors an HTTP 429 by sleeping for the Retry-After duration, bounded
        by RATE_LIMIT_BACKOFF_CAP and by the time left before the global
        timeout, so a hostile header can never stall the crawler.
        :param response: the 429 response
        """
        retry_after = response.headers.get("Retry-After", "")
        try:
            delay = float(retry_after)
        except ValueError:
            try:
                # Retry-After may also be an HTTP-date (RFC 9110)
                retry_at = parsedate_to_datetime(retry_after)
                delay = (retry_at - datetime.datetime.now(datetime.UTC)).total_seconds()
            except (ValueError, TypeError):
                # missing or unparsable header
                delay = 1.0
        delay = max(0.0, min(delay, RATE_LIMIT_BACKOFF_CAP))
        remaining = self._remaining_time()
        if remaining is not None:
            delay = min(delay, max(remaining, 0.0))
        logging.info("Rate limited (429) on %s, backing off for %.1fs", response.url, delay)
        time.sleep(delay)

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
        Check if a url is a valid url.
        Used to filter out invalid values that were found in the "href" attribute,
        for example "javascript:void(0)"
        taken from https://stackoverflow.com/questions/7160737
        :param url: url to be checked
        :return: boolean indicating whether the URL is valid or not
        """
        regex = re.compile(
            r"^(?:http|ftp)s?://"  # http:// or https://
            r"(?:(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+(?:[A-Z]{2,6}\.?|[A-Z0-9-]{2,}\.?)|"  # domain...
            r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})"  # ...or ip
            r"(?::\d+)?"  # optional port
            r"(?:/?|[/?]\S+)$",
            re.IGNORECASE,
        )
        return re.match(regex, url) is not None

    def _is_blacklisted(self, url: str) -> bool:
        """
        Checks is a URL is blacklisted
        :param url: full URL
        :return: boolean indicating whether a URL is blacklisted or not
        """
        return any(blacklisted_url in url for blacklisted_url in self._config["blacklisted_urls"])

    def _should_accept_url(self, url: str | None) -> bool:
        """
        filters url if it is blacklisted or not valid, we put filtering logic here
        :param url: full url to be checked
        :return: boolean of whether or not the url should be accepted and potentially visited
        """
        return bool(url) and self._is_valid_url(url) and not self._is_blacklisted(url)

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
        the timeout expires. Blacklists any link that is not responsive or
        that contains no other links.
        :param depth: our current link depth
        """
        while self._links and depth < self._config["max_depth"]:
            if self._is_timeout_reached():
                raise self.CrawlerTimedOut

            random_link = random.choice(self._links)
            try:
                logging.info("Visiting %s", random_link)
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
                logging.debug("Exception on URL: %s, removing from list and trying again!", random_link)
                self._remove_and_blacklist(random_link)

            depth += 1

        logging.debug("Hit a dead end, moving to the next root URL")

    def load_config_file(self, file_path: str) -> None:
        """
        Loads and decodes a JSON config file, sets the config of the crawler instance
        to the loaded one
        :param file_path: path of the config file
        :return:
        """
        with open(file_path) as config_file:
            config = json.load(config_file)
            self.set_config(config)

    def set_config(self, config: dict[str, Any]) -> None:
        """
        Sets the config of the crawler instance to the provided dict
        :param config: dict of configuration options, for example:
        {
            "root_urls": [],
            "blacklisted_urls": [],
            "click_depth": 5
            ...
        }
        """
        self._config = config

    def set_option(self, option: str, value: Any) -> None:
        """
        Sets a specific key in the config dict
        :param option: the option key in the config, for example: "max_depth"
        :param value: value for the option
        """
        self._config[option] = value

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
        if not self._config["root_urls"]:
            raise ValueError('configuration error: "root_urls" must contain at least one URL')

        self._start_time = time.monotonic()

        while not self._is_timeout_reached():
            url = random.choice(self._config["root_urls"])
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
                logging.warning("Error connecting to root url: %s", url)
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except MemoryError:
                logging.warning("Error: content at url: %s is exhausting the memory", url)
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

            except (LocationParseError, ValueError):
                logging.warning("Error encountered during parsing of: %s", url)
                self._sleep_between_requests(minimum=MIN_FAILURE_PAUSE)

        logging.info("Timeout has exceeded, exiting")


def _handle_stop_signal(signum: int, frame: FrameType | None) -> None:
    """
    Converts SIGTERM into a KeyboardInterrupt so the crawler shuts down
    cleanly through the same path as Ctrl-C.
    """
    raise KeyboardInterrupt


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", metavar="LEVEL", type=str, help="logging level", default="info")
    parser.add_argument("--config", metavar="FILE", required=True, type=str, help="config file")
    parser.add_argument(
        "--timeout",
        metavar="SECONDS",
        required=False,
        type=int,
        help="for how long the crawler should be running, in seconds",
        default=False,
    )
    args = parser.parse_args()

    level = getattr(logging, args.log.upper())
    logging.basicConfig(level=level)

    crawler = Crawler()
    crawler.load_config_file(args.config)

    if args.timeout:
        crawler.set_option("timeout", args.timeout)

    signal.signal(signal.SIGTERM, _handle_stop_signal)
    try:
        crawler.crawl()
    except KeyboardInterrupt:
        logging.info("Interrupted, shutting down")
    except ValueError as error:
        logging.error("%s", error)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
