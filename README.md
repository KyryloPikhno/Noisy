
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

**Or** just install the dependencies (`requests` and `urllib3`) and run it straight from the checkout:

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
             [-q | -v] [--validate-config | --dry-run] [--stats]

Generate random HTTP/DNS traffic noise by crawling the public web, starting
from the root URLs of the configuration file.

options:
  -h, --help         show this help message and exit
  --version          show program's version number and exit
  --config FILE      path to the JSON configuration file
  --timeout SECONDS  stop crawling after this many seconds (overrides the
                     config file's timeout)
  --log LEVEL        logging level: debug, info, warning, error, critical
                     (default: info)
  -q, --quiet        suppress non-essential output (warnings and errors only)
  -v, --verbose      enable detailed debug logging
  --validate-config  validate the configuration and exit; no network activity
                     (not even DNS lookups)
  --dry-run          show the effective configuration (sensitive values
                     redacted) and exit; no network activity
  --stats            print final run statistics when the crawl ends (elapsed
                     time, requests sent, page successes, failures and blocked
                     URLs, redirects, robots.txt fetches)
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

#### Exit codes

| Code | Meaning |
|------|---------|
| 0    | clean run: timeout reached, stopped with Ctrl-C / SIGTERM, or a successful `--validate-config` / `--dry-run` |
| 1    | configuration or runtime error (unreadable or invalid config file, invalid values) |
| 2    | command-line usage error (unknown/conflicting arguments, invalid argument values) |

Conflicting options are rejected with exit code 2: `-q` with `-v`, `--log` with `-q`/`-v`, `--validate-config` with `--dry-run`, and `--stats` with either of the no-network modes.

### Reliability behavior

- **Timeout.** `--timeout` (or the `timeout` config key) is honored on every path, including unreachable root URLs, pages without links and mid-download of a slow response body, and is measured with a monotonic clock, so wall-clock changes (NTP sync, DST) cannot stall or kill the crawler. With `"timeout": false` the crawler runs until interrupted. One known limitation: a single in-flight request (including its redirect chain) can overshoot the deadline by up to its own network timeout (5 seconds per hop), since `requests` offers no overall deadline for a request.
- **Pacing.** The crawler sleeps between `min_sleep` and `max_sleep` seconds after each visited page. Every failure — a failing or link-less root URL, a dead or refused link — pauses at least 1 second even when the sleeps are configured to zero, so broken URLs are never hammered in a tight loop. `min_sleep` equal to `max_sleep` is allowed (a fixed pace).
- **Rate limiting.** An HTTP `429 Too Many Requests` answer is honored for root URLs and discovered links alike: the crawler pauses in place for the `Retry-After` duration — both the numeric and the HTTP-date form are understood — capped at 10 seconds and by the remaining timeout. A rate-limited *discovered link* is blacklisted and never retried. The full `Retry-After` duration (capped at 1 hour) is also remembered as a per-origin cooldown: the rate-limited origin is not contacted again until it passes — whether through root URLs, discovered links or redirects (default and explicit default ports count as the same origin) — while other hosts keep being crawled.
- **Response size.** Response bodies are streamed and truncated at 5 MiB of decoded (decompressed) content, so neither a huge page nor a compressed bomb can exhaust memory.
- **Errors.** Malformed URLs, connection failures, redirects and HTTP error statuses are handled gracefully: the offending link is blacklisted and crawling continues. Configuration problems (missing keys, wrong types, out-of-range values, invalid root URLs) are reported with an actionable error at startup.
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

###  Output
```
$ docker run -it noisy --config config.json --log debug
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): wikipedia.org:443
DEBUG:urllib3.connectionpool:https://wikipedia.org:443 "GET / HTTP/1.1" 301 None
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): www.wikipedia.org:443
DEBUG:urllib3.connectionpool:https://www.wikipedia.org:443 "GET / HTTP/1.1" 200 None
DEBUG:root:found 320 links
INFO:root:Visiting https://en.wikipedia.org/wiki/Main_Page
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): en.wikipedia.org:443
DEBUG:urllib3.connectionpool:https://en.wikipedia.org:443 "GET /wiki/Main_Page HTTP/1.1" 200 None
INFO:root:Visiting https://en.wikipedia.org/wiki/Portal:Current_events
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): en.wikipedia.org:443
DEBUG:urllib3.connectionpool:https://en.wikipedia.org:443 "GET /wiki/Portal:Current_events HTTP/1.1" 200 None
DEBUG:root:Hit a dead end, moving to the next root URL
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): www.reddit.com:443
DEBUG:urllib3.connectionpool:https://www.reddit.com:443 "GET / HTTP/1.1" 200 None
DEBUG:root:found 237 links
INFO:root:Visiting https://www.reddit.com/user/Saditon
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): www.reddit.com:443
DEBUG:urllib3.connectionpool:https://www.reddit.com:443 "GET /user/Saditon HTTP/1.1" 200 None
...
```

## Docker

The image is multi-stage, based on the official `python:3.13-alpine` image, installs Noisy from its Python packaging, and runs as a dedicated non-root user (UID 65532). It works on `linux/amd64` and `linux/arm64` (including Apple Silicon), and the same base image also provides `linux/arm/v6` and `linux/arm/v7` for older Raspberry Pi models — the separate `Dockerfile.pi` is gone; one `Dockerfile` now covers every platform.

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

`docker stop` sends `SIGTERM`, which Noisy handles for a clean shutdown.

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
- **No output** — logs go to stdout; use `docker logs -f <container>`. Python output is unbuffered in the image, so output appears immediately.
- **Config errors at startup** — invalid configurations fail fast with an actionable message and exit code 1; check `docker logs`. Remember that root URLs pointing at localhost/private addresses are rejected by design (see [SECURITY.md](SECURITY.md)).
- **Read-only filesystem errors** — the app itself writes nothing; if you add tooling that needs scratch space, add `--tmpfs /tmp`.
- **Old Raspberry Pi (ARMv6/v7)** — builds use the same `Dockerfile` via `--platform`; 32-bit builds are not exercised in CI, so report issues if you hit any.

## Architecture

Noisy is a small Python package with one-way dependencies (no module imports a module listed below it):

```
noisy/
├── __init__.py      public API re-exports: Crawler, CrawlStats, BlockedRequestError, main, EXIT_*
├── __main__.py      `python -m noisy`
├── cli.py           argument parsing, logging setup, --version/--validate-config/--dry-run/--stats, main()
├── crawler.py       the Crawler: guarded request path, redirects, rate-limit cooldowns, link extraction, crawl loop
├── robots.py        robots.txt verdicts: bounded, TTL-expiring per-origin cache fed by the crawler's request path
├── http_client.py   hardened requests session and connection classes that refuse non-public peers
├── config.py        configuration validation and normalization (the config itself stays a plain JSON dict)
├── security.py      stateless policy primitives: public-address checks, URL structure checks, log redaction
├── stats.py         CrawlStats counters and their --stats rendering
├── exceptions.py    BlockedRequestError, CrawlerTimedOut
└── constants.py     tunable limits, defaults and CLI exit codes
noisy.py             backward-compatible launcher for `python noisy.py` (not part of the installed package)
```

Layering, top to bottom: `cli` drives `crawler`; `crawler` composes `robots`, `http_client` and `config`; those rest on `security`; and `stats`, `exceptions` and `constants` are leaf modules. The security controls live in two places by design: `security`/`http_client` enforce the transport-level policy (every connection's peer must be a public address, even after redirects or DNS changes), while `crawler` enforces the per-URL policy (scheme, credentials, blacklist, allowlist, robots.txt, cooldowns) before any connection is attempted.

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

Continuous integration runs on GitHub Actions (see `.github/workflows/ci.yml`): Ruff lint and format checks, the test suite with coverage on Python 3.11–3.14, a package build, CLI smoke tests, and a multi-platform Docker build (amd64 + arm64) with container smoke tests, on every pull request and push to `master`.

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
