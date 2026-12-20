"""Exception types raised by the crawler."""

from __future__ import annotations

import requests


class BlockedRequestError(requests.exceptions.ConnectionError):
    """Raised when a request is refused by a security policy (non-public
    destination, blacklisted or non-allowlisted URL, bad scheme, embedded
    credentials, or a robots.txt disallow rule)."""


class CrawlerTimedOut(Exception):
    """
    Raised when the specified timeout is exceeded
    """
