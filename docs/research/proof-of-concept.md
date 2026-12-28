# Proof of concept: one run that tells a broken pipeline from a broken backend

_Status: design only, 27 December 2026. Nothing described here has been built or run. The
configuration snippets were written against the current Grafana documentation and have not been
executed; section 13 lists what must be confirmed first. Effort figures and pass thresholds are
estimates. Context: [roadmap.md](roadmap.md), [telemetry-validation.md](telemetry-validation.md)._

## 1. What the prototype has to prove

The roadmap commits about eleven weeks to an MVP. Before that, a throwaway prototype of two to
three days should show that the product's claimed difference is real on a running stack, and give
the problem interviews something to look at.

| # | Claim to demonstrate | Shown by |
|---|---|---|
| C1 | One run-to-completion command can emit tagged events, verify their arrival and return a verdict, a JSON report and an exit code that CI can act on | E1, E5 |
| C2 | Sending the same run by two paths, directly to Loki and through the collector, localizes a fault: "backend healthy, pipeline broken" | E2, E4 |
| C3 | Missing and late events are told apart reliably, with no false alarms on a healthy stack | E1 repeated, E3 |
| C4 | A fault scoped to the application's log stream is caught by this tool and not by Loki Canary running through the same collector | E6 |

The prototype does not test demand. Only the interviews (milestone M0) can do that.

## 2. Scope

**In:** a local Docker Compose stack with Loki and Grafana Alloy; synthetic events with unique
correlation IDs; direct and collector-based delivery; found, late and missing classification;
three seeded faults; a PASS/FAIL verdict; a JSON report and a ground-truth journal; exit codes.

**Out:** scenario and target files, the allowlist policy, secrets, real credentials, duplicates as
a seeded experiment, OTLP, alerting, any backend other than Loki, Kubernetes, packaging, tests,
and any change to the `noisy` package. The script is disposable and is not the start of the
product code.

## 3. Environment

```
host                                  Docker Compose project "tvpoc" (loopback ports only)
┌──────────────────────┐
│ tvpoc.py run         │── direct ──────────────────────────────► Loki :3100
│                      │                                            ▲
│                      │── append ─► logs/app/app.log ─► Alloy ─────┘
│                      │             (bind mount)        tail → process → write
│                      │◄─ query_range ──────────────────────────── Loki
└──────────────────────┘
        optional control: loki-canary ─► logs/canary/canary.log ─► same Alloy pipeline
```

Layout, on a branch that is not merged (`spike/telemetry-validation-poc`):

```
poc/
  compose.yaml
  alloy/healthy.alloy        # tail, parse, forward
  alloy/fault-drop.alloy     # healthy + one drop rule
  tvpoc.py                   # one file, standard library only, about 250-300 lines
  Makefile                   # up, e1..e6, repeat, down
  README.md                  # five-minute walkthrough
  logs/  out/                # runtime, ignored by git
```

`compose.yaml`:

```yaml
name: tvpoc

services:
  loki:
    image: grafana/loki:3.7.11          # runs the bundled /etc/loki/local-config.yaml
    ports: ["127.0.0.1:3100:3100"]

  alloy:
    image: grafana/alloy:v1.23.0
    command:
      - run
      - --server.http.listen-addr=0.0.0.0:12345
      - --storage.path=/var/lib/alloy/data
      - /etc/alloy/config.alloy
    volumes:
      - ./alloy/${ALLOY_CONFIG:-healthy}.alloy:/etc/alloy/config.alloy:ro
      - ./logs:/var/log/poc:ro
      - alloy-data:/var/lib/alloy/data   # keeps read positions across restarts
    ports: ["127.0.0.1:12345:12345"]
    depends_on: [loki]

  canary:                                # control for experiment E6 only
    profiles: ["canary"]
    image: grafana/loki-canary:3.7.11
    entrypoint: ["/bin/sh", "-c"]
    command:
      - exec /usr/bin/loki-canary -addr=loki:3100 -wait=15s -max-wait=60s >> /var/log/poc/canary/canary.log
    volumes:
      - ./logs/canary:/var/log/poc/canary
    ports: ["127.0.0.1:3500:3500"]
    depends_on: [loki, alloy]

volumes:
  alloy-data:
```

`alloy/healthy.alloy`:

```alloy
local.file_match "app" {
  path_targets = [{
    "__path__" = "/var/log/poc/app/*.log",
    "job"      = "checkout",
    "env"      = "poc",
    "delivery" = "collector",
  }]
}

local.file_match "canary" {
  path_targets = [{
    "__path__" = "/var/log/poc/canary/*.log",
    "name"     = "loki-canary",
    "stream"   = "stdout",
  }]
}

loki.source.file "app" {
  targets    = local.file_match.app.targets
  forward_to = [loki.process.pipeline.receiver]
}

loki.source.file "canary" {
  targets    = local.file_match.canary.targets
  forward_to = [loki.process.pipeline.receiver]
}

// One pipeline for both sources, as a shared agent would have.
loki.process "pipeline" {
  forward_to = [loki.write.loki.receiver]

  stage.json {
    expressions = { level = "level" }
  }

  stage.labels {
    values = { level = "" }
  }
}

loki.write "loki" {
  endpoint {
    url = "http://loki:3100/loki/api/v1/push"
  }
}
```

`alloy/fault-drop.alloy` is the same file with one stage added to `loki.process "pipeline"`, the
kind of cost-saving rule that is easy to merge without noticing what else it removes:

```alloy
  stage.drop {
    expression          = ".*\"level\":\"debug\".*"
    drop_counter_reason = "poc_seeded_fault"
  }
```

Grafana itself is not part of the stack: the prototype talks to the Loki HTTP API directly.

## 4. Synthetic events and the two delivery paths

Each run gets a random `run_id`. Each event is one compact JSON line shaped like an application
log record, so that the collector's parsing and drop rules treat it as they would treat the
application's own output:

```json
{"ts":"2026-12-27T10:00:00.123456Z","level":"debug","service":"checkout","msg":"synthetic probe","synthetic":true,"tool":"tvpoc","run_id":"8f3a2c1e","event_id":"8f3a2c1e-c-002","seq":2,"delivery":"collector"}
```

A run sends ten events per path, alternating `info` and `debug`, at five events per second.
The correlation ID (`event_id`) lives in the line body only and never becomes a stream label.
`"synthetic":true` and `"tool":"tvpoc"` mark every record so it can be filtered out.

| Path | How the event is sent | Stream labels | A pass proves |
|---|---|---|---|
| Direct | `POST /loki/api/v1/push` with a JSON body | `job="checkout"`, `env="poc"`, `delivery="direct"` | Loki accepts writes and serves them back. Nothing about the collector |
| Collector | The line is appended to `logs/app/app.log` and flushed; Alloy tails the file, runs its pipeline and writes to Loki | `job="checkout"`, `env="poc"`, `delivery="collector"`, plus what the pipeline adds | File discovery, tailing, parsing, drop rules, the write endpoint and Loki |

The direct path is the control group. Its only job is to make a collector-path failure
interpretable.

Direct push body ([Loki HTTP API](https://grafana.com/docs/loki/latest/reference/loki-http-api/);
the timestamp is a nanosecond epoch sent as a string):

```json
{"streams":[{"stream":{"job":"checkout","env":"poc","delivery":"direct"},
             "values":[["1798365600123456789","<the event line>"]]}]}
```

## 5. The command

```
python3 tvpoc.py run --loki-url http://127.0.0.1:3100 --log-file logs/app/app.log \
    --events 10 --late-after 10 --deadline 45 --poll-interval 2 --out out [--json]
```

1. **Emit.** For each event, write a journal record first, send the event, then record the
   outcome and the send time on the wall clock and the monotonic clock.
2. **Journal.** `out/<run_id>/journal.jsonl`, append-only, one record per event: `run_id`,
   `event_id`, `seq`, `delivery`, `level`, both clock readings, emit outcome. A write error aborts
   the run.
3. **Verify.** Every `--poll-interval` seconds, one query per path:

   ```
   GET /loki/api/v1/query_range
       ?query={job="checkout",delivery="collector"} |= "8f3a2c1e"
       &start=<run start - 60 s>&end=<now + 5 s>&limit=1000&direction=forward
   ```

   Each returned line is parsed and matched to the journal by `event_id`. Polling stops early when
   every event has been seen, otherwise at the deadline.
4. **Classify.** Latency is the time from emit to the first poll that returned the event, on the
   tool's monotonic clock, so its resolution is the poll interval.

   | State | Rule |
   |---|---|
   | found | First seen within `--late-after` |
   | late | First seen after `--late-after` and before `--deadline` |
   | missing | Not seen by `--deadline` |

   A record seen more than once, or a record with this `run_id` that is not in the journal, is
   counted and reported but has no seeded experiment.

The 10-second and 45-second thresholds suit a local single-binary Loki only. The product defaults
stay at 60 seconds and 5 minutes until they are calibrated on real installations.

## 6. Seeded faults and the experiment matrix

All faults are applied to the prototype's own containers and are undone by the same `make` target.

| ID | Stack state | How it is seeded | Direct path | Collector path | Verdict | Exit |
|---|---|---|---|---|---|---|
| E1 | Healthy | — | 10 found | 10 found | PASS | 0 |
| E2 | Drop rule on the application's content | Recreate Alloy with `ALLOY_CONFIG=fault-drop` | 10 found | 5 found, 5 missing (every `debug` event) | FAIL | 1 |
| E3 | Delivery delayed | `docker compose pause alloy`, start the run, `unpause` 20 seconds later | 10 found | 10 late | FAIL | 1 |
| E4 | Collector down | `docker compose stop alloy` for the whole run | 10 found | 10 missing | FAIL | 1 |
| E5 | Backend down | `docker compose stop loki` | — | — | INCOMPLETE | 4 |
| E6 | E2 with Loki Canary running through the same pipeline | `--profile canary`; read the canary's counters before and after | — | as E2 | FAIL | 1 |

Expected in E6: the canary's `loki_canary_missing_entries_total` stays flat, because its lines do
not match the rule, while `tvpoc` fails the run. For contrast, the same counters are read during
an E4-style outage, where the canary should report missing entries as well. Alloy has to stay
stopped for at least 90 seconds for that reading, because the canary counts an entry as missing
only after `-max-wait`.

One stretch experiment, only if time remains: a relabelling change that renames `job`. The events
reach Loki but the declared query no longer finds them, and a second, wider query
(`{env="poc"} |= "<run_id>"`) lets the tool say "arrived under different labels" instead of
"lost". It previews the deterministic triage feature of the roadmap.

## 7. Verdict, report and exit codes

| Exit | Verdict | When |
|---|---|---|
| 0 | PASS | Every event on every path was found in time |
| 1 | FAIL | At least one event is missing or late |
| 2 | — | Command-line usage error |
| 3 | — | Reserved for an invalid scenario; unused, since the prototype has no scenario file |
| 4 | INCOMPLETE | The check could not be completed: Loki unreachable, a push or query returned an error, the journal could not be written, or the run was interrupted |

Keeping 1 and 4 apart is what makes the command usable as a gate: "your telemetry is broken" and
"I could not check" call for different reactions.

The diagnosis line is derived from the two paths by a fixed table, with no heuristics:

| Direct | Collector | Diagnosis |
|---|---|---|
| all found | all found | Backend and pipeline deliver |
| all found | late or missing | The fault is between the log file and Loki: agent, parsing or drop rules, write endpoint |
| late or missing | any | Loki ingest or query is degraded; the collector result cannot be interpreted on its own |

Text output (illustrative, not captured from a run):

```
run 8f3a2c1e   events: 10 per path   late-after: 10s   deadline: 45s

path       proves                               sent  found  late  missing
direct     Loki ingest and query (backend only)   10     10     0        0
collector  file -> Alloy pipeline -> Loki         10      5     0        5

missing on collector: seq 2 4 6 8 10 (all level=debug)
diagnosis: backend healthy; the collector path is losing events
report: out/8f3a2c1e/report.json
VERDICT: FAIL
```

`out/<run_id>/report.json` (illustrative, abridged):

```json
{
  "schema_version": "poc-1",
  "run_id": "8f3a2c1e",
  "verdict": "FAIL",
  "exit_code": 1,
  "thresholds": {"late_after_s": 10, "deadline_s": 45, "poll_interval_s": 2},
  "paths": {
    "direct": {
      "proves": "Loki ingest and query (backend only)",
      "query": "{job=\"checkout\",delivery=\"direct\"} |= \"8f3a2c1e\"",
      "sent": 10, "found": 10, "late": 0, "missing": 0, "duplicates": 0, "unexpected": 0,
      "latency_s": {"median": 2.0, "max": 2.0}
    },
    "collector": {
      "proves": "file -> Alloy pipeline -> Loki",
      "query": "{job=\"checkout\",delivery=\"collector\"} |= \"8f3a2c1e\"",
      "sent": 10, "found": 5, "late": 0, "missing": 5, "duplicates": 0, "unexpected": 0,
      "latency_s": {"median": 2.0, "max": 4.0}
    }
  },
  "diagnosis": "backend healthy; the collector path is losing events",
  "events": [
    {"event_id": "8f3a2c1e-c-001", "delivery": "collector", "level": "info",
     "state": "found", "latency_s": 2.0},
    {"event_id": "8f3a2c1e-c-002", "delivery": "collector", "level": "debug",
     "state": "missing", "latency_s": null}
  ],
  "exclude_synthetic": "!= \"\\\"tool\\\":\\\"tvpoc\\\"\""
}
```

In CI the command needs no wrapper; a non-zero exit fails the job, and the report is an artifact:

```yaml
- run: make -C poc up
- run: python3 poc/tvpoc.py run --json > report.json
- if: always()
  uses: actions/upload-artifact@<pinned-sha>
  with: { name: telemetry-report, path: report.json }
```

## 8. How this differs from Loki Canary

### What Loki Canary is

[Loki Canary](https://grafana.com/docs/loki/latest/operations/loki-canary/) is a long-running
process that audits a Loki cluster. Once a second by default it writes a line, a timestamp padded
to 100 bytes, and remembers the timestamp. It tails Loki over a WebSocket and compares what comes
back with what it sent. Entries not seen within `-wait` (1 minute) are re-checked by a direct
query, and after `-max-wait` (5 minutes) they are counted as missing. It also re-queries older
entries (spot checks, up to 4 hours back) and compares a `count_over_time` query with the expected
count. Its results are Prometheus counters and histograms on port 3500: missing, out-of-order,
duplicate and unexpected entries, and response latency.

It has two delivery modes. By default it writes to standard output and relies on an agent to ship
the line, so in that mode it does exercise the agent. With `-push` it sends straight to Loki. The
official Helm chart enables the canary as a DaemonSet with
[`lokiCanary.push: true`](https://raw.githubusercontent.com/grafana/loki/main/production/helm/loki/values.yaml),
so a default Helm installation checks Loki's write and read path and bypasses the log agent.

The documentation describes no run-once mode, no pass/fail exit code and no per-run report.

### Side by side

| | Loki Canary | This tool (as prototyped) |
|---|---|---|
| Question it answers | Is this Loki cluster losing or delaying entries? | Did my service's logs still arrive after this change, and if not, where did they stop? |
| Owner of the question | The Loki operator | The team that ships the service or the collector configuration |
| Lifecycle | Daemon, runs forever | One command, exits |
| Result | Prometheus counters; a verdict needs Prometheus, an alert rule and someone to read it | Verdict, exit code, JSON report and journal from the run itself |
| Usable as a CI or deployment gate | Not directly: nothing exits | Yes: exit 0, 1 or 4 |
| What is sent | A timestamp and padding, in the canary's own stream | Lines shaped like the application's records, in the application's stream |
| Which collector rules apply to it | Only those that match the canary's own stream and content | Those that apply to the application's logs |
| How results are read back | The canary's own label selector, mainly over WebSocket tail | The query the team declares, through `query_range` as dashboards and rules use |
| Delivery paths | One per process: stdout or `-push` | Both in the same run, compared |
| Fault localization | None; comparing two canaries means comparing counters in Prometheus by hand | Built in: backend versus pipeline |
| Evidence | Counters over time | A list of every event with its state and latency |
| Long-horizon checks (data lost after flush or compaction) | Yes: spot checks and the metric test | No |
| Backends | Loki only | Loki only in the prototype; backend-neutral by design in the roadmap |
| Maturity | Shipped and maintained by Grafana Labs, enabled by default in the Helm chart | Does not exist yet |

### What each one detects

By construction; experiment E6 is there to confirm the middle rows on a running stack.

| Fault | Loki Canary through the agent | Loki Canary with `-push` (Helm default) | This tool |
|---|---|---|---|
| Loki rejects or loses writes | Yes | Yes | Yes |
| Agent down, or its write endpoint misconfigured | Yes | No | Yes |
| A drop or filter rule that matches the application's content or labels | No | No | Yes |
| A parsing or relabelling change that moves the application's logs to other labels | No | No | Yes |
| The application's log path is no longer collected | No | No | Yes |
| Delay on the application's stream | Only if it is global | No | Yes |
| Data lost hours later, after flush or compaction | Yes | Yes | No |
| Continuous detection between deployments | Yes | Yes | Only if scheduled |

### Why an engineer would choose this tool

- **They need an answer at a specific moment.** After a deployment or a collector configuration
  change they want a command that passes or fails, not a counter to watch.
- **They need the answer for their own stream.** The incidents cited in the research were mostly
  configuration changes and silently failing paths, not a backend outage. A probe that travels in
  its own stream with its own content does not exercise the rules that apply to the application's
  data.
- **They need to know where it broke.** Two paths in one run turn "logs are missing" into "the
  backend is fine, look at the collector".
- **They need evidence.** A report that lists each event and its state can be attached to a pull
  request or an audit record.
- **They do not want more infrastructure.** No Prometheus and alert rules are needed to read the
  result.

### When Loki Canary is the right choice

Use the canary to watch a Loki cluster continuously, to catch loss that appears only after data is
flushed or compacted, and whenever you operate Loki itself. The two are complements: the canary
watches Loki all the time; this tool tests one team's delivery path at a chosen moment.

### The honest caveat

Nothing here is out of the canary's technical reach. Two canaries in the two modes, a Prometheus
server and a script that compares counter deltas would approximate the two-path result, though
still not the application-shaped part. The difference is what is tested (the application's
stream) and how the result is delivered (a verdict from one run). Whether that difference matters
enough for engineers to adopt a separate tool is the open question; the prototype can show the
mechanism, and only the interviews can show the demand.

## 9. Exit criteria and the decision they drive

| Criterion | Threshold |
|---|---|
| E1 repeated 20 times | 20 PASS, no event classified late or missing |
| E2, E3 and E4, five times each | The expected verdict, exit code and per-event states every time |
| E5 | Exit 4, never 1 |
| E6 | The canary's missing-entries counter does not rise during E2 and does rise during E4 |
| Every event in every run | Exactly one state |
| First verdict from a clean clone, images already pulled | Within five minutes, following only `poc/README.md` |
| Size | One script of about 300 lines, no third-party packages |

- **All met:** proceed to phase 0 and use the prototype as the demonstration in the M0 interviews.
- **False late or missing on a healthy stack:** find the cause before any roadmap work. If it
  cannot be removed with sensible thresholds on a local stack, the gate idea is in doubt and a
  scheduled-canary framing should be weighed instead.
- **E6 fails (the canary catches the scoped fault):** the "application-shaped" claim does not hold
  as stated; the difference shrinks to packaging and the direction should be reconsidered.

Results go into `docs/research/poc-results.md`: latency distributions per path, tallies per
experiment, canary counters, time spent, and anything that behaved unexpectedly.

## 10. What the prototype does not answer

- **Demand.** Whether engineers want this is a question for interviews.
- **Kubernetes.** Agent rules there are usually scoped by namespace, pod labels and container.
  The prototype sidesteps this by writing to "the application's file". How the product should emit
  "as the application" in a cluster is open (roadmap, section 12).
- **Real indexing delay.** A local single-binary Loki says nothing about time-to-queryable in a
  distributed installation or a hosted service.
- **Everything deferred in the roadmap:** OTLP, alerts, other backends, duplicates, real
  credentials and the safety perimeter.

## 11. Work plan

| Step | Content | Est. (person-days) |
|---|---|---|
| 1 | Compose stack, Alloy configuration, `make up` with readiness waits, confirm the assumptions in section 13 | 0.5 |
| 2 | `tvpoc.py`: emit on both paths, journal, query, classification | 1 |
| 3 | Seeded faults E2–E5, report, exit codes, repeat runs | 0.5–1 |
| 4 | Canary control (E6), walkthrough, results write-up | 0.5 |

Total: 2.5–3 person-days. Stop at three days whatever the state, and record what was not reached.

## 12. Isolation and safety

- **Local only.** All published ports bind to 127.0.0.1. The bundled Loki configuration has
  authentication disabled, so it must not be exposed.
- **The script refuses non-loopback targets.** `--loki-url` must resolve to a loopback address;
  this is hard-coded, because the prototype has none of the product's safety perimeter and does
  not use the repository's hardened HTTP layer.
- **No credentials.** The stack needs none and the script accepts none.
- **Faults stay inside the project.** They are applied only to the `tvpoc` Compose project's own
  containers, by service name.
- **Clean removal.** `make down` runs `docker compose down -v` and deletes `logs/` and `out/`.
- **No application code changes.** Everything lives under `poc/` on a spike branch; the package,
  its tests and CI are untouched.

## 13. Assumptions to confirm at the start of the spike

| Assumption | Basis | If wrong |
|---|---|---|
| The image tags `grafana/loki:3.7.11`, `grafana/loki-canary:3.7.11` and `grafana/alloy:v1.23.0` exist | Latest GitHub releases (Loki v3.7.11 of 27 November 2026, Alloy v1.23.0 of 14 December 2026); the documentation writes Loki tags without a leading `v` and Alloy tags with one. The exact tags were not looked up in the registry | Use the nearest published tag; pin by digest either way |
| The Loki image runs a usable single-binary configuration with no arguments | The [image's Dockerfile](https://raw.githubusercontent.com/grafana/loki/main/cmd/loki/Dockerfile) sets `-config.file=/etc/loki/local-config.yaml`, and that file has `auth_enabled: false`, port 3100 and filesystem storage | Mount an explicit configuration file, as the [Docker install page](https://grafana.com/docs/loki/latest/setup/install/docker/) does |
| A successful push returns a 2xx status | The API reference does not state the code | Treat any 2xx as success; record what Loki actually returns |
| `stage.drop` with only `expression` matches against the log line | [`loki.process` reference](https://grafana.com/docs/alloy/latest/reference/components/loki/loki.process/) example | Use `stage.match` with `action = "drop"` and a line filter |
| A new file is collected only after the next discovery sync (10 seconds by default) and is then read from its start | [`local.file_match`](https://grafana.com/docs/alloy/latest/reference/components/local/local.file_match/) and [`loki.source.file`](https://grafana.com/docs/alloy/latest/reference/components/loki/loki.source.file/) defaults (`sync_period`, `tail_from_end = false`) | `make up` creates the empty log file before Alloy starts, so discovery delay cannot produce a false "late" |
| Alloy notices appended lines on a bind-mounted file on macOS and Linux | The file source polls (250 ms by default) | Run the script in a container that shares a named volume with Alloy |
| A paused Alloy resumes tailing and delivers the backlog after `unpause` | Expected container behaviour; untested | Seed the delay by starting Alloy late instead |
| The canary image has a shell, so its standard output can be redirected to a file | Its [Dockerfile](https://raw.githubusercontent.com/grafana/loki/main/cmd/loki-canary/Dockerfile) uses a distroless `debug` base and links `/bin/sh` | Collect its output with [`loki.source.docker`](https://grafana.com/docs/alloy/latest/reference/components/loki/loki.source.docker/) |
| The canary's full metric names carry the `loki_canary_` prefix and a `_total` suffix | The documentation gives some names in full and some in short form | Read the names from the running `/metrics` endpoint |
