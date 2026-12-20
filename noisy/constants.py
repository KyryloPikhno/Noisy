"""Tunable limits, defaults and CLI exit codes shared across the package."""

from __future__ import annotations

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
COOLDOWN_MAX_ENTRIES = 256
# Default ports per scheme, so an origin is the same whether the URL spells
# its default port out or leaves it implicit.
DEFAULT_SCHEME_PORTS = {"http": 80, "https": 443}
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
STREAM_CHUNK_SIZE = 64 * 1024

ALLOWED_SCHEMES = ("http", "https")

# Exit codes of the command line interface (documented in --help):
# argparse itself exits with EXIT_USAGE on command-line usage errors.
EXIT_SUCCESS = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
