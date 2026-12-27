# Security Model

Noisy fetches pages it does not control and follows links it finds in them,
which makes it an easy target for server-side request forgery (SSRF): a
malicious or compromised page could try to steer the crawler at internal
services (routers, cloud metadata endpoints, databases) that are reachable
from the machine running Noisy but not from the internet. The protections
below exist to keep Noisy's traffic on the public web.

## Protections

### Only http and https

Every URL — root URLs from the configuration, links extracted from pages, and
each individual redirect hop — must use the `http` or `https` scheme. `ftp:`,
`file:`, `javascript:`, `data:` and everything else is refused.

### Public destinations only

By default Noisy refuses to talk to any address that is not a public
(globally routable) unicast address. Blocked: loopback, RFC 1918 private
ranges, link-local (including the cloud metadata address `169.254.169.254`),
carrier-grade NAT (`100.64.0.0/10`), multicast, reserved, unspecified and
documentation ranges, their IPv6 equivalents (loopback, link-local, unique
local, multicast), and IPv6 addresses that embed a non-public IPv4 address
(IPv4-mapped, 6to4 and Teredo forms).

The policy is enforced at three layers:

1. **Filtering**: links whose host is a non-public IP literal or a reserved
   loopback name (`localhost` and its subdomains, RFC 6761) are dropped when
   they are extracted from a page; root URLs pointing at them are rejected
   when the configuration is loaded.
2. **DNS pre-flight**: before a request, hostnames are resolved and *every*
   returned address must be public.
3. **Connect-time checks**: the HTTP transport itself refuses prohibited
   destinations *before any TCP packet is sent* wherever that is possible —
   non-public IP literals and loopback names are decided directly, and for
   hostnames every DNS answer is validated immediately before the
   connection is attempted. As a final backstop, the actual peer address of
   every socket is validated right after `connect()`, before any TLS
   handshake or HTTP bytes — whatever hostname or DNS answer led to that
   connection. This is what defeats **DNS rebinding**: a resolver that
   answers with a public address during validation and a private one for
   the connection itself only ever causes a TCP connection that is closed
   again before a single application byte is sent.

### Redirect validation

Redirects are followed manually (never by the HTTP library), each hop is
re-validated against every policy above plus the blacklist, the allowlist and
robots.txt, and a chain longer than 5 hops is abandoned.

### No embedded credentials

URLs containing userinfo (`http://user:password@host/`) are rejected
everywhere — configuration, extracted links and redirect targets — and error
messages and logs never echo the credential part.

### Optional domain allowlist

The `allowed_domains` configuration key (a list of bare hostnames) restricts
crawling to those domains and their subdomains. Matching is on label
boundaries: `evil-example.com` and `example.com.evil.net` do **not** match
`example.com`. When set, every root URL must match it.

### Blacklist

`blacklisted_urls` entries are plain substrings: a URL is refused when an
entry occurs anywhere in it. Scheme and host are compared
case-insensitively, since they are case-insensitive (`https://BIT.LY/x` is
refused by `bit.ly`); paths and query strings are compared as written. The
blacklist applies to root URLs, extracted links and every redirect target.
An empty entry is rejected when the configuration is loaded, because it
would match every URL.

The blacklist is an operator convenience, not a security boundary; see the
known limitations below.

Links the crawler gives up on at run time (unresponsive, refused, dead ends)
are a separate, bounded memory of exact URLs. They are never added to
`blacklisted_urls`, so a dead link cannot disable other URLs that merely
contain it.

### robots.txt

Noisy honors `robots.txt` (as user-agent `*`) for every request. The rules
are fetched through the same guarded transport, cached per host (bounded
cache), and interpreted conservatively: a missing file (4xx) allows
everything, while an unreachable host, a server error (5xx) or a rate-limit
answer (429) disallows the attempted request. Failure verdicts are not
cached, so a transient outage never disallows a host for the rest of the run;
successfully fetched rules (and missing-file verdicts) are cached per host
for at most 24 hours, the RFC 9309 cache cap, so long runs pick up
robots.txt changes.

The `robots.txt` lookup itself is subject to every policy on this page
except the blacklist: an entry such as `.txt` would otherwise turn every
lookup into a failure and thereby disallow every page of every host. This
does not let a blacklisted host be contacted — the lookup is only made for a
host one of whose pages has already passed the blacklist — and a redirect of
the lookup is checked against the blacklist like any other URL.

### Conservative request behavior

Crawling is strictly sequential (one request at a time), paced by the
configured sleeps. Every failure — a failed root, a dead or refused link —
pauses at least one second before the next attempt, so bursts of rapid-fire
requests cannot happen even when a page is full of broken links. HTTP 429
`Retry-After` is honored for root URLs and discovered links alike: the
in-place pause is bounded (10 seconds), a rate-limited link is not retried,
and a rate-limited origin is left alone — root URLs, discovered links and
redirects alike — for the full `Retry-After` duration (capped at 1 hour,
and only ever extended by further 429s, never shortened) without affecting
other origins. The header is untrusted input: a value that is not a number
or a valid date, `NaN`, or negative gets a default pause and cooldown of one
second (a server cannot turn its rate limit into "no pause"), an infinite or
oversized one is capped, and no value can crash the crawler.
Furthermore,
redirect chains are capped at 5 hops, robots.txt is fetched at most once per
host per 24 hours, response bodies are truncated at 5 MiB of decoded
content, and every request carries a 5-second network timeout. Pages are
parsed with the standard library's HTML parser in a single pass whose cost
is linear in the page size, including for deliberately malformed markup.
Links longer than 8192 characters are not followed, and the memory of links
that were given up on is bounded (10 000 entries, oldest forgotten first),
so a hostile site cannot grow the crawler's memory or its log lines without
limit.

### TLS

Certificate verification is always on. Noisy never disables it and offers no
option to do so.

### The environment is not trusted

`trust_env` is disabled: proxy environment variables
(`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`), `.netrc` credentials and CA-bundle
overrides (`REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE`) are ignored, so the
environment cannot silently reroute the traffic, attach stored credentials to
it, or substitute the trust store. A SOCKS proxy configured programmatically
is refused outright, because its connections cannot be address-checked.

### Log hygiene

Logged URLs are redacted: credentials, query strings and fragments (which may
carry tokens or session identifiers) never appear in the log output, and
error messages never echo credential-bearing configuration values. The HTTP
transport library's own DEBUG request lines are redacted too, through a
logging filter on the urllib3 loggers, so running with `--log debug` does not
leak query strings either. URLs come from pages Noisy does not control, so
non-printable characters in logged URLs and refusal messages (terminal
escape sequences, line breaks, bidirectional overrides) are percent-encoded:
a hostile link can neither forge log lines nor drive the terminal.

The command line adds a second layer that does not depend on who logs.
Everything written to stderr or to the `--log-file` passes through one
place, where it is redacted again as free text: the messages of every
logger (the HTTP stack, any other dependency, Python warnings), tracebacks
and structured fields. That layer removes credentials, query strings and
fragments from URLs anywhere in the text (also from a URL quoted in the
path of another one, as the links of web archives are), query strings that
stand alone (request lines), the values of names that denote a secret
(`password`, `token`, `api_key`, `secret`, `signature`, …) written as
`name=value`, `name: value` or a `('name', 'value')` pair, the
`Authorization` and `Cookie` headers and bearer tokens; a structured field
with such a name is replaced whatever it holds. It errs on the side of removing too much, and
its cost is linear in the length of the text, so a hostile page cannot use
it to stall the crawler. An unexpected internal error is logged through the
same place instead of being printed as a bare traceback.

One record is one line in both log formats. The text format percent-encodes
non-printable characters in the whole record and indents the lines of a
traceback, so nothing in a record can pass for the start of another one; the
JSON format escapes control characters and everything outside ASCII. If a
log destination stops working, the failure is reported once and without the
record that could not be written: the standard library would print that
record as it is, unredacted, for every failed write.

What the redaction cannot do: it recognizes secrets by where they stand (in
a URL, in a query string, next to a telling name), not by what they look
like. A secret that a library logged as bare text, or under a name that says
nothing, is not recognized, and a value that is not in quotes is taken to
end at the next space, comma, semicolon or ampersand, so the rest of a
secret that contains one of those stays. Log files are created with the
permissions the process's umask gives them; they contain the (redacted)
URLs that were visited, so restrict the directory if that matters to you.

### Stateless traffic

Cookies are rejected outright: nothing a server sets is stored or replayed,
so the synthetic requests cannot be linked to each other (or to the operator)
by a tracking cookie, matching the rotating user agents.

### Configuration validation

The configuration is validated on load — types, ranges and required keys —
with actionable error messages, so a typo cannot silently disable a
protection. Values that would only fail later are refused as well: `NaN`,
`Infinity` and numbers too large to sleep for, user agents that cannot be
sent as an HTTP header (which also rules out header injection through a
line break in a user agent), and empty blacklist entries. The file is read
as UTF-8 regardless of the machine's locale. The public-destination policy
cannot be switched off from the configuration file at all; the only escape
hatch is a constructor argument
(`Crawler(allow_non_public_destinations=True)`) that exists for the test
suite's local HTTP server and is not reachable from the CLI.

## Known limitations

- **Proxies.** Proxy environment variables are ignored by default
  (`trust_env` is off) and SOCKS proxies are refused. If an HTTP(S) proxy is
  configured programmatically, the socket-level check validates the proxy's
  address, not the final destination; the DNS pre-flight check still applies
  to the target hostname, but rebinding protection is then only as good as
  the proxy's own egress policy.
- **A rebinding resolver can still cause a bare TCP handshake.** When a
  hostname's DNS answer flips to a private address between the pre-connect
  validation and the connection itself, the TCP connection to that address is
  established and immediately closed by the peer check. No TLS handshake and
  no HTTP bytes ever happen on it, but the SYN/accept alone may be observable
  by an internal service.
- **Ports are not restricted.** Noisy will connect to any port on a public
  address that a page links to.
- **The blacklist is a substring match on the URL text.** It has false
  positives (`bit.ly` also refuses `rabbit.ly`, `.iso` also refuses
  `www.iso.org`) and it can be evaded by an equivalent spelling of a URL:
  percent-encoding (`/%61dmin` for `/admin`), an explicit default port
  (`bit.ly:443`), a trailing dot (`bit.ly.`) or a punycode/Unicode variant of
  a host name. Only the letter case of scheme and host is normalized. To
  confine the crawler, use `allowed_domains`, which matches parsed host
  names on label boundaries.
- **No overall deadline for a single request.** The 5-second network timeout
  bounds each wait for data, not the whole request: a server that keeps
  trickling bytes (headers or body) can hold one request open far longer,
  during which the sequential crawler does nothing else and the global
  timeout is not checked. The amount of data read is still capped.
- **`<base href>` is not honored.** Relative links are resolved against the
  URL the page was fetched from; on the rare page that sets another base URL
  they resolve differently than in a browser (the result is still subject to
  every policy above).
- **Public does not mean safe.** The crawler still follows arbitrary links on
  the public web; blocked/allowed lists are the operator's responsibility.
- **IDN/punycode domains** are matched as given; the allowlist does not
  normalize internationalized domain names.
- **Service sandboxing is out of scope here.** Hardening the systemd unit and
  an AppArmor profile
  ([1tayH/noisy#43](https://github.com/1tayH/noisy/issues/43) and
  [1tayH/noisy#47](https://github.com/1tayH/noisy/issues/47)) are deployment-level
  measures planned separately; running Noisy as an unprivileged user in a
  container or hardened unit is recommended regardless.

## Reporting a vulnerability

Please open a GitHub issue (or a private security advisory on the repository)
describing the problem and how to reproduce it.
