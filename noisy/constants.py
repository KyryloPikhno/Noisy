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
# Pause and cooldown applied to an HTTP 429 answer whose Retry-After header
# is missing or unusable (not a number, NaN, negative, an invalid date).
RATE_LIMIT_DEFAULT_BACKOFF = 1.0  # seconds
# Default ports per scheme, so an origin is the same whether the URL spells
# its default port out or leaves it implicit.
DEFAULT_SCHEME_PORTS = {"http": 80, "https": 443}
# Shortest pause after a failed or dead-end root URL, so zero sleep settings
# cannot turn a failing root into a tight retry loop.
MIN_FAILURE_PAUSE = 1.0  # seconds
# Largest accepted "min_sleep"/"max_sleep": far beyond any sensible setting,
# and below what the platform can sleep for at all (much larger numbers
# overflow inside time.sleep and would crash the crawl at its first pause).
MAX_SLEEP_SECONDS = 365 * 24 * 60 * 60  # one year
# Per-request network timeout (connect and read), in seconds.
REQUEST_TIMEOUT = 5
# Redirects are followed manually so every hop can be validated; a chain
# longer than this is abandoned.
MAX_REDIRECTS = 5
# Longest link that is followed. A link can be as long as the page it sits
# on; servers refuse request lines beyond a few kilobytes anyway, and without
# a limit a hostile page could make the crawler send, log and remember
# megabytes per link.
MAX_URL_LENGTH = 8192  # characters
# Upper bound on the number of links remembered as dead (unresponsive,
# refused or leading nowhere) so they are not picked again; the oldest are
# forgotten first, which keeps a long run's memory and filtering cost flat.
DEAD_LINKS_MAX = 10_000
# Upper bound on the number of per-host robots.txt verdicts kept in memory.
ROBOTS_CACHE_MAX = 512
# How long a cached robots.txt verdict stays valid; RFC 9309 allows caching
# for up to 24 hours.
ROBOTS_CACHE_TTL = 24 * 60 * 60  # seconds
STREAM_CHUNK_SIZE = 64 * 1024
# --log-file rotation: the file is rotated before it grows past this size,
# and this many rotated files are kept (the oldest is deleted), so a log
# never takes much more than (LOG_FILE_BACKUP_COUNT + 1) * LOG_FILE_MAX_BYTES
# of disk space.
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB
LOG_FILE_BACKUP_COUNT = 5

ALLOWED_SCHEMES = ("http", "https")

# Exit codes of the command line interface (documented in --help):
# argparse itself exits with EXIT_USAGE on command-line usage errors.
EXIT_SUCCESS = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
