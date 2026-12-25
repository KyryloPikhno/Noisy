
# Noisy
[![CI](https://github.com/KyryloPikhno/noisy/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/KyryloPikhno/noisy/actions/workflows/ci.yml)

A simple Python tool that generates random HTTP/DNS traffic noise in the background while you go about your regular web browsing, to make your web traffic data less valuable for selling and for extra obscurity.

Requires Python 3.11 or later.

## A word of caution

- **The crawler follows external links.** Noisy starts from the `root_urls` in your config file, but it then randomly follows links found on those pages, which may lead to third-party websites. A safe set of starting URLs does **not** guarantee that every subsequently visited URL will be safe, appropriate or legal to access in your jurisdiction. Review and adjust `root_urls` and `blacklisted_urls` to match your own requirements before running Noisy.
- **Synthetic traffic has privacy limitations.** Noisy adds noise to your traffic data, but it does not anonymize you. Your ISP and network observers still see your real traffic, generated requests originate from your IP address, and automated noise may be distinguishable from genuine browsing by timing or behavioral analysis. Noisy is not a substitute for privacy tools such as a VPN or Tor.
- **Security model.** Noisy only speaks `http`/`https`, refuses to connect to localhost, private, link-local and other non-public addresses (validated per DNS answer *and* at connect time, so DNS rebinding is caught), re-validates every redirect hop, rejects URLs with embedded credentials, honors `robots.txt`, keeps TLS certificate verification on, and redacts query strings and credentials from logs. See [SECURITY.md](SECURITY.md) for the full model and its limitations.

## Getting Started

These instructions will get you a copy of the project up and running on your local machine

### Installation

Clone the repository
```
git clone https://github.com/1tayH/noisy.git
```

Navigate into the `noisy` directory
```
cd noisy
```

You can either install the package with `pip`, which also provides the `noisy` command:

```
pip install .
noisy --config config.json
```

**Or** just install the dependencies (`requests`, `urllib3` and what they need, at the exact versions Noisy is tested with) and run it straight from the checkout:

```
pip install -r requirements.txt
python noisy.py --config config.json     # historical invocation, still supported
python -m noisy --config config.json     # equivalent
```

(`noisy.py` in the repository root is a thin launcher kept for backward compatibility — the implementation lives in the `noisy/` package.)

### Usage

```
$ noisy --help
usage: noisy [-h] [--version] --config FILE [--timeout SECONDS] [--log LEVEL]
             [-q | -v] [--log-format FORMAT] [--log-file FILE]
             [--validate-config | --dry-run] [--stats]

Generate random HTTP/DNS traffic noise by crawling the public web, starting
from the root URLs of the configuration file. The log goes to standard error;
standard output only carries what a command prints (--version,
--validate-config, --dry-run, --stats).

options:
  -h, --help           show this help message and exit
  --version            show program's version number and exit
  --config FILE        path to the JSON configuration file
  --timeout SECONDS    stop crawling after this many seconds (overrides the
                       config file's timeout)
  --log LEVEL          logging level: debug, info, warning, error, critical
                       (default: info)
  -q, --quiet          suppress non-essential output (warnings and errors
                       only)
  -v, --verbose        enable detailed debug logging
  --log-format FORMAT  log format: text (one readable line per record) or json
                       (one JSON object per line) (default: text)
  --log-file FILE      also write the log to this file (rotated at 10 MiB, 5
                       rotated files kept)
  --validate-config    validate the configuration and exit; no network
                       activity (not even DNS lookups)
  --dry-run            show the effective configuration (sensitive values
                       redacted) and exit; no network activity
  --stats              print final run statistics when the crawl ends (elapsed
                       time, requests sent, page successes, failures and
                       blocked URLs, redirects, robots.txt fetches)
```

Only `--config` is required. Practical examples:

```
# run with the bundled configuration until interrupted (Ctrl-C)
noisy --config config.json

# five minutes of noise, then print what actually happened
noisy --config config.json --timeout 300 --stats

# check a config file without generating any traffic (CI-friendly)
noisy --config my-config.json --validate-config

# preview the effective settings (URLs are shown with query strings and
# credentials redacted); combine with --timeout to preview overrides
noisy --config my-config.json --dry-run --timeout 3600

# an hour of background noise with only warnings and errors on the console
noisy --config config.json -q --timeout 3600

# detailed debug logging (equivalent to --log debug)
noisy --config config.json -v

# structured logs: one JSON object per record on stderr
noisy --config config.json --log-format json

# also keep the log in a file that rotates itself (10 MiB per file, 5 old files kept)
noisy --config config.json --log-file noisy.log
```

`--validate-config` and `--dry-run` never perform DNS lookups or HTTP requests. `--stats` output looks like this:

```
run statistics:
  elapsed time:            300.2 seconds
  HTTP requests sent:      842 (pages, redirect hops and robots.txt)
  page fetches attempted:  761
    successful:            729
    failed:                20
    blocked by policy:     12
  redirects followed:      38
  robots.txt fetches:      43
```

"HTTP requests sent" is the wire-level total: every request, redirect hops and `robots.txt` lookups included. A *page fetch* is one attempt to visit a root URL or discovered link; each ends as exactly one of successful, failed (network/HTTP error) or blocked by a security policy (non-public address, blacklist, `robots.txt`, rate-limit cooldown, …), so nothing is double-counted. Redirect hops and `robots.txt` lookups appear only in their own counters — in particular, a host simply missing `robots.txt` is not reported as a failure.

What exactly each counter measures:

- **HTTP requests sent** counts a request when it is *issued*, not when it is answered: a request that ends in a timeout, a reset or a failed connection was still sent and is counted. A request refused by a policy is never issued, and a URL the HTTP library cannot address (a host name it cannot encode, for example) is given up on before anyone is contacted; neither is counted. The same goes for a connection that the transport's own address guard stops before any request byte is sent — that is a *blocked* page, not a failed one.
- **redirects followed** counts a redirect once the request to its target has been issued. A redirect to a refused destination (wrong scheme, blacklisted, outside `allowed_domains`, non-public, cooling down) is not followed and not counted.
- **robots.txt fetches** counts lookups started (cache misses), successful or not; each of their requests is part of "HTTP requests sent".
- A page can be *blocked* or even *failed* (its host does not resolve) without any request being sent, so the page counters are not bounded by "HTTP requests sent" in either direction. A page fetch cut short by the global timeout or by Ctrl-C/SIGTERM is counted as attempted (and its request as sent) but gets no outcome.

#### Exit codes

| Code | Meaning |
|------|---------|
| 0    | clean run: timeout reached, stopped with Ctrl-C / SIGTERM, or a successful `--validate-config` / `--dry-run` |
| 1    | configuration or runtime error (unreadable or invalid config file, invalid values) |
| 2    | command-line usage error (unknown/conflicting arguments, invalid argument values) |

Conflicting options are rejected with exit code 2: `-q` with `-v`, `--log` with `-q`/`-v`, `--validate-config` with `--dry-run`, and `--stats` with either of the no-network modes.

### Logging

Noisy logs to **standard error**, one record per line. **Standard output** is never used for logging: it only carries what a command prints (`--version`, `--help`, the verdict of `--validate-config`, the report of `--dry-run`, the `--stats` block), so the two can be redirected separately:

```
noisy --config config.json --stats 2>noisy.log          # statistics on the terminal, the log in a file
noisy --config config.json --log-format json 2>&1 >/dev/null | jq -r 'select(.event == "page.visit") | .url'
```

How much is logged is decided by `--log LEVEL`, `-q/--quiet` (warnings and errors only) and `-v/--verbose` (debug), as before; the two options below decide how and where.

#### `--log-format text` (the default)

```
$ noisy --config config.json --timeout 300
2026-01-31T09:15:42.118Z INFO noisy.cli app.started: noisy 1.0.0 started, root URLs: 11
2026-01-31T09:15:42.871Z INFO noisy.crawler page.visit: Visiting https://en.wikipedia.org/wiki/Main_Page
2026-01-31T09:15:47.309Z INFO noisy.crawler page.visit: Visiting https://en.wikipedia.org/wiki/Portal:Current_events
2026-01-31T09:15:52.640Z WARNING noisy.crawler root.failed: Error connecting to root url: https://example.invalid/
2026-01-31T09:16:03.002Z INFO noisy.crawler rate_limit.backoff: Rate limited (429) on https://example.com/search?<redacted>, backing off for 10.0s
2026-01-31T09:20:42.120Z INFO noisy.crawler crawl.timeout: Timeout has exceeded, exiting
2026-01-31T09:20:42.121Z INFO noisy.cli app.stopped: Stopped after 300.0 seconds (timeout): 842 requests sent, 729 pages fetched
```

Each line is `TIMESTAMP LEVEL LOGGER EVENT: MESSAGE`. Records of libraries (the HTTP stack at `--verbose`, for example) have no event: `2026-01-31T09:15:42.866Z DEBUG urllib3.connectionpool: https://en.wikipedia.org:443 "GET /wiki/Main_Page HTTP/1.1" 200 None`. A record is always a single line: characters that are not printable (line breaks, terminal escape sequences, …) are percent-encoded. The one exception is a traceback, whose lines follow their record indented by four spaces, so no line of it can pass for a record.

#### `--log-format json`

```
$ noisy --config config.json --timeout 300 --log-format json
{"timestamp":"2026-01-31T09:15:42.118Z","level":"INFO","logger":"noisy.cli","event":"app.started","message":"noisy 1.0.0 started, root URLs: 11","version":"1.0.0","config":"config.json","root_urls":11,"max_depth":25,"min_sleep":3,"max_sleep":6,"timeout_seconds":300}
{"timestamp":"2026-01-31T09:15:42.871Z","level":"INFO","logger":"noisy.crawler","event":"page.visit","message":"Visiting https://en.wikipedia.org/wiki/Main_Page","url":"https://en.wikipedia.org/wiki/Main_Page","depth":0}
{"timestamp":"2026-01-31T09:15:52.640Z","level":"WARNING","logger":"noisy.crawler","event":"root.failed","message":"Error connecting to root url: https://example.invalid/","url":"https://example.invalid/","error":"ConnectionError"}
{"timestamp":"2026-01-31T09:20:42.121Z","level":"INFO","logger":"noisy.cli","event":"app.stopped","message":"Stopped after 300.0 seconds (timeout): 842 requests sent, 729 pages fetched","reason":"timeout","elapsed_seconds":300.003,"requests_sent":842,"pages_attempted":761,"successful_pages":729,"failed_pages":20,"blocked_pages":12,"redirects_followed":38,"robots_fetches":43}
```

Every line is one complete JSON object ([JSON Lines](https://jsonlines.org/)) in plain ASCII: line breaks, control characters and everything outside ASCII are escaped inside the strings, so a record can never span lines, and `NaN`/`Infinity`, which JSON does not have, are never written. The keys `timestamp`, `level`, `logger`, `event` and `message` are always present, in this order; the fields of the event follow, and a record with a traceback ends with `exception` (the traceback as one string). `message` is the same sentence the text format shows; the fields repeat its variable parts for programs.

In both formats:

- **Timestamps** are ISO 8601 in UTC with millisecond precision (`2026-01-31T09:15:42.118Z`), whatever the time zone of the machine is.
- **Levels** are the standard names. `DEBUG`: details of a normal run (links found, a link given up on, the HTTP stack). `INFO`: what the crawler does (start, each page visit, a rate-limit pause, stop). `WARNING`: something was skipped but the run goes on (a root URL failed or was refused, unknown configuration keys). `ERROR`: the run cannot start or continue (configuration, log file); exit code 1. `CRITICAL`: an unexpected internal error; exit code 1.
- **Usage errors** (exit code 2) are printed by the argument parser before logging starts, as plain text on stderr, like `--help` on stdout. The same goes for a warning that Python raises while the program is still being loaded (a dependency complaining about the version of another one, for example).

#### Events

`event` says what happened, as a stable name (`component.what_happened`) to filter and alert on; the message wording may change, the event names and fields are meant to stay.

| Event | Level | Fields | Meaning |
|-------|-------|--------|---------|
| `app.started` | INFO | `version`, `config`, `root_urls` (count), `max_depth`, `min_sleep`, `max_sleep`, `timeout_seconds` (`null`: none) | the crawl is about to start |
| `app.interrupted` | INFO | | Ctrl-C or `SIGTERM` was received |
| `app.stopped` | INFO | `reason` (`timeout`, `interrupted`, `error`), `elapsed_seconds`, and the `--stats` counters: `requests_sent`, `pages_attempted`, `successful_pages`, `failed_pages`, `blocked_pages`, `redirects_followed`, `robots_fetches` | the crawl is over; the last record of a run, unless the reason is `error`: the record of that error follows or precedes it |
| `app.crashed` | CRITICAL | `error`, `exception` | an unexpected internal error (a bug), with its traceback; the last record of such a run, after `app.stopped` if the crawl had started |
| `config.unreadable` | ERROR | `path`, `reason` | the configuration file could not be read |
| `config.invalid` | ERROR | `path`, `reason` | the configuration is not valid JSON, not UTF-8, or fails validation |
| `config.unknown_keys` | WARNING | `keys` | configuration keys Noisy does not know were ignored |
| `logging.file_unavailable` | ERROR | `path`, `reason` | the `--log-file` could not be opened |
| `logging.write_failed` | ERROR | `destination`, `error` | a log record could not be written (reported once per destination) |
| `logging.rotation_failed` | WARNING | `destination`, `error` | the log file could not be renamed: it is started over each time it is full instead (reported once) |
| `crawl.timeout` | INFO | `timeout_seconds` | the configured timeout was reached |
| `crawl.dead_end` | DEBUG | `depth` | no links left to follow from this root URL |
| `crawl.max_depth_reached` | DEBUG | `depth` | `max_depth` pages were visited from this root URL |
| `root.links_found` | DEBUG | `url`, `links` (count) | a root URL was fetched |
| `root.refused` | WARNING | `url`, `error`, `reason` | a root URL was refused by a security policy |
| `root.failed` | WARNING | `url`, `error`, `status` (HTTP errors only) | a root URL could not be fetched |
| `page.visit` | INFO | `url`, `depth` | a discovered link is being visited |
| `page.failed` | DEBUG | `url`, `error`, `status` (HTTP errors only), `reason` (refusals only) | a link failed or was refused, and is given up on |
| `response.truncated` | DEBUG | `url`, `limit_bytes` | a response body was cut off at the size limit |
| `rate_limit.backoff` | INFO | `url`, `delay_seconds`, `retry_after_seconds` | an HTTP 429 answer is being honored |
| `rate_limit.roots_cooling_down` | DEBUG | | every root URL is in a rate-limit cooldown |
| `log` | any | | a record of a library (the HTTP stack, Python warnings): it has no event of its own |

`error` is the kind of error (`ConnectionError`, `HTTPError`, `BlockedRequestError`, …), not its text: error messages of the HTTP library quote URLs as they are.

#### `--log-file FILE`

The log is written to `FILE` *in addition to* stderr, in the same format and at the same level. The file is appended to, and rotates itself by size: before it would grow past 10 MiB it is renamed to `FILE.1` (the former `FILE.1` to `FILE.2`, and so on) and a new file is started. The 5 most recent rotated files are kept and older ones are deleted, so a log never takes more than about 60 MiB of disk space, however long Noisy runs. A record is never split between two files.

```
noisy --config config.json --log-format json --log-file /var/log/noisy/noisy.log -q
```

The file is opened at startup in every mode, so a path that cannot be written to is reported at once (exit code 1) instead of in the middle of a run; if writing fails later (a full disk), that is reported once on stderr and the crawl goes on. One log file belongs to one process: several Noisy processes (or containers) writing to the same file would rotate it under each other, so give each its own.

Rotating means renaming, so the *directory* of the log file must be writable too. Where it is not — a file created in advance in a directory that belongs to someone else, a single file (rather than a directory) mounted into a container — the file is started over each time it reaches 10 MiB instead: the log stays bounded and goes on, but the records that were in the file are lost, which is reported once on stderr (`logging.rotation_failed`).

#### Redaction

Nothing sensitive is written to either destination, in either format. Noisy's own records only ever contain redacted URLs — credentials, the query string and the fragment are removed (`https://example.com/search?<redacted>`). On top of that, everything that reaches the log is redacted once more on its way out, whichever logger it came from — the HTTP library, any other dependency, Python warnings, tracebacks:

- URLs anywhere in a message lose their credentials, query string and fragment, also a URL that is quoted in the path of another one (`https://web.archive.org/web/2020/https://user:secret@example.com/`);
- query strings without a URL around them, such as the request lines of the HTTP stack (`"GET /page?<redacted> HTTP/1.1"`), are removed;
- the value of anything named like a secret — `password`, `token`, `api_key`, `secret`, `signature`, `session_id`, … — written as `name=value`, as `name: value` or as a `('name', 'value')` pair, the `Authorization` and `Cookie` headers, and bearer tokens are replaced by `<redacted>`; a structured field with such a name is replaced whatever it holds.

Redaction errs on the side of removing too much: a question mark in an ordinary sentence costs the word behind it. Its limit is that it recognizes a secret by where it stands, not by what it looks like: a secret under a name that says nothing is not recognized, and a value that is not in quotes is taken to end at the next space, comma, semicolon or ampersand.

#### Using Noisy as a library

`noisy.Crawler` logs to the standard `logging` loggers `noisy.crawler` and `noisy.config`, and sets nothing up: attach your own handlers, or call `noisy.logs.configure_logging(logging.INFO)` for the setup described above (close the session it returns when you are done). Each record carries its event and fields (`noisy.logs.event_of(record)`, `noisy.logs.fields_of(record)`), and `noisy.logs.JsonFormatter` / `TextFormatter` can be used on any handler. `noisy.main()` leaves a root logger that already has handlers alone, as `logging.basicConfig` does.

### Reliability behavior

- **Timeout.** `--timeout` (or the `timeout` config key) is honored on every path, including unreachable root URLs, pages without links and mid-download of a slow response body, and is measured with a monotonic clock, so wall-clock changes (NTP sync, DST) cannot stall or kill the crawler. With `"timeout": false` the crawler runs until interrupted. One known limitation: there is no overall deadline for a single in-flight request. The 5-second network timeout applies to each wait for data (the connection, the response headers, each read of the body), and the deadline is only checked between 64 KiB pieces of a response body — not between redirect hops — so a request normally overshoots the deadline by at most about 5 seconds per hop, but a server that deliberately keeps trickling bytes can hold one request open for much longer.
- **Pacing.** The crawler sleeps between `min_sleep` and `max_sleep` seconds after each visited page. Every failure — a failing or link-less root URL, a dead or refused link — pauses at least 1 second even when the sleeps are configured to zero, so broken URLs are never hammered in a tight loop. `min_sleep` equal to `max_sleep` is allowed (a fixed pace).
- **Rate limiting.** An HTTP `429 Too Many Requests` answer is honored for root URLs and discovered links alike: the crawler pauses in place for the `Retry-After` duration — both the numeric and the HTTP-date form are understood — capped at 10 seconds and by the remaining timeout. A missing or unusable `Retry-After` (not a number, `NaN`, negative, an invalid date) means a 1-second pause and cooldown; an absurdly large or infinite one is simply capped. A rate-limited *discovered link* is given up on and not retried. The full `Retry-After` duration (capped at 1 hour) is also remembered as a per-origin cooldown: the rate-limited origin is not contacted again until it passes — whether through root URLs, discovered links or redirects (default and explicit default ports count as the same origin) — while other hosts keep being crawled.
- **Response size.** Response bodies are streamed and truncated at 5 MiB of decoded (decompressed) content, so neither a huge page nor a compressed bomb can exhaust memory.
- **Errors.** Malformed URLs, connection failures, redirects and HTTP error statuses are handled gracefully: the offending link is given up on (see *Dead links* below) and crawling continues. Configuration problems (missing keys, wrong types, out-of-range or non-finite values, user agents that cannot be sent, invalid root URLs) are reported with an actionable error at startup.
- **Links.** Links are taken from the `href` of `<a>` and `<area>` elements only, with the standard library's HTML parser: an `href` that merely appears in text, a comment, a script, a style sheet or on `<link>`/`<base>` is not a link. Quoted and unquoted attributes, any letter case and HTML character references (`&amp;`) are understood, and malformed HTML never fails a page — markup that is never closed swallows the rest of the page, as it does in a browser. Links are resolved like a browser resolves them (relative paths, `//host/path?query`, `?query`), fragments are dropped, and a URL that a page links to several times counts once. Links longer than 8192 characters are not followed.
- **Dead links.** A link that fails, is refused, or leads to a page with fewer than two links is not picked again for the rest of the run. Only that exact URL is given up on; up to 10 000 of them are remembered (the oldest are forgotten first), so a long run uses a bounded amount of memory.
- **Blacklist.** A `blacklisted_urls` entry matches when it occurs *anywhere* in a URL (plain substring matching): `"bit.ly"` also matches `rabbit.ly`, and `".iso"` also matches `www.iso.org`. Write entries as specifically as you need them (`"https://bit.ly/"`, `"//bit.ly/"`). Scheme and host are matched case-insensitively (`https://BIT.LY/x` is blocked by `"bit.ly"`); paths and query strings are case-sensitive. An empty entry is rejected, because it would match every URL.
- **Configuration file.** The file is read as UTF-8 (a byte order mark is accepted), whatever the locale of the machine. `min_sleep` and `max_sleep` must be finite numbers between 0 and 31 536 000 seconds (one year); `timeout` must be `false` or a number of seconds ≥ 0. `NaN` and `Infinity`, which Python's JSON parser accepts although JSON has no such values, are rejected (an infinite `timeout` is accepted and means the same as `false`).
- **Shutdown.** `SIGINT` (Ctrl-C) and `SIGTERM` both shut the crawler down cleanly.

### Security behavior

Noisy refuses to generate traffic to anything that is not the public web; the full model lives in [SECURITY.md](SECURITY.md). The configuration file gains one optional key:

- `allowed_domains` — a list of bare hostnames (for example `["example.com"]`). When present and non-empty, Noisy only visits those domains and their subdomains, and every root URL must match. When absent, all public destinations are allowed (subject to `blacklisted_urls`, which keeps its existing substring semantics).

Intentional behavior changes compared to earlier versions, all security-driven:

- `ftp://` links found in pages are no longer followed (only `http`/`https`).
- Root URLs and links pointing at localhost, private or otherwise non-public addresses are rejected; previously they would be fetched.
- URLs with embedded credentials (`http://user:pass@host/`) are rejected.
- `robots.txt` is now honored (missing robots.txt means everything is allowed; an unreachable host or a server error conservatively disallows it; rules are cached for at most 24 hours, the RFC 9309 cap).
- Proxy environment variables (`HTTP_PROXY`/`HTTPS_PROXY`), `.netrc` credentials and CA-bundle overrides are ignored (`trust_env` is off), and SOCKS proxies are refused; previously environment proxies were honored silently. Users who need a proxy should route Noisy at the network level (VPN, transparent proxy, network namespace).
- Redirects are followed manually with at most 5 hops per request, and each hop is validated like any other URL.
- Logged URLs are redacted: credentials and query strings never appear in logs.
- Cookies are never stored or replayed, so the generated requests cannot be linked together by a tracking cookie (one shared connection pool is used, but it stays stateless).
- Invalid configurations (wrong types, negative sleeps, `min_sleep > max_sleep`, non-positive `max_depth`, bad root URLs) now fail at startup with a clear message instead of misbehaving at runtime.

### Crawler correctness changes

Intentional behavior changes of the crawler-correctness fixes (link extraction, statistics, `Retry-After`, blacklist). The configuration format, the command line and the public Python API are unchanged.

- **Only hyperlinks are followed.** `href` values outside `<a>`/`<area>` (style sheets and icons on `<link>`, `data-href`, text, comments, scripts) are no longer treated as links, while unquoted and upper-case `href` attributes, previously missed, now are. Character references are decoded (`&amp;` → `&`), fragments are dropped, and duplicate links on a page count once. A page that repeats a single link is therefore a dead end, as a page with one link always was. Links longer than 8192 characters are ignored.
- **Protocol-relative links keep their query string** (`//host/path?x=1` used to be requested as `//host/path`), and absolute links are normalized (lower-case scheme, no fragment).
- **Dead links are remembered exactly and separately.** They used to be appended to `blacklisted_urls`, whose entries match as substrings — so one dead `https://site/` link silently blacklisted the whole site, including that root URL and its `robots.txt`. The `blacklisted_urls` list of the configuration is no longer modified while crawling.
- **The blacklist ignores the letter case of scheme and host.** A link written as `https://BIT.LY/x` is now blocked by `"bit.ly"`. Substring matching itself is unchanged.
- **The `robots.txt` lookup of a host is exempt from the blacklist.** An entry such as `".txt"` used to make every `robots.txt` look unreachable, which disallowed every page of every host. The lookup is only made for a host one of whose pages already passed the blacklist; redirects of the lookup, and every other policy, still apply to it.
- **Statistics.** "HTTP requests sent" now includes requests that got no answer (timeouts, resets, failed connections), which were missing before; "redirects followed" no longer counts redirects that were refused; a connection refused by the connect-time address guard is counted as blocked instead of failed.
- **`Retry-After`.** `NaN` and negative values used to mean "no pause and no cooldown" and now mean the 1-second default; dates without a time zone are read as GMT instead of being ignored; a date with an overflowing field no longer crashes the crawler.
- **Stricter configuration validation.** Rejected at startup instead of failing later: `NaN`/`Infinity` and numbers larger than one year for `min_sleep`/`max_sleep`, `NaN` and integers too large for the clock for `timeout`, user agents that cannot be sent as an HTTP header (leading whitespace, line breaks, characters outside ISO-8859-1), and empty `blacklisted_urls` entries. Configuration files are read as UTF-8 regardless of the locale.
- **`--version`.** For an installed copy the installed package's metadata is authoritative; a `pyproject.toml` that happens to sit next to the installation directory is no longer consulted. Source checkouts and editable installations still report the version of their own `pyproject.toml`.
- **Logs.** Non-printable characters in logged URLs are percent-encoded; a root URL refused by a policy is reported as `Root URL refused: <reason>` instead of `Error connecting to root url`; reaching `max_depth` is no longer reported as a dead end.

### Logging changes

Intentional behavior changes of the structured logging. The options `--log`, `-q/--quiet` and `-v/--verbose`, the exit codes, what is printed on standard output and the wording of the existing messages are unchanged, and the log still goes to standard error.

- **The text format has a timestamp, and names its source.** A line that used to read `INFO:root:Visiting https://…` now reads `2026-01-31T09:15:42.871Z INFO noisy.crawler page.visit: Visiting https://…`. Anything that parses the old lines needs adjusting — or, better, `--log-format json`.
- **Noisy logs under its own name.** Records come from the loggers `noisy.cli`, `noisy.crawler` and `noisy.config` instead of the root logger, and using `noisy.Crawler` as a library no longer configures the root logger as a side effect of its first warning.
- **A crawl is framed by two new records**, `app.started` and `app.stopped` (INFO); the latter carries the run statistics as fields, with or without `--stats`.
- **An unexpected internal error is a log record**, not a bare traceback: one `app.crashed` record (CRITICAL) with the redacted traceback, in the format of the log. The exit code is 1, as it was.
- **Redaction covers every logger.** It used to be applied to Noisy's own URLs and to the request lines of the HTTP library; it now applies to everything that is written, tracebacks included, and also removes credentials, tokens and cookies that are not part of a query string.
- **Python warnings are part of the log** (logger `py.warnings`, WARNING) instead of being printed around it.

###  Output
```
$ docker run -it noisy --config config.json --log debug
2026-01-31T09:15:42.118Z INFO noisy.cli app.started: noisy 1.0.0 started, root URLs: 11
2026-01-31T09:15:42.121Z DEBUG urllib3.connectionpool: Starting new HTTPS connection (1): wikipedia.org:443
2026-01-31T09:15:42.530Z DEBUG urllib3.connectionpool: https://wikipedia.org:443 "GET / HTTP/1.1" 301 None
2026-01-31T09:15:42.534Z DEBUG urllib3.connectionpool: Starting new HTTPS connection (1): www.wikipedia.org:443
2026-01-31T09:15:42.866Z DEBUG urllib3.connectionpool: https://www.wikipedia.org:443 "GET / HTTP/1.1" 200 None
2026-01-31T09:15:42.870Z DEBUG noisy.crawler root.links_found: found 320 links
2026-01-31T09:15:42.871Z INFO noisy.crawler page.visit: Visiting https://en.wikipedia.org/wiki/Main_Page
2026-01-31T09:15:42.873Z DEBUG urllib3.connectionpool: Starting new HTTPS connection (1): en.wikipedia.org:443
2026-01-31T09:15:43.204Z DEBUG urllib3.connectionpool: https://en.wikipedia.org:443 "GET /wiki/Main_Page HTTP/1.1" 200 None
2026-01-31T09:15:47.309Z INFO noisy.crawler page.visit: Visiting https://en.wikipedia.org/wiki/Portal:Current_events
2026-01-31T09:15:47.512Z DEBUG urllib3.connectionpool: https://en.wikipedia.org:443 "GET /wiki/Portal:Current_events HTTP/1.1" 200 None
2026-01-31T09:15:51.730Z DEBUG noisy.crawler crawl.dead_end: Hit a dead end, moving to the next root URL
2026-01-31T09:15:51.733Z DEBUG urllib3.connectionpool: Starting new HTTPS connection (1): www.reddit.com:443
2026-01-31T09:15:52.120Z DEBUG urllib3.connectionpool: https://www.reddit.com:443 "GET / HTTP/1.1" 200 None
2026-01-31T09:15:52.124Z DEBUG noisy.crawler root.links_found: found 237 links
2026-01-31T09:15:52.125Z INFO noisy.crawler page.visit: Visiting https://www.reddit.com/user/Saditon
2026-01-31T09:15:52.498Z DEBUG urllib3.connectionpool: https://www.reddit.com:443 "GET /user/Saditon HTTP/1.1" 200 None
...
```

## Docker

The image is multi-stage, based on the official `python:3.14-alpine` image (pinned by digest), installs the locked dependencies and then Noisy itself from its Python packaging, and runs as a dedicated non-root user (UID 65532). It works on `linux/amd64` and `linux/arm64` (including Apple Silicon), and the same base image also provides `linux/arm/v6` and `linux/arm/v7` for older Raspberry Pi models — the separate `Dockerfile.pi` is gone; one `Dockerfile` now covers every platform.

### Build and run

1. Build the image:

   ```
   docker build -t noisy .
   ```

2. Run it (the bundled `config.json` is baked in at `/app/config.json`):

   ```
   docker run -it --rm noisy
   ```

   CLI arguments are passed straight through:

   ```
   docker run -it --rm noisy --config /app/config.json --log debug --timeout 300
   ```

### Hardened run (recommended)

The container needs no privileges, no writable filesystem and no inbound ports:

```
docker run -d --rm \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  noisy
```

`docker stop` sends `SIGTERM`, which Noisy handles for a clean shutdown: the last record of the log is `app.stopped` with the reason `interrupted`, and the exit code is 0.

### Logs in a container

The log goes to the container's standard error, which is what `docker logs` and every logging driver collect, and needs nothing writable. For a log collector, switch to one JSON object per line, and let Docker bound what it keeps:

```
docker run -d --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
  --log-opt max-size=10m --log-opt max-file=5 \
  noisy --config /app/config.json --log-format json

docker logs -f <container> 2>&1 | jq -r '[.timestamp, .level, .event, .message] | @tsv'
```

`--log-file` works in a container too, but the root filesystem stays read-only and the process is not root: mount a directory the container's user can write to, and point the log file there. With a bind mount, run as the owner of the host directory:

```
mkdir -p logs
docker run -d --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" -v "$PWD/logs:/logs" \
  noisy --config /app/config.json --log-format json --log-file /logs/noisy.log
```

Without such a mount Noisy does not start: `could not open the log file /logs/noisy.log: No such file or directory`, exit code 1. When several containers run (`--scale`), give each its own log file or use the logging driver instead: a rotating file cannot be shared between processes.

### Custom configuration

Mount your config file read-only and point Noisy at it:

```
docker run -it --rm --read-only \
  -v "$PWD/my-config.json:/config/config.json:ro" \
  noisy --config /config/config.json
```

(Mounting over the default `/app/config.json` works too.)

### Docker Compose

A minimal `compose.yaml` with the hardened defaults ships in the repository root:

```
docker compose up --build
```

To generate more noise, scale the service out:

```
docker compose up --build --scale noisy=3
```

### Multi-platform builds

With Docker Buildx you can build for another architecture or several at once (for example on an Apple Silicon machine building for an amd64 server or a Raspberry Pi):

```
docker buildx build --platform linux/amd64,linux/arm64 -t noisy .
```

Add `--platform linux/arm/v7` (Pi 2/Zero 2) or `linux/arm/v6` (Pi 1/Zero) as needed. To run the result locally, build a single platform with `--load`; `--push` is for publishing to your own registry.

### Troubleshooting

- **`exec format error`** — the image was built for a different CPU architecture; rebuild with the right `--platform` (or let Docker pick the native one).
- **No output** — the log goes to standard error, which `docker logs -f <container>` shows together with standard output. Python output is unbuffered in the image, so output appears immediately. With `-q` only warnings and errors are logged.
- **Config errors at startup** — invalid configurations fail fast with an actionable message and exit code 1; check `docker logs`. Remember that root URLs pointing at localhost/private addresses are rejected by design (see [SECURITY.md](SECURITY.md)).
- **Read-only filesystem errors** — the app itself writes nothing unless `--log-file` is used, which needs a writable mount (see *Logs in a container*); if you add tooling that needs scratch space, add `--tmpfs /tmp`.
- **Old Raspberry Pi (ARMv6/v7)** — builds use the same `Dockerfile` via `--platform`; 32-bit builds are not exercised in CI, so report issues if you hit any.

## Architecture

Noisy is a small Python package with one-way dependencies (no module imports a module listed below it):

```
noisy/
├── __init__.py      public API re-exports: Crawler, CrawlStats, BlockedRequestError, main, EXIT_*
├── __main__.py      `python -m noisy`
├── cli.py           argument parsing, logging options, --version/--validate-config/--dry-run/--stats, main()
├── crawler.py       the Crawler: guarded request path, redirects, rate-limit cooldowns, link filtering, crawl loop
├── links.py         HTML link extraction: the href of <a>/<area> elements, via the standard library's HTML parser
├── robots.py        robots.txt verdicts: bounded, TTL-expiring per-origin cache fed by the crawler's request path
├── http_client.py   hardened requests session and connection classes that refuse non-public peers
├── config.py        configuration validation and normalization (the config itself stays a plain JSON dict), blacklist matching
├── logs.py          structured logging: event loggers, text/JSON formats, redaction of everything written, stderr and rotating file handlers
├── security.py      stateless policy primitives: public-address checks, URL structure checks, redaction of URLs and free text
├── stats.py         CrawlStats counters and their --stats rendering
├── exceptions.py    BlockedRequestError, CrawlerTimedOut
└── constants.py     tunable limits, defaults and CLI exit codes
noisy.py             backward-compatible launcher for `python noisy.py` (not part of the installed package)
```

Layering, top to bottom: `cli` drives `crawler`; `crawler` composes `robots`, `http_client`, `config` and `links`; the first three rest on `security`; `logs` is what `cli`, `crawler` and `config` log through, and rests on `security` for redaction; and `links`, `stats`, `exceptions` and `constants` are leaf modules. The security controls live in two places by design: `security`/`http_client` enforce the transport-level policy (every connection's peer must be a public address, even after redirects or DNS changes), while `crawler` enforces the per-URL policy (scheme, credentials, blacklist, allowlist, robots.txt, cooldowns) before any connection is attempted.

## Development

Linting and formatting are handled by [Ruff](https://docs.astral.sh/ruff/), and the tests run with [pytest](https://docs.pytest.org/) (the legacy `unittest` suite is still compatible). No test ever touches the real network: HTTP is either mocked or served by a local test server, and a test fixture blocks all non-loopback connections.

```
pip install -e ".[dev]"

# lint and check formatting
ruff check .
ruff format --check .

# run the test suite with coverage (fails under 90%; actual coverage is 100%)
python -m pytest --cov=noisy --cov-report=term-missing

# the original unittest runner still works too
python -m unittest discover -s tests
```

Continuous integration runs on GitHub Actions (see `.github/workflows/ci.yml`): Ruff lint and format checks, the test suite with coverage on Python 3.11–3.14, a package build, CLI smoke tests, an audit of the locked dependencies for known vulnerabilities, and a multi-platform Docker build (amd64 + arm64) with container smoke tests, on every pull request and push to `master`, and once a week.

### Dependencies

`pyproject.toml` is the single source of truth: it declares the runtime dependencies (`requests` 2.33 or later and `urllib3` 2.8 or later — the oldest releases without known vulnerabilities), the development tools (the `dev` extra) and the build backend. The three `requirements*.txt` files are lock files generated from it, and are never edited by hand:

| File | Pins | Installed by |
| --- | --- | --- |
| `requirements.txt` | the runtime dependencies | the Docker image, CI, `pip install -r requirements.txt` |
| `requirements-dev.txt` | the runtime dependencies and the `dev` extra | CI (lint and tests) |
| `requirements-build.txt` | the build backend (setuptools) | the Docker image, CI |

Each package in them is pinned to an exact version and to the hashes of its files, so `pip` installs the same thing everywhere or fails. This sets up the environment that CI tests with:

```
pip install -r requirements.txt -r requirements-dev.txt -r requirements-build.txt
pip install --no-index --no-build-isolation -e ".[dev]"
```

The second command is offline on purpose: nothing that is not locked can be pulled in, and it fails if the lock files no longer satisfy `pyproject.toml`. (`pip install -e ".[dev]"` on its own, as above, installs the newest versions that `pyproject.toml` allows instead. The lock files are resolved on Linux and macOS; on Windows the development tools need that form.)

After changing a dependency in `pyproject.toml`, regenerate the lock files with [pip-tools](https://pip-tools.readthedocs.io/) (`pip install pip-tools`); add `--upgrade` to also move every pin to the latest release:

```
pip-compile --generate-hashes --strip-extras --output-file=requirements.txt pyproject.toml
pip-compile --generate-hashes --strip-extras --extra=dev --output-file=requirements-dev.txt pyproject.toml
pip-compile --generate-hashes --strip-extras --allow-unsafe --only-build-deps --all-build-deps --output-file=requirements-build.txt pyproject.toml
```

Routine updates need none of this: Dependabot (see `.github/dependabot.yml`) opens one grouped pull request a week for each of the Python lock files, the Docker base image and the GitHub Actions. It rewrites pins and hashes in place, so when an update brings in a package that is not locked yet, CI fails on the unpinned package and the lock files have to be regenerated as above. The audit that CI runs is [pip-audit](https://pypi.org/project/pip-audit/) (`pip install pip-audit`):

```
pip-audit --strict --require-hashes --disable-pip -r requirements.txt -r requirements-dev.txt -r requirements-build.txt
```

## Some examples

Some edge-cases examples are available on the `examples` folder. You can read more there [examples/README.md](examples/README.md).

## Authors

* **Itay Hury** - *Initial work* - [1tayH](https://github.com/1tayH)

See also the list of [contributors](https://github.com/1tayH/Noisy/contributors) who participated in this project.

## License

This project is licensed under the GNU GPLv3 License - see the [LICENSE.md](LICENSE.md) file for details

## Acknowledgments

This project has been inspired by
* [RandomNoise](http://www.randomnoise.us)
* [web-traffic-generator](https://github.com/ecapuano/web-traffic-generator)
