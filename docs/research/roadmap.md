# Roadmap: end-to-end tests for telemetry delivery

_Status: proposal, 27 December 2026. Nothing in this document is implemented. It consolidates the
recommendations of [telemetry-validation.md](telemetry-validation.md) (the evidence and sources are
there) and adds one step that report did not have: the throwaway prototype described in
[proof-of-concept.md](proof-of-concept.md). All effort figures, scores and thresholds are estimates
made without a prototype. Licensing remarks are a reading of the facts, not legal advice._

## 1. Summary

Turn the project from a traffic-noise crawler into a small command-line tool that proves telemetry
is still being delivered: after a deployment or a collector upgrade it sends a handful of tagged
synthetic events through the user's own pipeline, checks that they became queryable in the backend
in time, and returns a report and an exit code.

- **What the evidence supports:** a narrow CLI utility for platform and observability engineers,
  starting with logs into Grafana Loki through the user's own agent or collector.
- **What it does not support:** a "platform" with a web dashboard, five integrations and AI
  diagnostics. Demand for a dedicated tool is unmeasured, and the closest commercial precedent
  (Tracetest) was discontinued in October 2024.
- **Order of work:** prototype first, then problem interviews, then the roadmap. Every stage has a
  stop condition.

| Stage | Purpose | Estimate (person-days) | Gate to continue |
|---|---|---|---|
| P. Proof of concept | Show the differentiation works on a local stack | 2.5–3 | PoC exit criteria ([proof-of-concept.md](proof-of-concept.md)) |
| 0. Decisions and hygiene | Clear the ground: docs branch, ADRs, version, security contact | 2.5 | — |
| 1. Behaviour-preserving refactors | Make the request path and address policy reusable | 7.5–8.5 | M0: problem interviews |
| 2. MVP core | Journal, scenario, emitters, Loki verifier, report, subcommands | 29–32 | Technical MVP criteria |
| 3. First release | Demo stack, crawler removal, rename, licence, release pipeline | 13–14 | M1, then M2 and M3 |
| 4. Adoption surface | JUnit/Markdown, split emit/verify, calibration, OTLP, GitHub Action | 8.5–12 | M3 |
| 5. Alert path | Routing drill, full-path drill for log alerts, coverage report | 13–16 | M4 |
| 6. Extensions | More backends, traces, triage, MCP, each behind its own trigger | per item | Trigger per item |

Stages P, 0 and 1 are useful whatever happens next, including a return to the lab traffic
generator recommended in [product-modernization.md](product-modernization.md).

## 2. Product vision

**One sentence.** A command-line tool that, in an authorized environment, sends a small number of
tagged events along the same path the application's telemetry takes, keeps a ground-truth journal
of every event sent, compares the journal with what can actually be queried in the backend after a
deadline, and produces a report with an exit code.

**Positioning.** "End-to-end tests for your telemetry and alerts." Synthetic monitoring answers
"does the application work for the user?"; this tool answers "would we have found out if it did
not?". The honest promise is "you find out sooner", not "you will not lose data".

**What is unique is the combination, not any single capability:**

| Property | Why neighbours do not have it |
|---|---|
| Tests the application's path, not the backend's | The Grafana canaries send their own stream with their own content and are aimed at the cluster operator. Loki Canary can travel through the log agent, but the Helm chart's default pushes straight to Loki (details in [proof-of-concept.md](proof-of-concept.md), section 8) |
| One process, no server, no database | The comparable systems are in-house platforms or need a server and storage |
| An "expected versus observed" journal as an artifact | It can be attached to a pull request or handed to an auditor or an agent |
| The report names the proven segment | Vendor "Test" buttons and Watchdog alerts prove one link and do not say which links stayed unproven |
| Several backends and vendors in one report (later) | Each vendor solves this inside its own stack |

**Where an event is injected decides what a pass proves**, and every report must say so:

| Injection point | A passing check proves | It does not prove | Phase |
|---|---|---|---|
| Directly into the backend API | Backend, network and keys work | Anything about the user's pipeline | MVP, as the control group |
| In the environment: a line on stdout or in a file, or OTLP to the local collector | Agent, parsing and drop rules, tenant routing, backend | The application's own instrumentation | MVP (stdout), phase 4 (OTLP) |
| Through the application: an HTTP request carrying `traceparent` | Instrumentation, SDK, sampling, pipeline, backend | Paths the request did not touch | Phase 6 |

The main demonstration combines the first two rows: direct delivery is green, pipeline delivery is
red, so the pipeline is broken and the backend is not.

**Name.** The project needs a new distribution, import-package and command name before the first
release: `noisy` is taken on PyPI by an unrelated package, "noise" is what this audience fights,
and "monitor your monitoring" already means heartbeat and dead-man's-switch services. This document
uses `<name>` as a placeholder.

**Non-goals.** No web dashboard, no hosted control plane, no free-form AI diagnostics, no attack
simulation, no target discovery or scanning, no paging of humans by default, and nothing sent to a
system that is not on the user's explicit target allowlist.

## 3. Users and use cases

| Priority | User | Job for the tool |
|---|---|---|
| 1 (wedge) | Platform or observability engineer on self-hosted Loki with Alloy or an OpenTelemetry Collector | Deployment gate; regression check after an agent or collector upgrade; scheduled check for a rarely-written source |
| 2 | SRE who owns on-call routing | Routing drill after an Alertmanager change (phase 5) |
| 2 | Detection engineer on a self-run log stack | Regular proof that a log source reaches storage |
| 3 | Developer working with an AI coding agent | The agent changes instrumentation, runs a scenario and reads the JSON verdict (phase 4) |
| — | Product analyst, data engineer | Out of focus: a separate market with a different buyer |
| — | Compliance | Receives the report from an engineer; not the adopter |

## 4. Architecture

A single run-to-completion process: read the scenario, emit events, wait, compare, exit. Scheduling
is done by an external scheduler (cron, a Kubernetes CronJob, a CI schedule) that runs the same
command. There is no server, database, agent or web interface in the product.

```
scenario + targets ──► validate / plan        (no network, no DNS)
                           │
                           ▼
        emit ──► ground-truth journal (JSONL) ──► verify ──► report ──► exit code
          │                                        │
   stdout · Loki push · (OTLP)             backend query: Loki first, others on demand
```

| Component | Responsibility | Basis in today's code | Key decision |
|---|---|---|---|
| Scenario and targets | What to send, where, what to expect and by when; target aliases, environment, limits, secret references of the form `env:NAME` | Conventions of `validate_config`: first error, no echo of values | An unknown key is an error; `schema_version` is present; literal secrets are rejected |
| Destination policy | Decides whether a (host, resolved address, port) triple is allowed | `noisy/security.py`, `noisy/http_client.py` | Two implementations: public-only and explicit allowlist; an empty allowlist denies everything; link-local and metadata addresses are denied unless listed explicitly |
| Request function | Method, headers, JSON body, per-call timeouts and an overall deadline, strict size cap, 429 and Retry-After | Request path in `noisy/crawler.py` | Exceeding the cap, or a redirect on a request that carries keys, is an error; the User-Agent names the tool |
| Ground-truth journal | One record per emitted event: `run_id`, `event_id`, sequence number, wall-clock and monotonic time, emit outcome | None; only `format_timestamp` and the `json.dumps` settings are reused | Written outside `logging`, never redacted; a write error stops the run |
| Emitters | Send an event along the chosen path with mandatory marking | None | The event identifier never becomes a stream label or a metric label |
| Verifiers | One batched query per poll cycle, by `run_id`; poll until the deadline with back-off | Deadline and Retry-After handling from `noisy/crawler.py` | Latency is measured on the tool's own clock; the query window has a margin |
| Matcher | Gives every event exactly one state | The pattern of `noisy/stats.py` | States: found, late, missing, duplicate; extra records are reported as unexpected |
| Report | Text and JSON; later JUnit and Markdown | Output discipline: report on stdout, log on stderr | The report names the proven segment, the exact queries and a filter expression that excludes synthetic data |
| Diagnostics | The tool's own operational log | `noisy/logs.py`, unchanged | Fail-soft behaviour stays here only |

**Event states and thresholds.** The definitions follow the existing canaries. Defaults: a soft
threshold of 60 seconds (after it an event is late) and a deadline of 5 minutes (after it an event
is missing), both overridable per target. A deployment gate therefore takes minutes, not seconds.
"Missing" always means "not found by the deadline". Duplicates are reported with a per-backend
caveat, because Loki itself drops exact duplicates.

**Identifier placement.** Stream labels stay static (tool, environment, scenario). The event
identifier goes into the log line body, or into structured metadata where the backend supports it.
For metrics no identifier is used at all: the check is a counter delta on fixed labels. For traces
the identifier is the trace ID.

**Exit-code contract** (fixed before the first release, because CI and agents depend on it):

| Code | Meaning | Difference from today |
|---|---|---|
| 0 | All expectations met | — |
| 1 | Monitoring failed the check: missing events, or late or duplicate events beyond tolerance | Today 1 means any error |
| 2 | Command-line usage error | Unchanged |
| 3 | Invalid scenario or targets file | Today mixed into 1 |
| 4 | Check not completed: backend unreachable, authorization refused, truncated response, interruption, journal write error | Today an interrupted run exits 0 |

**Technology choices.** One rule: the core must not grow beyond today's five distributions.

| Question | Decision | Revisit when |
|---|---|---|
| Language | Python 3.11+, as today | A rewrite does not pay off; the container image covers the lack of a static binary |
| HTTP client | `requests` and `urllib3`, already hardened in the project | Streaming reads are needed |
| Concurrency | One thread, backends polled in turn | A scenario has more than two backends: `ThreadPoolExecutor` |
| CLI | `argparse` | Not before 1.0 |
| Scenario format | TOML and JSON from the standard library, dataclasses with explicit validation, a published JSON Schema | Interviewees ask for YAML: add it as an extra |
| Storage | Files: JSONL journal and JSON report | Coverage reporting outgrows files: SQLite |
| OTLP | Phase 4: hand-written OTLP/JSON, addressed to the user's collector | An endpoint accepts only protobuf: `opentelemetry-proto` as an extra |
| Reports | Text and JSON; then JUnit XML and a Markdown job summary | CTRF on request |
| Distribution | PyPI through Trusted Publishing, run with `uvx`, image on GHCR | Single-file builds later |
| GitHub Actions | A composite action in a separate repository | — |
| MCP | Outside the core; later an optional extra over stdio | A confirmed request |
| Extensions | Adapters in-tree behind a small protocol | The first third-party adapter: entry points |

## 5. Safety model

The crawler held no keys and refused every internal address. The new tool holds write and read keys
and goes into the internal network on purpose, so the threat model is inverted.

- **Explicit targets only.** Targets are aliases in a separate file; an empty allowlist denies
  everything; the connect-time peer check is kept.
- **Production needs two consents.** A target marked `environment = "production"` is rejected
  unless consent is given both in the scenario and by a flag; new scenarios go through `plan` first.
- **Keys stay out of every output.** Secrets are references to environment variables; redaction is
  by value; write and read keys are separate; a redirect on a request that carries keys is an error.
- **Synthetic data is always marked.** The marker cannot be switched off; the report prints the
  filter expression that excludes it; a separate tenant or short-retention stream is recommended.
- **Volume is capped.** Limits per run on event count, size, rate (no more than one event per
  second by default) and number of queries; one batched query per poll cycle.
- **Nobody is paged by default.** The MVP has no alerting features; phase 5 drills require a drill
  label and a confirmed non-paging route.
- **No false confidence.** A passing direct-delivery check is labelled "backend only"; coverage is
  reported as counts over declared scenarios, never as a single percentage.

## 6. Stage P: proof of concept

A throwaway prototype, built before any roadmap work, that validates the differentiation on a local
Docker Compose stack with Loki and Grafana Alloy. The design, the experiment matrix and the exit
criteria are in [proof-of-concept.md](proof-of-concept.md).

| Branch | PR title | Scope | Acceptance criteria | Est. |
|---|---|---|---|---|
| `spike/telemetry-validation-poc` | Add a throwaway telemetry-validation proof of concept (not for merge) | A `poc/` directory: Compose file, two Alloy configurations, one standard-library Python script, a walkthrough. Nothing under `noisy/` changes | All PoC exit criteria are met and the results are recorded in `docs/research/poc-results.md`, which reaches `master` with PR 0.2; the branch itself is kept for reference and not merged | 2.5–3 |

The prototype also serves as the demonstration shown in the M0 interviews.

## 7. Decisions to take before new code

The project has no tag, no release and no external user, so there is no backward compatibility to
break. These decisions are cheapest now.

| ID | Decision | Recommendation | Recorded in |
|---|---|---|---|
| D1 | The unmerged `docs/improve-documentation` branch | Merge it first, unchanged: it edits the same files as the pivot (README, `pyproject.toml`, Dockerfile labels, a test), so every new PR before it adds conflicts | PR 0.1 |
| D2 | Name and packaging | New distribution, import-package and command name, chosen before phase 3. Criteria: free on PyPI, GitHub and GHCR on the day of the check; neutral category vocabulary (canary, probe, verify, drill); no "noise". No trademark search has been done | ADR in PR 0.2, executed in PR 3.3 |
| D3 | Licence and provenance | Apache-2.0 for the new package after the upstream-derived files are removed and after legal review; if the review is negative, stay on GPL-3.0-only. GPL does not prevent running the tool in CI, but the neighbouring ecosystem is Apache-2.0 and MIT | ADR in PR 0.2, PRs 3.2 and 3.4 |
| D4 | The crawler | Do not carry it into the new package: freeze it, tag its last state, remove it before the release. The tag preserves the fallback direction | Tag and PR 3.2 |
| D5 | Version and first release | Reset `1.0.0` to `0.1.0.dev0` and the maturity classifier to alpha now; tag `v0.1.0` at the end of phase 3 | PR 0.3, PR 3.7 |
| D6 | Scenario format | TOML and JSON in the MVP; YAML decided by the interviews | ADR in PR 0.2, PR 2.5 |

## 8. Implementation phases

Estimates are person-days for one developer who knows the code, tests included, without allowance
for review or idle time. Phases 0–3 are the MVP: 26 pull requests and 52–57 person-days, about
eleven weeks of full-time work. Each pull request is small and independently reviewable.

Ordering rules: first the PRs that change nothing for the user (phases 0 and 1); then code that is
unreachable from the old command (PRs 2.1–2.9); only then the interface switch (PR 2.10) and the
irreversible steps (crawler removal, rename, licence, release). The riskiest PR, 2.1, is
deliberately separate from 1.2: the first changes the shape of the code under the old policy, the
second introduces the new policy on an already-verified shape.

### Phase 0. Decisions and hygiene (4 PRs, 2.5 person-days)

| # | Branch | PR title | Depends on | Est. |
|---|---|---|---|---|
| 0.1 | `docs/improve-documentation` | Update authorship, repository URLs, and documentation structure | — | 0.5 |
| 0.2 | `docs/adr-product-direction` | Record product direction, naming, licence and exit-code decisions as ADRs | 0.1 | 1 |
| 0.3 | `chore/alpha-metadata-and-changelog` | Reset version to 0.1.0.dev0, mark the project as alpha and add a changelog | 0.1 | 0.5 |
| 0.4 | `chore/private-vulnerability-reporting` | Switch vulnerability reporting to private security advisories | 0.1 | 0.5 |

Scope and acceptance criteria:

- **0.1** — The existing branch (9 files, +329/−488). CI is green on Python 3.11–3.14; README is no
  longer than 120 lines; the event-catalogue test reads `docs/reference.md`; no branch diverges from
  `master` after the merge.
- **0.2** — `docs/adr/0001`–`0006` for decisions D1–D6. Each ADR states the decision, the rejected
  options and the consequences; the naming ADR records the date and result of the availability
  check; the licence ADR contains the file-provenance table and a note that legal review is needed.
- **0.3** — `pyproject.toml:7`, `:28` and a new `CHANGELOG.md`. `--version` prints `0.1.0.dev0`;
  the maturity classifier is `3 - Alpha`; `twine check` passes; the changelog has an Unreleased
  section.
- **0.4** — `SECURITY.md:253-256` and a repository setting. `SECURITY.md` no longer suggests a
  public issue; private reporting is enabled (checked by hand and noted in the PR).

### Phase 1. Behaviour-preserving refactors (5 PRs, 7.5–8.5 person-days)

| # | Branch | PR title | Depends on | Est. |
|---|---|---|---|---|
| 1.1 | `refactor/extract-request-path` | Extract the guarded request path from Crawler into noisy.request | 0.1 | 3 |
| 1.2 | `refactor/destination-policy-object` | Introduce a DestinationPolicy object with the existing public-only behaviour | 1.1 | 2–3 |
| 1.3 | `test/shared-test-support` | Move reusable test fixtures into tests/support | 0.1 | 1 |
| 1.4 | `refactor/injectable-clock-and-sleep` | Inject clock and sleep into the request path | 1.1 | 1 |
| 1.5 | `chore/setuptools-package-discovery` | Switch setuptools to package discovery | 0.3 | 0.5 |

Scope and acceptance criteria:

- **1.1** — The functions at `noisy/crawler.py:133-300`, `:327-430` and `:681-700` move into a
  module and `Crawler` delegates to it. There are still 457 tests and no assertion changes (only
  import paths and monkeypatch targets); coverage stays at or above 90%; CLI output and the set of
  log events on a reference run are unchanged.
- **1.2** — The boolean flag becomes a policy object in `security.py` and `http_client.py`; pool
  classes are built by a factory. The 94 security tests pass with unchanged assertions; the CI smoke
  test is still refused for 127.0.0.1; no new CLI or configuration parameters.
- **1.3** — `LocalSite`, `strict_json`, `fresh_root_logger`, `no_dns`, `addrinfo` and the
  subprocess driver move to `tests/support`. The number of tests is unchanged; both pytest and
  `unittest discover` pass.
- **1.4** — Clock and sleep are passed as parameters. Waiting and Retry-After tests run without
  real sleeping; default behaviour is unchanged.
- **1.5** — `pyproject.toml:53-56`. The list of files in the wheel is identical; the build job is
  green.

### Phase 2. MVP core (10 PRs, 29–32 person-days)

Start this phase only after milestone M0. Until PR 2.10 the new code is unreachable from the
existing command, so every PR can be merged without changing the crawler's behaviour. PRs 2.3, 2.4
and 2.6 do not depend on the request-path refactor and can run in parallel with phase 1.

| # | Branch | PR title | Depends on | Est. |
|---|---|---|---|---|
| 2.1 | `feat/allowlist-destination-policy` | Add an explicit allowlist destination policy that denies by default | 1.2 | 4–5 |
| 2.2 | `feat/request-post-and-strict-limits` | Support POST, per-call headers and timeouts, strict body cap and per-target CA bundle | 1.1, 1.2 | 3 |
| 2.3 | `feat/secret-references-and-redaction` | Add env-based secret references and value-based redaction | 0.1 | 2 |
| 2.4 | `feat/ground-truth-journal` | Add an append-only ground-truth journal in JSONL | — | 2 |
| 2.5 | `feat/scenario-and-target-schema` | Add scenario and target schema with validate and plan | 2.3 | 3 |
| 2.6 | `test/fake-loki-backend` | Add a scripted fake Loki backend for hermetic tests | 1.3 | 2 |
| 2.7 | `feat/emitters-stdout-and-loki-push` | Add stdout and Loki push emitters with mandatory synthetic marking | 2.1, 2.2, 2.4, 2.5, 2.6 | 3 |
| 2.8 | `feat/loki-verifier-and-matcher` | Add a Loki verifier with found, late, missing and duplicate classification | 2.6, 2.7 | 5–6 |
| 2.9 | `feat/report-and-exit-codes` | Add text and JSON run reports with exit codes 0-4 | 2.8 | 2–3 |
| 2.10 | `feat/cli-subcommands` | Add validate, plan and run subcommands and keep crawl as a legacy command | 2.5, 2.9 | 3 |

Scope and acceptance criteria:

- **2.1** — Names matched on label boundaries, CIDR ranges, ports; an empty list denies everything;
  link-local and metadata addresses need their own explicit entry; the connect-time address check
  is kept. A mirror test suite at least as large as today's in every category: a DNS answer swapped
  to an address outside the list is rejected at connect time; a redirect to a host outside the list
  is rejected; 169.254.169.254 is rejected even under a wide CIDR; with an empty list no socket is
  created.
- **2.2** — An extension of the request function from PR 1.1. POST with JSON and headers works
  against the fake server; exceeding the body cap is an error, not truncation; a 3xx answer to a
  request that carries keys is an error; the target's `ca_bundle` and `proxy` work while environment
  variables are still ignored; `SECURITY.md` is updated in the same PR.
- **2.3** — `env:NAME` references; redaction by the value of loaded secrets; vendor header names.
  An end-to-end test with planted secrets finds them in none of stdout, stderr, the log file, the
  journal and the report; `DD-APPLICATION-KEY`, `x-honeycomb-team` and a `glsa_…` token are
  redacted; `run_id`, `event_id`, `trace_id` and `traceparent` survive; a literal secret is
  rejected.
- **2.4** — A separate writer that bypasses `logging`. Each record has `schema_version`, `run_id`,
  `event_id`, a sequence number, both clock readings and the emit outcome; a write error ends the
  run with code 4; the same seed yields the same identifiers; the file is neither rotated nor
  redacted.
- **2.5** — TOML and JSON; dataclasses; a JSON Schema; an `environment` field; volume limits. An
  unknown key gives code 3 and a first-error message without echoing the value; `plan` prints
  targets, event count and size and the deadlines, opens no socket and makes no DNS query; a target
  with `environment = "production"` is rejected until consent is given both in the scenario and by
  a flag.
- **2.6** — An extension of `LocalSite`: POST, routes, visibility scripts. Push and `query_range`
  are supported; the scripts "immediately", "after N seconds", "never" and "twice" are
  deterministic under an injected clock.
- **2.7** — Two emitters; rate and size limits. Every record carries the tool marker, `run_id`,
  the scenario name and `event_id`; the marker cannot be disabled; `event_id` never appears in
  stream labels (a test parses the push body); the default rate is at most one event per second;
  the User-Agent names the tool and its version.
- **2.8** — One `query_range` per poll cycle, by `run_id`; a window with a margin; back-off. On
  the fake backend: "immediately" gives found, arrival after the soft threshold gives late, "never"
  gives missing at the deadline, "twice" gives duplicate, a foreign record gives unexpected; every
  event gets exactly one state; 429 honours Retry-After; a truncated response and an authorization
  failure give code 4, not missing; the number of queries per run is bounded and reported.
- **2.9** — The report and the exit-code contract. The JSON report schema is versioned; the report
  names the proven segment, the exact queries and the expression that excludes synthetic data; an
  interruption gives code 4; the report goes to stdout and diagnostics to stderr.
- **2.10** — `argparse` subcommands; the old `--config` invocation maps to `crawl`. The old
  invocation works as before and prints one deprecation line on stderr; `run` passes end to end
  against the fake backend in a subprocess test; `--help` lists the subcommands.

### Phase 3. First release (7 PRs, 13–14 person-days)

| # | Branch | PR title | Depends on | Est. |
|---|---|---|---|---|
| 3.1 | `ci/loki-integration-and-demo-stack` | Add a real-Loki integration job and a seeded-fault demo stack | 2.10 | 3 |
| 3.2 | `refactor/remove-legacy-crawler` | Remove the legacy crawler, bundled config and crawl-only tests | 2.10, D4 | 2 |
| 3.3 | `chore/rename-distribution` | Rename the distribution, import package and console script | 3.2, D2 | 1–2 |
| 3.4 | `chore/licence-and-spdx-headers` | Apply the licence decision and add SPDX headers | 3.2, D3 | 1 |
| 3.5 | `chore/container-run-to-completion` | Make the container image and compose file run-to-completion | 3.3 | 2 |
| 3.6 | `docs/threat-model-and-quickstart` | Rewrite the SECURITY.md threat model and add a five-minute quickstart | 3.1, 3.5 | 2 |
| 3.7 | `ci/release-workflow` | Add a tag-triggered release with PyPI Trusted Publishing, GHCR image and SBOM | 3.3, 3.4, 3.5, 3.6 | 2 |

Scope and acceptance criteria:

- **3.1** — A Loki container in CI; a Compose stack with an agent and a switchable drop rule. The
  healthy stack gives code 0; the stack with the drop rule gives code 1 while direct delivery is
  green; a nightly job completes 50 healthy runs without a false missing and finds every seeded
  fault in 20 runs out of 20.
- **3.2** — The last crawler state is tagged before the merge. The tag exists (a manual
  precondition, linked in the PR); the package has no `crawler.py`, `links.py`, `robots.py`,
  `stats.py`, `config.json` or `examples/systemd`; coverage of the remaining code is at or above
  90%; `git blame -C -C -C` finds no line older than the fork in the package files.
- **3.3** — As decided in the naming ADR. Installing the built wheel gives a command with the new
  name; the old name does not appear in output, image labels or documentation; the name is free on
  PyPI on the day of the PR.
- **3.4** — As decided in the licence ADR: Apache-2.0 or the existing GPL-3.0-only. Every source
  file has an SPDX header; `LICENSE` and the licence field in `pyproject.toml` agree; the
  file-provenance table is attached; the provenance line in the README matches what is still
  shipped; if the licence changes, the PR links the legal opinion.
- **3.5** — `ENTRYPOINT` is the new command with no default configuration; Compose has no restart
  policy and has a volume for the journal and report; the smoke tests are rewritten.
  `docker run <image> --version` works; `plan` needs no network in the container; the process runs
  as UID 65532; a smoke test checks the refusal under an empty target list.
- **3.6** — A threat model for a tool that holds keys; a quickstart; an example post-deployment
  workflow. `SECURITY.md` describes the target list, keys, blast radius and what the tool does not
  do; the quickstart is reproduced by a CI job from a clean clone; README stays within 120 lines.
- **3.7** — A workflow triggered by a tag. A trial publication to TestPyPI succeeds; the tag
  `v0.1.0` yields a wheel and sdist on PyPI, an image on GHCR with a digest, an SBOM and signed
  artifacts, and a changelog entry.

### Phase 4. Adoption surface (6 PRs, 8.5–12 person-days)

Runs right after the release, while the M2 and M3 signals are collected. It adds no new backend.

| # | Branch | PR title | Depends on | Est. |
|---|---|---|---|---|
| 4.1 | `feat/junit-and-markdown-reports` | Add JUnit XML and Markdown summary report formats | 2.9 | 1–2 |
| 4.2 | `feat/split-emit-and-verify` | Add separate emit and verify commands with journal hand-off | 2.10 | 2 |
| 4.3 | `feat/calibrate-thresholds` | Add a calibrate command that measures time-to-queryable | 2.8 | 1–2 |
| 4.4 | `feat/otlp-http-json-log-emitter` | Add an OTLP/HTTP JSON log emitter for a user-owned collector | 2.7, 3.1 | 3 |
| 4.5 | `feat/composite-github-action` (separate repository) | Publish a composite GitHub Action that wraps run | 3.7, 4.1 | 1–2 |
| 4.6 | `docs/agents-md-and-skill` | Add AGENTS.md and an agent skill for plan, run and report | 4.1 | 0.5–1 |

Scope and acceptance criteria:

- **4.1** — Two formats on top of the JSON report. JUnit has one testcase per expectation;
  Markdown is written to `$GITHUB_STEP_SUMMARY` when the variable is set and stays under 1 MiB.
- **4.2** — Emit from inside the cluster, verify from CI. `emit` in one process and
  `verify --journal` in another give the same report as `run`; an incompatible journal schema
  version gives code 3.
- **4.3** — A measurement on a healthy stack. The command makes N runs and prints the median, the
  95th percentile, the maximum and suggested thresholds; it does not change configuration itself.
- **4.4** — Hand-written OTLP/JSON with no dependencies. An integration job with an OpenTelemetry
  Collector in front of Loki finds the event by attribute; an endpoint outside the target list is
  rejected; the documentation says that Elasticsearch's own intake requires protobuf.
- **4.5** — A root `action.yml`. The example is pinned by SHA; secrets are masked; the job summary
  is filled in; codes 1, 3 and 4 give different messages; the action works on Ubuntu and macOS
  runners.
- **4.6** — Instructions for AI agents. `plan` is the first step in the skill; the exit codes and
  the JSON schema are described; a trial agent run on the demo stack is recorded in the PR.

### Phase 5. Alert path (5 PRs, 13–16 person-days)

Opens only after milestone M3. It is limited to the sub-scope the research found tractable: alerts
on log patterns, Alertmanager routing and a receiver check. Metric alerts on production labels are
excluded, because a series with production labels can page a real person, and a cloned rule no
longer proves that the original works.

| # | Branch | PR title | Depends on | Est. |
|---|---|---|---|---|
| 5.1 | `feat/alertmanager-routing-drill` | Add an Alertmanager routing drill with a non-paging guard | 2.1, 2.9 | 3–4 |
| 5.2 | `test/alerting-integration-stack` | Add a Loki ruler, Prometheus and Alertmanager integration stack | 3.1 | 1–2 |
| 5.3 | `feat/log-alert-full-path-drill` | Add a full-path drill for log-pattern alert rules | 5.1, 5.2 | 5–6 |
| 5.4 | `feat/alert-coverage-report` | Add an alert coverage report with proof expiry | 5.3 | 3 |
| 5.5 | `docs/alert-drill-safety-guide` | Document non-paging drill patterns and blast radius | 5.1 | 1 |

Scope and acceptance criteria:

- **5.1** — POST of a synthetic alert with a drill label; read `receivers[]` and the suppression
  flags. Against a real Alertmanager in CI the expected receiver gives code 0 and any other gives 1;
  without the drill label and a confirmed non-paging route (or a pre-created silence) nothing is
  sent; a silence created by the tool is removed even on interruption.
- **5.2** — Three images totalling about 207 MB. The stack starts as job service containers; the
  job fits the CI time limit.
- **5.3** — Log line, rule, Alertmanager, receiver. A rule takes part only when its owner has
  marked it explicitly; `plan` shows the time budget from the evaluation interval, `for` and
  `group_wait`; both firing and resolution are checked; the report lists the proven segments.
- **5.4** — The denominator comes from `/api/v1/rules?type=alert`. The report always shows counts
  and scope, never a single percentage; a proof older than N days is expired; the list of unproven
  rules is reproducible.
- **5.5** — A guide to safe drills. It describes three non-paging patterns and the cases in which
  a drill must not be run.

Support for Opsgenie ends on 5 April 2027, and teams will be re-laying routing then. Under this
plan the routing drill ships after that date. PR 5.1 depends only on PRs 2.1 and 2.9, so it can be
pulled forward at the cost of departing from the M3 gate; that is an owner decision.

### Phase 6. Extensions, each behind its own trigger

| Branch | PR title | Trigger | Est. |
|---|---|---|---|
| `feat/failure-triage-checks` | Add deterministic failure triage with follow-up checks | At least 20 reports with real misses from external users | 3–4 |
| `feat/elasticsearch-adapter` | Add an Elasticsearch and OpenSearch emitter and verifier | Two independent requests | 4–6 |
| `feat/prometheus-counter-delta-check` | Add a metric delivery check based on counter delta | Two independent requests | 4–5 |
| `feat/trace-probe-traceparent` | Add an HTTP probe with traceparent and a Tempo verifier | A user with an instrumented service who is ready to test | 6–8 |
| `feat/datadog-logs-adapter` | Add a Datadog logs emitter and verifier | Two independent requests and access to a test organization | 5–7 |
| `feat/static-html-report` | Add a self-contained static HTML report | A request for a report for a manager or auditor | 2 |
| `feat/llm-query-synthesis` | Add optional LLM query synthesis with execute-and-check | At least three backends supported and hand-written queries have become a visible cost | 4–5 |
| `feat/mcp-stdio-server` | Add an optional read-only MCP stdio server | Agent users say plainly that the CLI and the skill are not enough | 3–4 |
| `feat/posthog-event-sink` | Add a PostHog event sink adapter | A request from a platform team that also owns product events | 4–5 |
| `feat/seeded-fault-harness` | Add a seeded-fault harness for evaluating AI SRE assistants | Interest from at least one vendor or research group | 4–6 |

### Critical path and parallel work

```
P ─► 0.1 ─► 1.1 ─► 1.2 ─► 2.1 ─┐
                   └────► 2.2 ─┤
     0.1 ─► 2.3 ─► 2.5 ────────┼─► 2.7 ─► 2.8 ─► 2.9 ─► 2.10 ─► 3.1 ─┐
            2.4 ───────────────┤                           └─► 3.2 ─► 3.3 ─► 3.5 ─► 3.6 ─► 3.7 (v0.1.0)
     1.3 ─► 2.6 ───────────────┘                               └─► 3.4 ─────────────────────┘
```

PR 3.6 also needs 3.1. PRs 1.4, 1.5, 0.2, 0.3 and 0.4 are off the critical path.

## 9. What is cut from, or deferred beyond, the MVP

| Proposed capability | Decision | Reason | Moved to |
|---|---|---|---|
| Ground-truth journal and correlation IDs | In | The basis of everything else; cheap | MVP |
| Reproducible scenarios | In | Without a scenario file there is no CI use and no `plan` | MVP |
| Missing, late and duplicate detection | In, for Loki | Duplicates with a caveat: Loki will not show an exact duplicate | MVP |
| Validation after deployment | In | This is the MVP scenario | MVP |
| GitHub Actions integration | Deferred one step | A `uvx <name> run` step and an exit code are enough for a gate | Phase 4 |
| Five integrations | One in the MVP | Every backend needs its own query adapter | OTLP in phase 4; others in phase 6 on request |
| Coverage reports | Deferred | A meaningful denominator exists only for alert rules | Phase 5 |
| AI diagnostics and recommendations | Cut | The answer cannot be verified and contradicts the promise of reproducible truth | Deterministic triage, phase 6 |
| MCP server | Deferred | JSON and exit codes are enough for an agent; the specification is still moving | Phase 6 |
| Web dashboard | Cut | A server, ports and on-call for one maintainer; no demonstrated demand | Static report, phase 6 |

## 10. Validation milestones

The main metric is repeated CI runs in different organizations, not stars. It is measured without
telemetry built into the tool: by searching public workflows that use the action, an ADOPTERS file,
issues and direct messages.

| Milestone | When | What is measured | Threshold to continue | Stop or pivot condition |
|---|---|---|---|---|
| P. Proof of concept | Before phase 0 ends | The PoC experiment matrix | All PoC exit criteria met | A criterion fails: fix the design or stop before phase 2 |
| M0. Problem interviews | Before phase 2, in parallel with phases 0–1 | 10–12 conversations with platform and detection engineers on their own Loki or OpenTelemetry Collector | At least 5 of 10 describe a silent telemetry loss or an alert that did not fire in the past year, and at least 3 already keep a home-made check or would run one in CI | Fewer than 3 of 10 confirm the problem: do not start phase 2; use phases 0–1 for the lab generator or keep the project as a portfolio piece |
| M1. Technical MVP | End of phase 3 | Reliability on the demo stack and time to first run | 50 healthy runs without a false missing; 20 of 20 for each seeded fault; first verdict within five minutes of cloning | The false-positive threshold is not reached: delay the release until calibration; if it is unreachable on real Loki, reconsider the gate idea in favour of a periodic canary |
| M2. First external runs | 30 days after `v0.1.0` | External runs on people's own stacks | At least 3 people outside the author's circle ran the tool and gave feedback; at least 1 reproducible bug report | Zero external runs: change the pitch once and re-measure at M3; write no new features |
| M3. Repeat use | 90 days after `v0.1.0` | Weekly runs in CI | At least 3 independent organizations or repositories run it weekly; at least 1 unsolicited integration request | None: freeze feature work, do not open phase 5, maintain it as a small utility and weigh a return to the lab generator from the saved tag |
| M4. Community | 6 months after release | Breadth of use and contribution | At least 5 organizations weekly; at least 2 outside authors with merged PRs; at least 1 adapter requested by two independent users | Not reached: stay a small, sharp tool; do not open phase 6; do not release 1.0 |
| M5. Commercial check | 12 months after release | Willingness to pay for a hosted layer | At least 300 stars and 10 organizations weekly; a waiting list for hosted history with at least 20 sign-ups from different organizations before any service code is written | Not reached: start no commercial work; the project stays an open tool and a source of reputation |

Stopping does not mean losing the work. A negative M0 costs about ten person-days of refactors and
hygiene that any future of the project needs. A negative M3 leaves a working utility with a
release, clean code provenance and a safe HTTP core on which the lab generator can be built.

## 11. Main risks

| Risk | Likelihood and impact | Mitigation and early signal |
|---|---|---|
| No demand: passive checks and a script are enough for most teams | High; it devalues phases 2–5 | The PoC and the M0 interviews before phase 2; thresholds at M2 and M3 |
| False "missing" verdicts caused by indexing delay | High; critical for a CI gate | The late state, calibration, per-target thresholds, the "50 runs without a false positive" gate |
| A bug in the new address policy opens the internal network or leaks keys | Medium; severe | Separate PRs 1.2 and 2.1, a mirror test suite, deny by default, private vulnerability reporting |
| A vendor ships the same thing as a feature of its own stack | Medium; narrows the niche to multi-vendor setups | Stay on the seams between vendors and on self-hosted operation |
| Synthetic data pollutes dashboards, costs money or wakes people | Medium; one such case closes an organization's doors | Mandatory marker, limits, double consent for production, no paging by default |
| Scope creep (five backends, dashboard, AI) | High: it is built into the original proposal | Triggers for phase 6; "a new backend after two independent requests" |
| One maintainer for a tool that holds keys | Medium | Few dependencies, signed releases, small code size; a second maintainer as an M4 goal |
| Unclear rights to the code when changing the licence | Medium | Remove upstream-derived files before deciding; legal review; GPL remains the fallback |

## 12. Open questions for the owner

1. **Name.** Which name replaces `noisy` (decision D2)? A trademark search is still needed.
2. **Licence.** Will a legal review of the provenance facts be commissioned before PR 3.4
   (decision D3)?
3. **Opsgenie window.** Should PR 5.1 be pulled ahead of the M3 gate to be ready before
   5 April 2027?
4. **Scenario format.** Is YAML required by the target audience? Ask at M0.
5. **Emitting "as the application".** In Kubernetes a Job in the same namespace does not carry the
   application's pod labels, so rules scoped to those labels would not apply to it. The PoC does
   not answer how the tool should inject events so that the application's own rules apply; the
   options (a labelled Job, writing to the application container's stdout, an application-provided
   hook) should be explored in the M0 interviews before PR 2.7 is designed.
