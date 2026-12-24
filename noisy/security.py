"""Security policy primitives: public-address enforcement, URL structure
checks, and log redaction.

Everything here is stateless. The address checks run at three layers — link
filtering, a DNS pre-flight per request, and a connect-time peer check wired
into the transport (see http_client) — so a prohibited destination is refused
even when DNS answers change between checks (DNS rebinding).
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from urllib.parse import ParseResult, quote, urlparse

import requests

from noisy.constants import ALLOWED_SCHEMES
from noisy.exceptions import BlockedRequestError


def is_ip_literal(host: str) -> bool:
    """Tells whether a hostname is an IPv4/IPv6 address literal."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def is_public_address(address_text: str) -> bool:
    """
    Tells whether an IP address is a public (globally routable) unicast
    address. Loopback, private, link-local, carrier-grade NAT, multicast,
    reserved, unspecified and otherwise non-global addresses all fail, as do
    IPv6 addresses that embed a non-public IPv4 address (IPv4-mapped, 6to4
    and Teredo forms).
    :param address_text: the address to check; an IPv6 zone suffix ("%eth0")
                         is ignored
    :return: True only for a public unicast address
    """
    try:
        address = ipaddress.ip_address(address_text.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return is_public_address(str(address.ipv4_mapped))
        if address.sixtofour is not None and not is_public_address(str(address.sixtofour)):
            return False
        if address.teredo is not None and not is_public_address(str(address.teredo[1])):
            return False
    return address.is_global and not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def is_reserved_loopback_name(host: str) -> bool:
    """RFC 6761 reserves "localhost" (and its subdomains) for loopback, so
    these names can be refused without a DNS lookup."""
    host = host.lower().rstrip(".")
    return host == "localhost" or host.endswith(".localhost")


def ensure_socket_is_public(sock: socket.socket) -> socket.socket:
    """
    Validates the peer address of a just-connected socket and returns the
    socket; closes it and raises BlockedRequestError otherwise. This runs
    before any TLS handshake or HTTP bytes are sent, so a DNS answer that
    changes between validation and connection (DNS rebinding) is still caught.
    """
    try:
        peer = sock.getpeername()
    except OSError:
        sock.close()
        raise BlockedRequestError("blocked: could not determine the connection's peer address") from None
    address = str(peer[0]) if isinstance(peer, tuple) and peer else ""
    if not is_public_address(address):
        sock.close()
        raise BlockedRequestError(f"blocked connection to non-public address {address or '<unknown>'}")
    return sock


def refuse_non_public_target_before_connect(host: str, port: int | None) -> None:
    """
    Pre-connect checks, so a prohibited destination is refused before any
    TCP packet is sent: IP literals and reserved loopback names are decided
    directly, and hostnames have every DNS answer validated immediately
    before the connection is attempted. A resolver whose answer changes
    between this check and the connection itself is still caught by the
    post-connect peer check, which closes the socket before any TLS
    handshake or HTTP bytes.
    """
    bare = str(host).strip("[]")
    if is_reserved_loopback_name(bare):
        raise BlockedRequestError(f"blocked connection to reserved loopback name {bare}")
    if is_ip_literal(bare):
        if not is_public_address(bare):
            raise BlockedRequestError(f"blocked connection to non-public address {bare}")
        return
    try:
        address_infos = socket.getaddrinfo(bare, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return  # let the transport surface the DNS failure on its own attempt
    for info in address_infos:
        address = str(info[4][0])
        if not is_public_address(address):
            raise BlockedRequestError(f"blocked: {bare} resolves to the non-public address {address}")


def ensure_public_destination(host: str, port: int) -> None:
    """
    Refuses hosts that are, or resolve to, a non-public address. For a
    hostname every DNS answer is checked; this is advisory (a later
    answer could differ), and the connect-time socket check in
    ensure_socket_is_public is what actually prevents DNS rebinding.
    :param host: hostname or IP literal (no brackets)
    :param port: the port that would be connected to
    :raises BlockedRequestError: when a non-public address is involved
    """
    if is_ip_literal(host):
        if not is_public_address(host):
            raise BlockedRequestError(f"blocked connection to non-public address {host}")
        return
    if is_reserved_loopback_name(host):
        raise BlockedRequestError(f"blocked connection to reserved loopback name {host}")
    try:
        address_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise requests.exceptions.ConnectionError(f"DNS resolution failed for {host}") from error
    if not address_infos:
        raise requests.exceptions.ConnectionError(f"DNS resolution returned no addresses for {host}")
    for info in address_infos:
        address = str(info[4][0])
        if not is_public_address(address):
            raise BlockedRequestError(f"blocked: {host} resolves to the non-public address {address}")


def parse_checked_url(url: str) -> ParseResult:
    """
    Parses a URL and enforces its structure: only http/https schemes, a
    usable hostname, a sane port and no embedded credentials.
    :param url: the URL to check
    :return: the parse result
    :raises ValueError: with the reason the URL is unacceptable
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        parsed.port  # noqa: B018 - accessing the property validates the port
    except ValueError as error:
        raise ValueError("the URL is malformed") from error
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise ValueError(f"only http and https URLs are allowed, got scheme {parsed.scheme or '<none>'!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs with embedded credentials are not allowed")
    if not host or any(char.isspace() for char in host):
        raise ValueError("the URL has no usable hostname")
    return parsed


def printable(text: str) -> str:
    """
    Returns text that is safe to write to a log or a terminal: every
    non-printable character (control characters such as ESC, CR and LF,
    bidirectional overrides, lone surrogates, ...) is percent-encoded, so
    text taken from a web page can neither forge log lines nor drive the
    terminal with escape sequences. Printable text is returned unchanged.
    """
    if text.isprintable():
        return text
    return "".join(char if char.isprintable() else quote(char, safe="", errors="replace") for char in text)


def redact_url(url: str) -> str:
    """
    Returns a form of the URL that is safe to log: credentials, the query
    string and the fragment are dropped, since they may carry tokens or
    session identifiers, and non-printable characters are percent-encoded
    (see printable), since the URL may come from a hostile page.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "<unparsable URL>"
    if not parsed.scheme or not host:
        return "<unparsable URL>"
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    suffix = "?<redacted>" if parsed.query else ""
    return printable(f"{parsed.scheme}://{netloc}{parsed.path}{suffix}")


class RedactQueryLogFilter(logging.Filter):
    """Redacts query strings in log records of the HTTP transport library,
    whose DEBUG request lines would otherwise echo tokens or session
    identifiers from visited URLs."""

    _QUERY = re.compile(r"\?\S+")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # never break logging over a malformed record
            return True
        redacted = self._QUERY.sub("?<redacted>", message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


TRANSPORT_LOGGER_NAMES = (
    "urllib3",
    "urllib3.connection",
    "urllib3.connectionpool",
    "urllib3.poolmanager",
    "urllib3.util.retry",
)


def install_transport_log_redaction() -> None:
    """Attaches the query-redaction filter to the transport library's
    loggers. Logger filters do not apply to child loggers, so each known
    urllib3 logger gets its own; installing twice adds nothing."""
    for name in TRANSPORT_LOGGER_NAMES:
        logger = logging.getLogger(name)
        if not any(isinstance(existing, RedactQueryLogFilter) for existing in logger.filters):
            logger.addFilter(RedactQueryLogFilter())
