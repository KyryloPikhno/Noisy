# Noisy

[![CI](https://github.com/KyryloPikhno/Noisy/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/KyryloPikhno/Noisy/actions/workflows/ci.yml)

Noisy generates random HTTP/DNS traffic in the background while you browse, so that your real traffic is harder to profile and less valuable to sell. It starts from the URLs in a config file and keeps following random links from page to page.

Before you run it:

- **It follows links to third-party sites.** Safe starting URLs do not guarantee that every visited page is safe, appropriate or legal where you live. Review `root_urls` and `blacklisted_urls` first.
- **It adds noise, it does not hide you.** The requests come from your IP address and your real traffic stays visible. Noisy does not replace a VPN or Tor.

## Quick start

Requires Python 3.11 or later.

```
git clone https://github.com/KyryloPikhno/Noisy.git
cd Noisy
pip install .
noisy --config config.json
```

To run it from the checkout without installing it: `pip install -r requirements.txt`, then `python noisy.py --config config.json`.

## Usage

```
noisy --config config.json                         # run until Ctrl-C
noisy --config config.json --timeout 300 --stats   # five minutes, then a summary
noisy --config my-config.json --validate-config    # check a config file, no traffic
noisy --config config.json --log-format json --log-file noisy.log
```

| Option | What it does |
| --- | --- |
| `--config FILE` | the JSON configuration file (required) |
| `--timeout SECONDS` | stop after this many seconds |
| `--log LEVEL`, `-q`, `-v` | how much to log: a level name, only warnings and errors, or debug |
| `--log-format FORMAT` | `text` (readable lines, the default) or `json` (one JSON object per line) |
| `--log-file FILE` | also write the log to a file, rotated at 10 MiB |
| `--validate-config` | check the configuration and exit, without any network activity |
| `--dry-run` | print the effective configuration and exit, without any network activity |
| `--stats` | print run statistics when the crawl ends |

The log goes to standard error. Exit codes: `0` for a clean run, `1` for a configuration or runtime error, `2` for a command-line usage error.

## Configuration

The bundled `config.json` is a working example.

| Key | Meaning |
| --- | --- |
| `root_urls` | where crawling starts |
| `blacklisted_urls` | optional: a URL that contains one of these strings is never visited |
| `user_agents` | one is picked at random for each request |
| `max_depth` | how many pages are visited from one root URL before moving to the next |
| `min_sleep`, `max_sleep` | the pause after each page, a random number of seconds between the two |
| `timeout` | how long to run, in seconds, or `false` to run until stopped |
| `allowed_domains` | optional: visit only these domains and their subdomains |

## Safety

Noisy only talks to the public web over `http` and `https`. It refuses localhost and private addresses (also after redirects and DNS changes), honors `robots.txt` and HTTP 429, verifies TLS certificates, ignores proxy environment variables, stores no cookies, and removes query strings and credentials from its logs. The full model and its limits are in [SECURITY.md](SECURITY.md).

## Docker

```
docker build -t noisy .
docker run --rm -it noisy
```

The image runs as a non-root user and needs no privileges and no writable filesystem, so it can be locked down:

```
docker run -d --rm --read-only --cap-drop ALL --security-opt no-new-privileges noisy
```

Options go after the image name. To use your own configuration, mount it read-only:

```
docker run --rm -it -v "$PWD/my-config.json:/config/config.json:ro" noisy --config /config/config.json
```

`compose.yaml` has the same hardened settings: `docker compose up --build`, and add `--scale noisy=3` for more noise. The image builds for `linux/amd64` and `linux/arm64`, and with `--platform` for 32-bit ARM (older Raspberry Pi models).

## Development

```
pip install -e ".[dev]"
ruff check . && ruff format --check .
python -m pytest --cov=noisy
```

The tests never touch the real network. CI runs them on Python 3.11–3.14, together with a package build, a dependency audit and Docker builds.

### Dependencies

`pyproject.toml` declares the dependencies. The `requirements*.txt` files are lock files generated from it with [pip-tools](https://pip-tools.readthedocs.io/), with exact versions and hashes, and they are what CI and the Docker image install. Do not edit them by hand: after changing a dependency, rerun the `pip-compile` command in the header of each file. Dependabot proposes updates every week, and CI audits the lock files with `pip-audit`.

## More

- [docs/reference.md](docs/reference.md): logging, run statistics, crawler behavior, Docker notes, architecture, dependency locking
- [SECURITY.md](SECURITY.md): the security model and how to report a vulnerability
- [examples/README.md](examples/README.md): running Noisy as a systemd service or as several containers

## License

[GPL-3.0](LICENSE). Copyright (C) 2026 Kyrylo Pikhno.

Noisy was inspired by [noisy](https://github.com/1tayH/noisy) by Itay Hury, by RandomNoise and by [web-traffic-generator](https://github.com/ecapuano/web-traffic-generator). It began in December 2026 as a fork of the first and has been rewritten since. What remains of the original, mainly the lists in `config.json`, is Copyright (C) 2018 Itay Hury and contributors, under the same license.
