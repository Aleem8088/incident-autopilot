# incident-autopilot

[![ci](https://github.com/Aleem8088/incident-autopilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Aleem8088/incident-autopilot/actions/workflows/ci.yml)

An incident-response service for SREs. It takes Alertmanager webhooks, turns them into
incidents with a timeline, runs remediation from YAML runbooks behind a set of
guardrails, pings a Slack-compatible webhook, and writes the first draft of the
postmortem when the incident resolves.

![How incident-autopilot works: animated data flow](docs/img/how-it-works.svg)

Read the full write-up in [docs/blog.md](docs/blog.md). For sharing, there is a looping GIF at
[docs/img/how-it-works.gif](docs/img/how-it-works.gif).

I built it from scratch to work through the part of on-call that usually lives in
people's heads: "the alert fired, what do we do, who did what, and when". Everything here
runs against sample data: a deliberately flaky demo app and a fake Slack. It has not
been used in production.

## The problem

Alertmanager is good at deciding *when* to tell someone. What happens next is usually
manual and unrecorded: someone opens a channel, restarts something, forgets to write
down the time, and three days later tries to rebuild the timeline for the postmortem.

Auto-remediation helps, but a script that restarts things on every alert is its own
incident waiting to happen. I wanted remediation that is boring and accountable:

- off by default (dry run), and only for actions someone allowlisted,
- unable to hammer the same target (cooldown, rate limit),
- unable to touch half the fleet for one incident (blast-radius limits),
- able to stop and ask a human first,
- and every decision, including "I refused to do this", written to the incident timeline.

## Architecture

```mermaid
flowchart LR
    subgraph demo["docker compose demo"]
        app["flaky-app<br/>/metrics, /admin/reset"]
        prom["Prometheus<br/>alert rules"]
        am["Alertmanager"]
        slack["fake Slack<br/>(refuses every 1st try)"]
    end

    subgraph svc["incident-autopilot (FastAPI)"]
        hook["POST /api/v1/alertmanager<br/>bearer token"]
        ingest["ingest<br/>dedupe by fingerprint<br/>group by labels"]
        engine["runbook engine"]
        guard["guardrails<br/>allowlist, approval,<br/>cooldown, rate limit,<br/>blast radius, dry run"]
        actions["actions<br/>http.request<br/>kubernetes.rollout_restart<br/>kubernetes.scale"]
        api["REST API<br/>ack / mitigate / resolve<br/>notes / approve / reject"]
        pm["postmortem<br/>draft"]
        metrics["/metrics"]
    end

    db[("Postgres or SQLite<br/>incidents, alerts,<br/>timeline, actions")]
    k8s["Kubernetes API"]

    app -- scrape --> prom -- alerts --> am -- webhook --> hook --> ingest --> db
    ingest --> engine --> guard --> actions
    actions -- HTTP --> app
    actions -. "client library" .-> k8s
    guard --> db
    api --> db
    ingest -- "on resolve" --> pm --> db
    svc -- "notify (retry + backoff)" --> slack
    prom -- scrape --> metrics
```

## What it does

**Webhook receiver** (`POST /api/v1/alertmanager`)
- Bearer token from `AUTOPILOT_WEBHOOK_TOKEN`, compared in constant time. The API uses a
  different token, so the credential Alertmanager holds cannot read or approve anything.
- Idempotent: an alert occurrence is `(fingerprint, startsAt)` and has a unique constraint.
  Alertmanager re-sending the same group every `group_interval` changes nothing.
- Groups alerts into one open incident per set of `AUTOPILOT_GROUP_BY` labels
  (default `alertname,namespace,service`). A partial "one open incident per group" rule
  is enforced by a unique column that is NULL once the incident resolves.
- Maps the `severity` label to SEV1-SEV4 (`AUTOPILOT_SEVERITY_MAP`). A more severe alert
  joining an incident raises its severity; it never goes down on its own.
- When every alert in an incident resolves, the incident resolves itself, records the
  impact window and drafts the postmortem.

**Incident lifecycle**: `triggered -> acknowledged -> mitigated -> resolved`, with invalid
moves returning `409`. Mitigating without acknowledging counts as the acknowledgement.
Resolved is terminal: if the same alert fires again later, that is a new incident.

**Runbooks** are YAML files matched on exact labels, regex labels (full match) and severity.
Parameters can use `{{ labels.x }}` and `{{ annotations.x }}`, and nothing else: no
expressions, so a hostile label value cannot execute anything. See [`runbooks/`](runbooks/).

```yaml
name: flaky-app-high-error-rate
match:
  labels: {alertname: FlakyAppHighErrorRate}
  severities: [sev1, sev2]
steps:
  - name: reset runtime config to known-good
    action: http.request
    params: {method: POST, url: "http://{{ labels.service }}:8000/admin/reset"}
  - name: restart the deployment
    action: kubernetes.rollout_restart
    requires_approval: true
    params: {namespace: "{{ labels.namespace }}", deployment: "{{ labels.deployment }}"}
```

Steps run in order and the runbook stops at the first step that is blocked, failed or
rejected. A step that needs approval pauses the runbook; approving it resumes from there.

**Actions** are plugins (`incident_autopilot.actions.Action`): `validate`, `target_key`,
`describe`, `execute`. Built in:

| Action | What it does | Built-in limits |
| --- | --- | --- |
| `http.request` | Calls an internal endpoint | host must be in `AUTOPILOT_HTTP_ACTION_ALLOWED_HOSTS`, no redirects |
| `kubernetes.rollout_restart` | Same as `kubectl rollout restart`, via the Python client | namespace must be in `AUTOPILOT_K8S_ALLOWED_NAMESPACES` |
| `kubernetes.scale` | Sets replicas on a deployment | 1 to `AUTOPILOT_MAX_SCALE_REPLICAS`, never 0; needs approval by default |

Other packages can add actions through the `incident_autopilot.actions` entry-point group.

**Guardrails**, checked in this order for every step:

1. Unknown action, template errors, failed validation -> `blocked`
2. Action type not in `AUTOPILOT_ACTION_ALLOWLIST` -> `blocked`
3. Step has `requires_approval`, or type is in `AUTOPILOT_APPROVAL_REQUIRED_ACTIONS` -> `pending_approval`
4. Under one database lock: per-target cooldown, per-target rate limit, distinct targets
   per incident (blast radius), and a global action budget per window -> `blocked`
5. `AUTOPILOT_DRY_RUN=true` (the default) or `dry_run: true` on the step -> `dry_run`;
   otherwise the action runs and ends `succeeded` or `failed`

Dry runs count against cooldowns and budgets, so a dry-run rehearsal shows what the live
system would have refused. A step can force dry-run on; it can never turn it off.

**Notifications** go to any Slack-style incoming webhook (`{"text": ...}`) on incident
opened, approval needed, action failed and incident resolved. Network errors, 429 and 5xx
are retried with capped exponential backoff and full jitter, `Retry-After` is honoured;
other 4xx fail immediately. The outcome and attempt count go on the timeline.

**Postmortem draft** (`GET /api/v1/incidents/{id}/postmortem`, markdown): summary table
with impact start/end/duration, detection delay, MTTA and MTTR; the alerts; every
remediation decision; the full timeline; then empty sections for root cause, contributing
factors, what went well/poorly, where we got lucky, and an action-items table. The draft is
stored when the incident resolves; `?fresh=true` re-renders it with later notes.

**Metrics** on `/metrics`:

| Metric | Type |
| --- | --- |
| `incident_autopilot_incidents_open{severity,status}` | gauge, read from the database at scrape time |
| `incident_autopilot_mtta_seconds{severity}` | histogram |
| `incident_autopilot_mttr_seconds{severity}` | histogram |
| `incident_autopilot_remediation_actions_total{action,result}` | counter |
| `incident_autopilot_alerts_received_total{disposition}` | counter (new, duplicate, resolved, ignored) |
| `incident_autopilot_incidents_created_total{severity}` | counter |
| `incident_autopilot_notifications_total{result}` | counter |

## Quickstart: the compose demo

Needs Docker with Compose v2 and Python 3 (standard library only) for the script.

```bash
docker compose -f demo/docker-compose.yml up -d --build --wait
python demo/run_demo.py
docker compose -f demo/docker-compose.yml down -v
```

(or `make demo` / `make demo-down`). The script:

1. sets flaky-app to fail 60% of requests,
2. waits for Prometheus to fire `FlakyAppHighErrorRate` and Alertmanager to deliver it,
3. checks an incident opened, step 1 of the runbook was recorded as a **dry run** and
   step 2 (restart) is **waiting for approval**,
4. checks the fake Slack got the page (its first attempt is refused on purpose, so the
   retry path runs every time),
5. acks the incident, adds a note, approves the restart (recorded as a dry run),
6. fixes the app the way a human would, waits for the alert to resolve and the incident to
   auto-resolve,
7. fetches the postmortem, checks it has MTTA/MTTR and the dry-run action, and saves it to
   `demo/out/`.

To see remediation actually run, start the stack with dry run off:
`AUTOPILOT_DRY_RUN=false docker compose -f demo/docker-compose.yml up -d --build --wait`.
Step 1 then really calls `/admin/reset` on flaky-app, the error rate drops on its own, and
the script rejects the now-unneeded restart. There is no Kubernetes cluster in the compose
demo, so an approved restart in live mode would be recorded as `failed`.

While it runs: API on <http://localhost:8080/docs>, Prometheus on :9090, Alertmanager on
:9093, fake Slack messages on <http://localhost:9000/messages>. The demo API token is
`demo-api-token-not-a-secret`. If those ports are taken, set `DEMO_API_PORT`,
`DEMO_FLAKY_PORT`, `DEMO_SLACK_PORT`, `DEMO_PROMETHEUS_PORT` and `DEMO_ALERTMANAGER_PORT`
for both `docker compose` and `run_demo.py`.

On a GitHub-hosted runner the scripted demo takes about 45 seconds from injecting failures
to the drafted postmortem (from the CI logs of December 2026). On my busy Windows laptop
the stack itself took several minutes to become healthy.

```bash
curl -s -H "Authorization: Bearer demo-api-token-not-a-secret" localhost:8080/api/v1/incidents
```

## Running it for real

- Image: `docker build -t incident-autopilot .` (multi-stage, `python:3.12-slim`, runs as
  UID 10001, no build tools in the final stage). I do not publish an image.
- Helm chart in [`deploy/helm/incident-autopilot`](deploy/helm/incident-autopilot): init
  container for migrations, read-only root filesystem, all capabilities dropped,
  seccomp `RuntimeDefault`, PDB, optional ServiceMonitor, runbooks from a ConfigMap, and a
  Role per namespace in `rbac.targetNamespaces` with only `get`/`patch` on deployments and
  `deployments/scale`. That same list becomes the app's namespace allowlist, so RBAC and
  app config cannot disagree.
- Configuration is all environment variables prefixed `AUTOPILOT_`; see
  [`config.py`](src/incident_autopilot/config.py). Required: `AUTOPILOT_DATABASE_URL`,
  `AUTOPILOT_WEBHOOK_TOKEN`, `AUTOPILOT_API_TOKEN` (tokens at least 16 characters).
- Alertmanager receiver:

  ```yaml
  receivers:
    - name: incident-autopilot
      webhook_configs:
        - url: http://incident-autopilot.sre.svc:8080/api/v1/alertmanager
          send_resolved: true
          http_config:
            authorization: {type: Bearer, credentials_file: /etc/alertmanager/secrets/autopilot-token}
  ```

## How it is tested

- `make test`: about 150 pytest tests with branch coverage (the build fails under 90%;
  it was about 96% when I last ran it locally on Windows with SQLite). They cover:
  - idempotency: the same alert re-delivered, resolves repeated, resolves for unknown alerts;
  - grouping, severity escalation and auto-resolve;
  - every guardrail and its edges: cooldown expiry, rate-limit windows, blast radius
    counting a repeated target once, global budget, blocked/rejected actions not
    consuming budget, approval after the allowlist changed, approval after the incident
    resolved, a step forcing dry-run in live mode, runbooks halting on failure;
  - the actions against a fake Kubernetes API and `httpx.MockTransport`, including the
    SSRF guard and replica bounds;
  - notifier retry, backoff bounds, `Retry-After` capping and no-retry on 4xx;
  - concurrency: 8 threads delivering the same alert at once (stored once, one incident),
    8 distinct alerts in one group (one incident), 8 runbooks racing for one target (one
    action, seven blocked by cooldown), 8 people approving the same action (one wins,
    seven get `409`).
- CI runs the suite on SQLite (Python 3.12 and 3.13) and on Postgres 18, where the row
  locks and unique-constraint races are real rather than serialised by SQLite.
- Alembic migrations are checked against the models (`alembic check`, plus an
  upgrade/compare/downgrade test).
- `ruff` (lint + format) and `mypy --strict`.
- Helm: `helm lint --strict` and `kubeconform -strict` on the rendered chart.
- **kind smoke test** in CI: installs the chart into a kind cluster with dry run off,
  sends one webhook, and checks that a real deployment's `restartedAt` annotation changed
  and the action was recorded as `succeeded`. That proves the RBAC and the client code path
  against a real API server.
- **Compose end-to-end** in CI: runs `demo/run_demo.py` against the full stack and uploads
  the generated postmortem as a build artifact.

## Design decisions and trade-offs

- **The database is the coordinator.** Idempotency and "one open incident per group" are
  unique constraints; losing a race is an `IntegrityError` that gets retried. Guardrail
  decisions take one global lock row (`SELECT ... FOR NO KEY UPDATE`), which serialises
  decisions across replicas. That makes the global budget exact, at the cost of
  throughput I do not need (a decision is a handful of indexed queries). `NO KEY UPDATE`
  rather than `UPDATE` so inserting timeline rows (foreign-key share locks) cannot deadlock
  against it.
- **SQLite is supported for real**, not just for tests: every transaction starts with
  `BEGIN IMMEDIATE`, which avoids the read-then-upgrade deadlock of deferred transactions.
  It is still a single-writer database; use Postgres for more than one replica.
- **Actions run outside the decision transaction.** The decision commits as `running`
  first, so a slow Kubernetes API call holds no locks, and the slot already counts
  against the budgets while it runs.
- **Synchronous SQLAlchemy and FastAPI's thread pool** instead of async. The work is a few
  short transactions per request; sync code is easier to reason about with row locks.
- **Follow-up work runs as FastAPI background tasks** after the webhook is answered, so
  Alertmanager is not kept waiting on Slack or on remediation.
- **No templating engine for runbooks.** Plain `{{ labels.x }}` lookups cover the cases I
  needed and remove a whole class of injection problems.
- **Restart and scale share a target key** (`k8s:<ns>/deployment/<name>`), so a cooldown
  after a restart also stops an immediate scale of the same deployment.

## Limitations and what is not done

- Background work is in-process. If the pod dies between deciding and finishing an action,
  that action stays `running`; there is no durable queue or reaper for it yet.
- One API token for everyone. No users, roles or audit identity beyond the free-text `by`
  field, so "approved by" is only as trustworthy as whoever holds the token.
- No UI. It is an API plus Slack messages.
- Notifications are plain text to one webhook. No routing per team, no Slack
  interactivity (approve buttons), no PagerDuty/Opsgenie.
- Grouping is label-based only. It does not correlate across services or use topology.
- Resolved is terminal; there is no "reopen".
- The kind smoke test uses SQLite on an `emptyDir` with one replica; the chart's
  multi-replica Postgres setup is only rendered and schema-validated in CI, not deployed.
- Demo timings (5s scrapes, 15s `for:`) are tuned for a fast demo, not for real alerting.

## Repo layout

```
src/incident_autopilot/
  app.py            FastAPI routes, auth, probes, /metrics
  ingest.py         webhook -> alerts/incidents (idempotency, grouping, auto-resolve)
  incidents.py      lifecycle state machine and timeline events
  remediation.py    runbook execution and guardrails
  runbooks.py       YAML schema, matching, {{ }} rendering
  actions/          http.request, kubernetes.rollout_restart, kubernetes.scale, registry
  notifier.py       Slack-compatible webhook with retries/backoff
  postmortem.py     markdown postmortem draft
  metrics.py        Prometheus metrics
  service.py        wiring between the pieces
  models.py, db.py  SQLAlchemy models, SQLite/Postgres engine setup
  migrations/       Alembic
runbooks/           example runbooks (the demo uses flaky-app-high-error-rate.yaml)
demo/               compose stack, flaky app, fake Slack, Prometheus/Alertmanager config, run_demo.py
deploy/helm/        Helm chart (+ ci/test-values.yaml used by CI)
scripts/            kind smoke test
tests/              pytest suite
```

## Development

```bash
uv sync                 # .venv with runtime + dev deps from uv.lock
make lint               # ruff, ruff format --check, mypy, runbook validation
make test               # pytest on SQLite with coverage
make test-postgres      # same, against a throwaway Postgres container
make check-migrations   # alembic upgrade + alembic check
make helm-lint
```

## License

MIT. See [LICENSE](LICENSE).
