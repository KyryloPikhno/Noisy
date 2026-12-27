# Noisy reference

The details that the [README](../README.md) leaves out. The security model has its own document: [SECURITY.md](../SECURITY.md).

## Run statistics

`--stats` prints a summary when the crawl ends:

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

## Exit codes

| Code | Meaning |
|------|---------|
| 0    | clean run: timeout reached, stopped with Ctrl-C / SIGTERM, or a successful `--validate-config` / `--dry-run` |
| 1    | configuration or runtime error (unreadable or invalid config file, invalid values) |
| 2    | command-line usage error (unknown/conflicting arguments, invalid argument values) |

Conflicting options are rejected with exit code 2: `-q` with `-v`, `--log` with `-q`/`-v`, `--validate-config` with `--dry-run`, and `--stats` with either of the no-network modes.

## Logging

Noisy logs to **standard error**, one record per line. **Standard output** is never used for logging: it only carries what a command prints (`--version`, `--help`, the verdict of `--validate-config`, the report of `--dry-run`, the `--stats` block), so the two can be redirected separately:

```
noisy --config config.json --stats 2>noisy.log          # statistics on the terminal, the log in a file
noisy --config config.json --log-format json 2>&1 >/dev/null | jq -r 'select(.event == "page.visit") | .url'
```

How much is logged is decided by `--log LEVEL`, `-q/--quiet` (warnings and errors only) and `-v/--verbose` (debug); the two options below decide how and where.

### `--log-format text` (the default)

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

### `--log-format json`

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

### Events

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

### `--log-file FILE`

The log is written to `FILE` *in addition to* stderr, in the same format and at the same level. The file is appended to, and rotates itself by size: before it would grow past 10 MiB it is renamed to `FILE.1` (the former `FILE.1` to `FILE.2`, and so on) and a new file is started. The 5 most recent rotated files are kept and older ones are deleted, so a log never takes more than about 60 MiB of disk space, however long Noisy runs. A record is never split between two files.

```
noisy --config config.json --log-format json --log-file /var/log/noisy/noisy.log -q
```

The file is opened at startup in every mode, so a path that cannot be written to is reported at once (exit code 1) instead of in the middle of a run; if writing fails later (a full disk), that is reported once on stderr and the crawl goes on. One log file belongs to one process: several Noisy processes (or containers) writing to the same file would rotate it under each other, so give each its own.

Rotating means renaming, so the *directory* of the log file must be writable too. Where it is not — a file created in advance in a directory that belongs to someone else, a single file (rather than a directory) mounted into a container — the file is started over each time it reaches 10 MiB instead: the log stays bounded and goes on, but the records that were in the file are lost, which is reported once on stderr (`logging.rotation_failed`).

### Redaction

Nothing sensitive is written to either destination, in either format. Noisy's own records only ever contain redacted URLs — credentials, the query string and the fragment are removed (`https://example.com/search?<redacted>`). On top of that, everything that reaches the log is redacted once more on its way out, whichever logger it came from — the HTTP library, any other dependency, Python warnings, tracebacks:

- URLs anywhere in a message lose their credentials, query string and fragment, also a URL that is quoted in the path of another one (`https://web.archive.org/web/2020/https://user:secret@example.com/`);
- query strings without a URL around them, such as the request lines of the HTTP stack (`"GET /page?<redacted> HTTP/1.1"`), are removed;
- the value of anything named like a secret — `password`, `token`, `api_key`, `secret`, `signature`, `session_id`, … — written as `name=value`, as `name: value` or as a `('name', 'value')` pair, the `Authorization` and `Cookie` headers, and bearer tokens are replaced by `<redacted>`; a structured field with such a name is replaced whatever it holds.

Redaction errs on the side of removing too much: a question mark in an ordinary sentence costs the word behind it. Its limit is that it recognizes a secret by where it stands, not by what it looks like: a secret under a name that says nothing is not recognized, and a value that is not in quotes is taken to end at the next space, comma, semicolon or ampersand.

### Using Noisy as a library

`noisy.Crawler` logs to the standard `logging` loggers `noisy.crawler` and `noisy.config`, and sets nothing up: attach your own handlers, or call `noisy.logs.configure_logging(logging.INFO)` for the setup described above (close the session it returns when you are done). Each record carries its event and fields (`noisy.logs.event_of(record)`, `noisy.logs.fields_of(record)`), and `noisy.logs.JsonFormatter` / `TextFormatter` can be used on any handler. `noisy.main()` leaves a root logger that already has handlers alone, as `logging.basicConfig` does.

## Crawler behavior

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

## Docker

The image is multi-stage, based on the official `python:3.14-alpine` image (pinned by digest), installs the locked dependencies and then Noisy itself from its Python packaging, and runs as a dedicated non-root user (UID 65532). It works on `linux/amd64` and `linux/arm64` (including Apple Silicon), and the same base image also provides `linux/arm/v6` and `linux/arm/v7` for older Raspberry Pi models; one `Dockerfile` covers every platform.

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

### Multi-platform builds

With Docker Buildx you can build for another architecture or several at once (for example on an Apple Silicon machine building for an amd64 server or a Raspberry Pi):

```
docker buildx build --platform linux/amd64,linux/arm64 -t noisy .
```

Add `--platform linux/arm/v7` (Pi 2/Zero 2) or `linux/arm/v6` (Pi 1/Zero) as needed. To run the result locally, build a single platform with `--load`; `--push` is for publishing to your own registry.

### Troubleshooting

- **`exec format error`** — the image was built for a different CPU architecture; rebuild with the right `--platform` (or let Docker pick the native one).
- **No output** — the log goes to standard error, which `docker logs -f <container>` shows together with standard output. Python output is unbuffered in the image, so output appears immediately. With `-q` only warnings and errors are logged.
- **Config errors at startup** — invalid configurations fail fast with an actionable message and exit code 1; check `docker logs`. Remember that root URLs pointing at localhost/private addresses are rejected by design (see [SECURITY.md](../SECURITY.md)).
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

## Dependencies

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

The second command is offline on purpose: nothing that is not locked can be pulled in, and it fails if the lock files no longer satisfy `pyproject.toml`. (`pip install -e ".[dev]"` on its own, as in the README, installs the newest versions that `pyproject.toml` allows instead. The lock files are resolved on Linux and macOS; on Windows the development tools need that form.)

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
