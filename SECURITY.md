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

### Conservative request behavior

Crawling is strictly sequential (one request at a time), paced by the
configured sleeps. Every failure — a failed root, a dead or refused link —
pauses at least one second before the next attempt, so bursts of rapid-fire
requests cannot happen even when a page is full of broken links. HTTP 429
`Retry-After` is honored for root URLs and discovered links alike: the
in-place pause is bounded (10 seconds), a rate-limited link is blacklisted,
and a rate-limited origin is left alone — root URLs, discovered links and
redirects alike — for the full `Retry-After` duration (capped at 1 hour,
and only ever extended by further 429s, never shortened) without affecting
other origins.
Furthermore,
redirect chains are capped at 5 hops, robots.txt is fetched at most once per
host per 24 hours, response bodies are truncated at 5 MiB of decoded
content, and every request carries a 5-second network timeout.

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
leak query strings either.

### Stateless traffic

Cookies are rejected outright: nothing a server sets is stored or replayed,
so the synthetic requests cannot be linked to each other (or to the operator)
by a tracking cookie, matching the rotating user agents.

### Configuration validation

The configuration is validated on load — types, ranges and required keys —
with actionable error messages, so a typo cannot silently disable a
protection. The public-destination policy cannot be switched off from the
configuration file at all; the only escape hatch is a constructor argument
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
- **Public does not mean safe.** The crawler still follows arbitrary links on
  the public web; blocked/allowed lists are the operator's responsibility.
- **IDN/punycode domains** are matched as given; the allowlist does not
  normalize internationalized domain names.
- **Service sandboxing is out of scope here.** Hardening the systemd unit and
  an AppArmor profile (upstream issues
  [#43](https://github.com/1tayH/noisy/issues/43) and
  [#47](https://github.com/1tayH/noisy/issues/47)) are deployment-level
  measures planned separately; running Noisy as an unprivileged user in a
  container or hardened unit is recommended regardless.

## Reporting a vulnerability

Please open a GitHub issue (or a private security advisory on the repository)
describing the problem and how to reproduce it.
