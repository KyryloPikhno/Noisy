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
    (see printable), since the URL may come from a hostile page. A URL
    quoted in the path, as the links of web archives and redirectors do
    (".../web/2020/https://user:secret@example.com/"), loses its
    credentials too.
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
    path = _URL_REMAINDER.sub(_redact_url_remainder, parsed.path)
    suffix = "?<redacted>" if parsed.query else ""
    return printable(f"{parsed.scheme}://{netloc}{path}{suffix}")


REDACTED = "<redacted>"

# Punctuation that closes a sentence or a quotation rather than belonging to
# the URL or query string in front of it. "]" is left out: it closes an IPv6
# literal far more often than a remark in brackets.
_TRAILING_PUNCTUATION = ".,:;!)}'\""
# Everything between "://" and the next whitespace: the rest of a URL that is
# quoted somewhere in running text.
_URL_REMAINDER = re.compile(r"://\S+")
# What is left of a well-formed authority once its credentials are gone: a
# host name or a bracketed IPv6 literal, and possibly a numeric port.
_HOST_AND_PORT = re.compile(r"(?:\[[^\[\]]*\]|[^:\[\]]*)(?::[0-9]*)?")
# A query string wherever it shows up, absolute URL or not: the HTTP stack
# logs request lines such as "GET /page?token=... HTTP/1.1".
_QUERY_STRING = re.compile(r"\?\S+")
# Names whose value is a secret by convention. They are matched anywhere in
# a longer name ("access_token", "client_secret", "csrftoken", "password2").
_SECRET_NAMES = (
    r"pass(?:word|wd|phrase|code)|pwd|secret(?:[_-]?key)?|token|api[_-]?key|access[_-]?key|private[_-]?key"
    r"|session[_-]?id|signature|credentials?"
)
_SECRET_HEADERS = r"(?:proxy-)?authorization|(?:set-)?cookies?"
# What may follow such a name before the separator: the rest of a longer name
# ("password_confirmation"). Bounded, so that a long run of word characters
# costs the same at every position it is tried from.
_NAME_SUFFIX = r"[\w-]{0,32}"
# A value in quotes, as text or as a bytes literal, with escaped quotes in it.
_QUOTED_VALUE = r"""[bB]?"(?:[^"\\]|\\.)*"|[bB]?'(?:[^'\\]|\\.)*'"""
# name=value and name: value pairs, also as they appear in a dict or in JSON
# ('token': 'abc'). A value in quotes is taken whole, a bare one up to the
# next whitespace or separator.
_SECRET_ASSIGNMENT = re.compile(
    rf"""((?:{_SECRET_NAMES}){_NAME_SUFFIX}["']?\s*[:=]\s*)({_QUOTED_VALUE}|["']?[^\s,;&"']+)""", re.IGNORECASE
)
# Credential-bearing HTTP headers: a bare value runs to the end of its line,
# since it is made of several words ("Bearer abc", "a=1; b=2").
_SECRET_HEADER = re.compile(rf"""((?:{_SECRET_HEADERS})["']?\s*[:=]\s*)({_QUOTED_VALUE}|[^\r\n]+)""", re.IGNORECASE)
# The same names as the first half of a pair, which is how lists of headers
# and of form fields are printed: ('Authorization', 'Basic ...').
_SECRET_PAIR = re.compile(
    rf"""((?:{_SECRET_NAMES}|{_SECRET_HEADERS}){_NAME_SUFFIX}["']\s*,\s*)({_QUOTED_VALUE})""", re.IGNORECASE
)
_BEARER_TOKEN = re.compile(r"\b(bearer\s+)[a-z0-9._~+/-]{8,}=*", re.IGNORECASE)
_SENSITIVE_NAME = re.compile(rf"{_SECRET_NAMES}|{_SECRET_HEADERS}", re.IGNORECASE)


def _redact_url_remainder(match: re.Match[str]) -> str:
    """Redacts what follows "://" in a URL found in text, the way redact_url
    treats a whole URL: credentials and fragment dropped, query replaced."""
    remainder = match.group(0)[3:]
    url = remainder.rstrip(_TRAILING_PUNCTUATION)
    trailing = remainder[len(url) :]
    url, has_query, _query = url.partition("#")[0].partition("?")
    # A path may quote further URLs (".../web/2020/https://user:secret@host/"),
    # so every "://" starts an authority of its own.
    kept: list[str] = []
    for part in url.split("://"):
        authority, slash, path = part.partition("/")
        host = authority.rpartition("@")[2]
        if _HOST_AND_PORT.fullmatch(host) is None:
            # not an authority: most likely credentials with an unescaped
            # "/", "?" or "#" in them, which would otherwise be taken for the
            # path. Nothing from here on can be told apart from a secret.
            return f"://{'://'.join([*kept, REDACTED])}{trailing}"
        kept.append(f"{host}{slash}{path}")
    return f"://{'://'.join(kept)}{'?' + REDACTED if has_query else ''}{trailing}"


def _redact_query(match: re.Match[str]) -> str:
    query = match.group(0)
    secret = query.rstrip(_TRAILING_PUNCTUATION)
    if len(secret) < 2:
        return query  # a question mark followed by punctuation only: prose
    return f"?{REDACTED}{query[len(secret) :]}"


def _redact_value(match: re.Match[str]) -> str:
    """Replaces the value of a name/value pair. The quotes around a value
    are kept, so that whatever follows the pair reads the same afterwards
    (and redacting the result again changes nothing)."""
    name, value = match.groups()
    if value[:1] in ("b", "B") and value[1:2] in ('"', "'"):
        value = value[1:]  # a bytes literal: b'...'
    quote = value[0] if len(value) > 1 and value[0] in "\"'" and value[0] == value[-1] else ""
    return f"{name}{quote}{REDACTED}{quote}"


def redact_text(text: str) -> str:
    """
    Returns a form of free text that is safe to log, for text whose content
    is not under the application's control: a log message of a library, an
    exception, a traceback. What is removed:

    - from every URL, what redact_url removes: the credentials, the query
      string and the fragment, also from a URL quoted in the path of
      another (a URL whose authority makes no sense once the credentials
      are gone is removed altogether);
    - every other query string ("?..." up to the next whitespace), which is
      how the HTTP stack logs the path of a request;
    - the value of anything named like a secret (password, token, api_key,
      secret, signature, ...), written as name=value, as name: value or as
      a ('name', 'value') pair;
    - the value of the Authorization and Cookie headers, and bearer tokens.

    Redacting too much is accepted, redacting too little is not: a question
    mark in ordinary prose costs the word behind it. What cannot be done is
    to tell where a secret ends when nothing marks its end: a value that is
    not in quotes is taken up to the next whitespace, comma, semicolon or
    ampersand. Redacting a text again never brings anything back (it leaves
    the text as it is, or in odd cases removes some more), and the cost is
    linear in the length of the text, whatever it contains.
    """
    text = _URL_REMAINDER.sub(_redact_url_remainder, text)
    text = _QUERY_STRING.sub(_redact_query, text)
    text = _SECRET_HEADER.sub(_redact_value, text)
    text = _SECRET_PAIR.sub(_redact_value, text)
    text = _SECRET_ASSIGNMENT.sub(_redact_value, text)
    return _BEARER_TOKEN.sub(rf"\g<1>{REDACTED}", text)


def is_sensitive_name(name: str) -> bool:
    """Tells whether a name (of a structured log field, for example) is one
    whose value is a secret by convention: password, token, cookie, ..."""
    return _SENSITIVE_NAME.search(name) is not None


class RedactQueryLogFilter(logging.Filter):
    """Redacts the log records of the HTTP transport library at their
    source: its DEBUG request lines would otherwise echo tokens or session
    identifiers from visited URLs to every handler, including those of an
    application that uses the crawler as a library. The command line
    interface redacts once more at its own handlers (see noisy.logs), which
    covers every other logger as well."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # never break logging over a malformed record
            return True
        redacted = redact_text(message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


TRANSPORT_LOGGER_NAMES = (
    "urllib3",
    "urllib3.connection",
    "urllib3.connectionpool",
    "urllib3.poolmanager",
    "urllib3.response",
    "urllib3.util.retry",
)


def install_transport_log_redaction() -> None:
    """Attaches the redaction filter to the transport library's loggers.
    Logger filters do not apply to child loggers, so each known urllib3
    logger gets its own; installing twice adds nothing."""
    for name in TRANSPORT_LOGGER_NAMES:
        logger = logging.getLogger(name)
        if not any(isinstance(existing, RedactQueryLogFilter) for existing in logger.filters):
            logger.addFilter(RedactQueryLogFilter())
