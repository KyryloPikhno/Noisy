"""Configuration validation and normalization.

The configuration stays a plain dict (its JSON shape is part of the public
interface); this module only checks and normalizes it.
"""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from noisy.security import (
    is_ip_literal,
    is_public_address,
    is_reserved_loopback_name,
    parse_checked_url,
    redact_url,
)

REQUIRED_CONFIG_KEYS = ("root_urls", "user_agents", "max_depth", "min_sleep", "max_sleep", "timeout")
KNOWN_CONFIG_KEYS = frozenset((*REQUIRED_CONFIG_KEYS, "blacklisted_urls", "allowed_domains"))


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
