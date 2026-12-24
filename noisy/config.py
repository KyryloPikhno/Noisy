"""Configuration validation and normalization.

The configuration stays a plain dict (its JSON shape is part of the public
interface); this module only checks and normalizes it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, NoReturn

from noisy.constants import MAX_SLEEP_SECONDS
from noisy.logs import get_logger
from noisy.security import (
    is_ip_literal,
    is_public_address,
    is_reserved_loopback_name,
    parse_checked_url,
    redact_url,
)

log = get_logger(__name__)

REQUIRED_CONFIG_KEYS = ("root_urls", "user_agents", "max_depth", "min_sleep", "max_sleep", "timeout")
KNOWN_CONFIG_KEYS = frozenset((*REQUIRED_CONFIG_KEYS, "blacklisted_urls", "allowed_domains"))

# the scheme and authority of an absolute URL: its case-insensitive part
_URL_ORIGIN = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^/?#]*")


def host_matches_domains(host: str, domains: list[str] | None) -> bool:
    """
    Checks a hostname against an optional domain allowlist. An empty or
    missing allowlist allows every host; otherwise the host must equal an
    allowed domain or be a subdomain of one (matching on label boundaries,
    so "evil-example.com" never matches "example.com").
    """
    if not domains:
        return True
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def url_matches_blacklist(url: str, patterns: Iterable[str]) -> bool:
    """
    Checks a URL against the "blacklisted_urls" patterns. A pattern matches
    when it occurs anywhere in the URL (plain substring matching, the
    long-standing behavior: "bit.ly" also matches "rabbit.ly"). The URL is
    tried as written and with its scheme and host in lowercase, because
    those are case-insensitive: "https://BIT.LY/x" is the same destination
    as "https://bit.ly/x". Paths and queries stay case-sensitive.
    """
    origin = _URL_ORIGIN.match(url)
    lowered = url if origin is None else origin.group(0).lower() + url[origin.end() :]
    forms = {url, lowered}  # a single form when the URL is already in lowercase
    return any(pattern in form for pattern in patterns for form in forms)


def is_sendable_header_value(value: str) -> bool:
    """
    Tells whether a string can be sent as an HTTP header value by the HTTP
    stack: no line breaks (header injection), no leading whitespace, and
    only characters the wire encoding (ISO-8859-1) can represent.
    """
    if value[:1].isspace() or "\r" in value or "\n" in value:
        return False
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def validate_config(config: dict[str, Any], *, allow_non_public_destinations: bool = False) -> None:
    """
    Checks configuration fields, types, ranges and required values, and
    raises ValueError with an actionable message on the first problem.
    Unknown keys are kept but reported with a warning. Missing optional
    fields are filled in on the dict in place ("blacklisted_urls" defaults
    to an empty list) and "allowed_domains" entries are normalized to
    lowercase.
    :param allow_non_public_destinations: accept root URLs that point at
        non-public addresses (the crawler's test-only escape hatch)
    """

    def fail(message: str) -> NoReturn:
        raise ValueError(f"configuration error: {message}")

    if not isinstance(config, dict):
        fail("the configuration must be a JSON object")
    for key in REQUIRED_CONFIG_KEYS:
        if key not in config:
            fail(f'"{key}" is required')
    unknown_keys = sorted(set(config) - KNOWN_CONFIG_KEYS)
    if unknown_keys:
        log.warning(
            "config.unknown_keys",
            "Unknown configuration keys are ignored: %s",
            ", ".join(unknown_keys),
            keys=unknown_keys,
        )

    def check_string_list(key: str, values: Any, *, allow_empty: bool) -> None:
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            fail(f'"{key}" must be a list of strings')
        if not allow_empty and not values:
            fail(f'"{key}" must contain at least one entry')

    check_string_list("root_urls", config["root_urls"], allow_empty=False)
    check_string_list("user_agents", config["user_agents"], allow_empty=False)
    for index, agent in enumerate(config["user_agents"]):
        if not agent.strip():
            fail('"user_agents" entries must be non-empty strings')
        if not is_sendable_header_value(agent):
            # the entry itself is not echoed: it may contain control characters
            fail(
                f"user_agents[{index}] cannot be sent as an HTTP header: it must not start with whitespace "
                "or contain line breaks or characters outside ISO-8859-1"
            )
    check_string_list("blacklisted_urls", config.setdefault("blacklisted_urls", []), allow_empty=True)
    if "" in config["blacklisted_urls"]:
        # the empty string is a substring of every URL
        fail('"blacklisted_urls" entries must be non-empty strings: an empty entry would match every URL')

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

    def seconds(value: Any) -> float | None:
        """The value as a number of seconds, or None when the clock
        arithmetic cannot work with it: not a number (booleans included),
        negative, NaN, or an integer too large for a float."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            number = float(value)
        except OverflowError:
            return None
        # false for NaN, which compares false with everything
        return number if number >= 0 else None

    for key in ("min_sleep", "max_sleep"):
        value = config[key]
        number = seconds(value)
        if number is None or number > MAX_SLEEP_SECONDS:
            fail(
                f'"{key}" must be a finite number of seconds between 0 and {MAX_SLEEP_SECONDS} (one year), '
                f"got {value!r}"
            )
    if config["min_sleep"] > config["max_sleep"]:
        fail(f'"min_sleep" ({config["min_sleep"]!r}) must not exceed "max_sleep" ({config["max_sleep"]!r})')

    max_depth = config["max_depth"]
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        fail(f'"max_depth" must be an integer >= 1, got {max_depth!r}')

    timeout = config["timeout"]
    # an infinite timeout is harmless: it means the same as false
    if timeout is not False and seconds(timeout) is None:
        fail(f'"timeout" must be false or a number of seconds >= 0, got {timeout!r}')

    for index, url in enumerate(config["root_urls"]):
        try:
            parsed = parse_checked_url(url)
        except ValueError as error:
            fail(f"root_urls[{index}] ({redact_url(url)}): {error}")
        host = parsed.hostname or ""
        if not host_matches_domains(host, config.get("allowed_domains")):
            fail(f'root_urls[{index}] ({redact_url(url)}) does not match "allowed_domains"')
        if not allow_non_public_destinations and (
            is_reserved_loopback_name(host) or (is_ip_literal(host) and not is_public_address(host))
        ):
            fail(f"root_urls[{index}] ({redact_url(url)}) points at a non-public address, which is blocked by default")
