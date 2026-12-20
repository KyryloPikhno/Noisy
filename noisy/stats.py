"""Crawl statistics: the counters and their --stats rendering."""

from __future__ import annotations

import dataclasses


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


def format_stats(stats: CrawlStats, elapsed: float) -> str:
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
