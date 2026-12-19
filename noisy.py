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
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from urllib3.exceptions import LocationParseError


class Crawler:
    def __init__(self) -> None:
        """
        Initializes the Crawl class
        """
        self._config: dict[str, Any] = {}
        self._links: list[str] = []
        self._start_time: datetime.datetime | None = None

    class CrawlerTimedOut(Exception):
        """
        Raised when the specified timeout is exceeded
        """

    def _request(self, url: str) -> requests.Response:
        """
        Sends a GET request using a random user agent
        :param url: the url to visit
        :return: the response Requests object
        """
        random_user_agent = random.choice(self._config["user_agents"])
        headers = {"user-agent": random_user_agent}

        return requests.get(url, headers=headers, timeout=5)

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

    def _browse_from_links(self, depth: int = 0) -> None:
        """
        Selects a random link out of the available link list and visits it.
        Blacklists any link that is not responsive or that contains no other links.
        Please note that this function is recursive and will keep calling itself until
        a dead end has reached or when we ran out of links
        :param depth: our current link depth
        """
        is_depth_reached = depth >= self._config["max_depth"]
        if not self._links or is_depth_reached:
            logging.debug("Hit a dead end, moving to the next root URL")
            # escape from the recursion, we don't have links to continue or we have reached the max depth
            return

        if self._is_timeout_reached():
            raise self.CrawlerTimedOut

        random_link = random.choice(self._links)
        try:
            logging.info("Visiting %s", random_link)
            sub_page = self._get_response_text(self._request(random_link))
            sub_links = self._extract_urls(sub_page, random_link)

            # sleep for a random amount of time
            time.sleep(random.randrange(self._config["min_sleep"], self._config["max_sleep"]))

            # make sure we have more than 1 link to pick from
            if len(sub_links) > 1:
                # extract links from the new page
                self._links = self._extract_urls(sub_page, random_link)
            else:
                # else retry with current link list
                # remove the dead-end link from our list
                self._remove_and_blacklist(random_link)

        except requests.exceptions.RequestException:
            logging.debug("Exception on URL: %s, removing from list and trying again!", random_link)
            self._remove_and_blacklist(random_link)

        self._browse_from_links(depth + 1)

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

    def _is_timeout_reached(self) -> bool:
        """
        Determines whether the specified timeout has reached, if no timeout
        is specified then return false
        :return: boolean indicating whether the timeout has reached
        """
        is_timeout_set = self._config["timeout"] is not False  # False is set when no timeout is desired
        if not is_timeout_set:
            return False

        end_time = self._start_time + datetime.timedelta(seconds=self._config["timeout"])
        return datetime.datetime.now() >= end_time

    def crawl(self) -> None:
        """
        Collects links from our root urls, stores them and then calls
        `_browse_from_links` to browse them
        """
        self._start_time = datetime.datetime.now()

        while True:
            url = random.choice(self._config["root_urls"])
            try:
                body = self._get_response_text(self._request(url))
                self._links = self._extract_urls(body, url)
                logging.debug("found %d links", len(self._links))
                self._browse_from_links()

            except requests.exceptions.RequestException:
                logging.warning("Error connecting to root url: %s", url)

            except MemoryError:
                logging.warning("Error: content at url: %s is exhausting the memory", url)

            except LocationParseError:
                logging.warning("Error encountered during parsing of: %s", url)

            except self.CrawlerTimedOut:
                logging.info("Timeout has exceeded, exiting")
                return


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

    crawler.crawl()


if __name__ == "__main__":
    main()
