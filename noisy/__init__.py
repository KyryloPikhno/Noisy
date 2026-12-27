"""Noisy: a simple random HTTP/DNS traffic noise generator.

Copyright (C) 2026 Kyrylo Pikhno (https://github.com/KyryloPikhno/Noisy).
Inspired by the original noisy by Itay Hury (https://github.com/1tayH/noisy).
Licensed under the GNU GPLv3 License, see the LICENSE file for details.

This package re-exports the public API; the implementation lives in the
submodules (crawler, security, http_client, robots, config, logs, stats, cli).
"""

from __future__ import annotations

from noisy.cli import main
from noisy.constants import (
    EXIT_ERROR,
    EXIT_SUCCESS,
    EXIT_USAGE,
    MAX_REDIRECTS,
    MAX_RESPONSE_SIZE,
    MIN_FAILURE_PAUSE,
    RATE_LIMIT_BACKOFF_CAP,
    RATE_LIMIT_COOLDOWN_CAP,
    REQUEST_TIMEOUT,
    ROBOTS_CACHE_MAX,
    ROBOTS_CACHE_TTL,
)
from noisy.crawler import Crawler
from noisy.exceptions import BlockedRequestError
from noisy.stats import CrawlStats

__all__ = [
    "EXIT_ERROR",
    "EXIT_SUCCESS",
    "EXIT_USAGE",
    "MAX_REDIRECTS",
    "MAX_RESPONSE_SIZE",
    "MIN_FAILURE_PAUSE",
    "RATE_LIMIT_BACKOFF_CAP",
    "RATE_LIMIT_COOLDOWN_CAP",
    "REQUEST_TIMEOUT",
    "ROBOTS_CACHE_MAX",
    "ROBOTS_CACHE_TTL",
    "BlockedRequestError",
    "CrawlStats",
    "Crawler",
    "main",
]
