# From alert to postmortem: building incident-autopilot

An Alertmanager webhook comes in. Out come an incident with a timeline, remediation that knows when to say no, and the first draft of the postmortem.

![How incident-autopilot works](img/how-it-works.svg)

*The animation loops every 14 seconds. A still frame is in `img/how-it-works.png` and a GIF in `img/how-it-works.gif`.*

## In one minute

- incident-autopilot is a FastAPI service. It receives Alertmanager webhooks, groups alerts into incidents, and keeps a timeline of everything that happens to each one.
- YAML runbooks match on alert labels and severity. Each step runs only after it passes five guardrails: validation and the allowlist, human approval, cooldown and rate limit, blast radius, and dry run. Dry run is on by default.
- Every decision is written to the incident timeline, including "I refused to do this".
- A Slack-style webhook gets a message when an incident opens, when an action needs approval, when an action fails and when the incident resolves. Failed sends are retried with backoff.
- When every alert in an incident resolves, the incident resolves itself and drafts a markdown postmortem with MTTA, MTTR, the actions taken and the full timeline.
- I built it from scratch and ran it only against sample data: a deliberately flaky demo app and a fake Slack. It has not been used in production.

## The problem

Alertmanager is good at deciding *when* to tell someone. What happens after that is usually manual, and nobody writes it down.

Here is a typical example. At 02:10 a service starts returning 500s. Alertmanager pages the on-call engineer, who opens a channel, looks at a dashboard, and restarts the deployment. The errors stop. Three days later someone has to write the postmortem. They now have to piece the timeline back together from Slack scrollback and `kubectl` history: when did it start, when did we notice, who did what, and did the restart actually fix it?

Auto-remediation looks like the answer, but a script that restarts things on every alert is its own incident waiting to happen. Give it a flapping alert and it will restart the same deployment every few minutes. Give it a bad label and it might touch something it should never touch. Any remediation I trust has to be boring and accountable:

- off by default, and only for actions someone has explicitly allowlisted;
- unable to hammer the same target (cooldown and rate limit);
- unable to touch half the fleet for one incident (blast-radius limits);
- able to stop and ask a human first;
- and every decision, including a refusal, written to the incident timeline.

That list is the design brief for this project.

## How it works, step by step

The numbers match the diagram.

### 1. Alert fires

In the compose demo, `flaky-app` is a small standard-library HTTP server. It sends itself about 20 requests a second and exposes `demo_http_requests_total{code}`. The demo script calls `POST /admin/chaos?error_rate=0.6`, so 60% of requests fail. Prometheus scrapes every 5 seconds. The rule `FlakyAppHighErrorRate` fires when the 5xx ratio stays above 0.2 for 15 seconds. These are demo timings, not production values.

### 2. Webhook in

Alertmanager groups by `alertname, namespace, service` and posts to `POST /api/v1/alertmanager`, with `send_resolved: true`. The bearer token comes from a credentials file and is compared in constant time with `hmac.compare_digest`. The REST API uses a different token, so the credential Alertmanager holds cannot read incidents or approve actions.

Each alert occurrence is identified by `(fingerprint, startsAt)`, and that pair has a unique constraint. Alertmanager re-sends the same group every `group_interval`, and those re-sends are counted as duplicates and change nothing.

### 3. Incident opened

The alert is grouped into one open incident per set of `AUTOPILOT_GROUP_BY` labels (default `alertname,namespace,service`). The `severity` label maps to SEV1-SEV4; `critical` becomes SEV1. The incident starts as `triggered`, and the timeline gets `incident_created` and `alert_firing` events. If a more severe alert joins later, the severity goes up. It never comes back down on its own.

The webhook is answered at this point. Everything slower runs afterwards as a FastAPI background task, so Alertmanager is never kept waiting on Slack or on remediation.

### 4. Slack page

The first background job is the "incident opened" message to a Slack-style incoming webhook (`{"text": ...}`). The demo's fake Slack refuses every other POST with a 503, so the retry path runs on every demo run. The result and the number of attempts are written to the timeline (`notification_sent`, "after 2 attempt(s)"). From here the on-call engineer can acknowledge the incident through the REST API, which moves it from `triggered` to `acknowledged`.

### 5. Runbook match

Next, the remediation engine matches runbooks against the new alert's labels: exact labels, full-match regex labels, and severities. The demo runbook is `flaky-app-high-error-rate.yaml`. It has two steps: reset the app's runtime config over HTTP, then restart the deployment, but only after a human approves. The match is written to the timeline as `runbook_matched`.

### 6. Guardrails

Each step goes through the same checks, in this order:

1. Unknown action, template errors or failed validation, then `blocked`. Validation includes the HTTP host allowlist and the Kubernetes namespace allowlist.
2. Action type not in `AUTOPILOT_ACTION_ALLOWLIST`, then `blocked`.
3. Step marked `requires_approval`, or action type in `AUTOPILOT_APPROVAL_REQUIRED_ACTIONS`, then `pending_approval`, and the runbook pauses.
4. Under one database lock: per-target cooldown (default 300s), per-target rate limit (default 3 per 3600s), distinct targets per incident (default 2), and a global budget (default 10 per window). Any failure here means `blocked`.
5. Dry run (on by default) means `dry_run`. Otherwise the action runs.

A blocked step writes `action_blocked` with the reason. The runbook then stops and writes `runbook_halted` with the number of skipped steps. That is the orange branch in the diagram.

### 7. Action runs

Actions are plugins with four methods: `validate`, `target_key`, `describe`, `execute`. Three are built in:

- `http.request`: no redirects, and the host must be in an allowlist (an SSRF guard).
- `kubernetes.rollout_restart`: the same as `kubectl rollout restart`, but done through the Python client by patching the `kubectl.kubernetes.io/restartedAt` annotation.
- `kubernetes.scale`: 1 to `AUTOPILOT_MAX_SCALE_REPLICAS`, never 0.

In the demo, step 1 calls `POST http://flaky-app:8000/admin/reset`. Step 2, the restart, waits for `POST /api/v1/actions/{id}/approve`. The compose demo has no Kubernetes cluster. The restart path is tested for real in the kind smoke test in CI, which checks that a deployment's `restartedAt` annotation changed.

After the fix, the on-call engineer can mark the incident `mitigated` through the API, and the diagram shows that state. The demo script skips that step and just waits for the alert to clear.

### 8. Auto-resolve

Once the app stops failing, the alert resolves and Alertmanager sends the resolve. When no alert in the incident is still firing, the incident resolves itself, with `alertmanager` as the resolver. It records the impact window from the first alert's start to the last alert's end, and clears its "open group" key, so a later alert for the same group opens a new incident. Resolved is terminal.

### 9. Postmortem draft

In the same transaction, the incident renders a markdown postmortem. It holds a summary table (impact start, end and duration, detection delay, MTTA, MTTR), the alerts, every remediation decision, and the full timeline. After that come empty sections for root cause, contributing factors, what went well and poorly, where we got lucky, and action items. The draft is served at `GET /api/v1/incidents/{id}/postmortem`. A "resolved" Slack message links to it.

## Under the hood

### The database is the coordinator

I wanted the webhook to be safe under retries and concurrent deliveries without an in-process lock, because there may be more than one replica. So correctness comes from two unique constraints. From `src/incident_autopilot/models.py`:

```python
    open_group_key: Mapped[str | None] = mapped_column(String(64), unique=True)
...
    __table_args__ = (UniqueConstraint("fingerprint", "starts_at", name="uq_alert_occurrence"),)
```

`open_group_key` holds the group hash while the incident is open and is set to `NULL` when it resolves. That gives a partial "one open incident per group" rule that works the same on SQLite and Postgres. If two requests race, the loser gets an `IntegrityError`, rolls back and retries. From `src/incident_autopilot/ingest.py`:

```python
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with transaction(factory) as session:
                return _ingest_alert_tx(session, am_alert, settings)
        except IntegrityError as exc:
            # Lost a race on a unique constraint; the retry will see the winner's row.
            log.info("ingest conflict, retrying", extra={"attempt": attempt})
            last_error = exc
```

The trade-off: guardrail decisions take one global lock row (`SELECT ... FOR NO KEY UPDATE`), so decisions are serialised across all replicas. That makes the global budget exact rather than best-effort. It costs throughput I don't need, because a decision is only a handful of indexed queries. I used `NO KEY UPDATE` rather than `UPDATE` so that inserting timeline rows, which take foreign-key share locks, cannot deadlock against it.

### Guardrails that also apply to rehearsals

The cooldown check and the dry-run branch are close together in `_apply_budgets`. From `src/incident_autopilot/remediation.py`:

```python
        if target.last_action_at is not None and s.cooldown_seconds > 0:
            elapsed = (now - target.last_action_at).total_seconds()
            if elapsed < s.cooldown_seconds:
                self._block(
                    session,
                    exe,
                    f"cooldown: {exe.target_key} was acted on {int(elapsed)}s ago "
                    f"(cooldown {s.cooldown_seconds}s)",
                )
                return
...
        target.last_action_at = now
        exe.started_at = now
        action = self.registry.get(exe.action_type)
        assert action is not None
        description = action.describe(exe.params)
        if s.dry_run or exe.force_dry_run:
            exe.status = ActionStatus.DRY_RUN
```

Two details here matter to me. First, a dry run still sets `last_action_at` and counts against the budgets. So a dry-run rehearsal shows what the live system would have refused, not a rosier picture. Second, the dry-run flag is `s.dry_run or exe.force_dry_run`: a step can force dry run on, but it can never turn it off.

The action itself runs *outside* this transaction. The decision commits as `running` first, so a slow Kubernetes API call holds no locks, and the slot already counts against the budgets while it runs. The cost is a known gap: if the pod dies mid-action, the row stays `running`, and nothing reaps it yet.

Restart and scale share one target key (`k8s:<ns>/deployment/<name>`). A cooldown after a restart therefore also blocks an immediate scale of the same deployment.

### A small state machine instead of free-form status

The lifecycle is a dictionary of allowed moves. From `src/incident_autopilot/incidents.py`:

```python
_TRANSITIONS: dict[str, set[str]] = {
    IncidentStatus.TRIGGERED: {
        IncidentStatus.ACKNOWLEDGED,
        IncidentStatus.MITIGATED,
        IncidentStatus.RESOLVED,
    },
    IncidentStatus.ACKNOWLEDGED: {IncidentStatus.MITIGATED, IncidentStatus.RESOLVED},
    IncidentStatus.MITIGATED: {IncidentStatus.RESOLVED},
    IncidentStatus.RESOLVED: set(),
}
```

An invalid move returns `409`. Mitigating without acknowledging counts as the acknowledgement, because mitigation is a stronger signal. MTTA and MTTR then come straight from `acknowledged_at`, `resolved_at` and `triggered_at`, without parsing anything out of chat.

### Retries that respect the receiver

The notifier retries network errors, 429 and 5xx. Any other 4xx means the request itself is wrong, so it fails immediately. From `src/incident_autopilot/notifier.py`:

```python
    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after is not None:
            try:
                return min(max(float(retry_after), 0.0), self.backoff_max)
            except ValueError:
                pass
        ceiling = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
        return self._rng.uniform(0, ceiling)
```

It uses full jitter (a uniform delay between 0 and the capped exponential ceiling) and honours `Retry-After`, but caps it too. With the defaults (base 0.5s, max 8s, 5 attempts), a hostile or broken `Retry-After` cannot park a background worker for an hour. The sleep function and the random generator are injected, so the tests check the backoff bounds without actually sleeping.

## How I tested it

The test suite has **148 pytest tests**. I counted them with `pytest --collect-only` and ran them all on Windows with SQLite: 148 passed, branch coverage 96.52%. The build fails under 90%. By file:

| File | Tests | What it covers |
| --- | --- | --- |
| `tests/test_actions.py` | 30 | HTTP and Kubernetes actions against `httpx.MockTransport` and a fake Kubernetes API; SSRF guard; replica bounds |
| `tests/test_api.py` | 30 | REST routes, auth, lifecycle `409`s, postmortem endpoint |
| `tests/test_guardrails.py` | 28 | every guardrail and its edges: cooldown expiry, rate-limit windows, blast radius counting a repeated target once, approval after the allowlist changed or the incident resolved |
| `tests/test_ingest.py` | 16 | idempotency, grouping, severity escalation, auto-resolve |
| `tests/test_runbooks.py` | 15 | YAML schema, matching, `{{ }}` rendering |
| `tests/test_migrations_and_cli.py` | 9 | Alembic upgrade/compare/downgrade, CLI |
| `tests/test_notifier.py` | 8 | retry, backoff bounds, `Retry-After` capping, no retry on 4xx |
| `tests/test_postmortem.py` | 8 | rendering, durations, MTTA/MTTR |
| `tests/test_concurrency.py` | 4 | 8 threads racing (see below) |

The concurrency tests matter most. They use a `threading.Barrier` to start 8 calls at nearly the same moment:

- the same alert delivered 8 times is stored once and opens one incident;
- 8 distinct alerts in one group share one incident;
- 8 runbooks racing for one target produce one action, and the other seven are blocked by cooldown;
- 8 people approving the same action: one wins, seven get `409`.

**In CI** (GitHub Actions, `.github/workflows/ci.yml`):

- the suite runs on SQLite with Python 3.12 and 3.13, and on Postgres 18, where the row locks and unique-constraint races are real rather than serialised by SQLite;
- `ruff`, `ruff format --check`, `mypy --strict` (through the project config), runbook validation, and `alembic upgrade head` plus `alembic check`;
- `helm lint --strict` and `kubeconform -strict` on the rendered chart;
- a container build that checks the image runs as UID 10001;
- a **kind smoke test**: it installs the chart with dry run off, sends one webhook, and checks that a real deployment's `restartedAt` annotation changed and the action was recorded as `succeeded`;
- a **compose end-to-end** job: it runs `demo/run_demo.py` against the full stack and uploads the generated postmortem. The README notes that on a GitHub-hosted runner the scripted demo takes about 45 seconds from injecting failures to the drafted postmortem, based on the CI logs of December 2026.

**Locally** I ran the same pytest suite, plus `make test-postgres` against a throwaway Postgres container when I needed it.

## What broke along the way

These all come from the git history.

- **Dependabot jumped a Python minor version.** Within minutes of the first CI run, Dependabot opened three PRs bumping the base images from `python:3.12-slim-trixie` to `3.15-slim-trixie`. CI passed on them, but a Python minor upgrade also touches the CI matrix and `requires-python`, so I closed them. Then I added an `ignore` rule for major and minor `python` image updates. Patch releases and digest refreshes still come through (commit `ee990c7`).
- **Healthchecks timed out on a busy laptop.** On my loaded Windows Docker Desktop host, Postgres `initdb` and the Python-based healthchecks went past their 2-3s timeouts, so `docker compose up --wait` failed. I gave them a start period and 5s timeouts (commit `4ecd288`). The README also says plainly that the stack took several minutes to become healthy on that machine.
- **Fixed host ports.** The demo's host ports are now configurable (`DEMO_API_PORT` and friends), and `run_demo.py` reads the same variables, so the demo doesn't depend on 8080, 8000, 9000, 9090 and 9093 being free (commit `901d6f5`).

## Limitations and what I'd do next

These match the README's list:

- **Background work is in-process.** If the pod dies between deciding and finishing an action, the action stays `running`. A durable queue, or a reaper that marks stale `running` rows as failed, is the first thing I would add.
- **One API token for everyone.** There are no users or roles, so "approved by" is only as trustworthy as whoever holds the token. Next would be OIDC or at least per-person tokens.
- **No UI.** It is an API plus Slack messages. Slack interactivity (approve buttons) would remove most of the `curl`.
- **Notifications are plain text to one webhook.** There is no per-team routing and no PagerDuty or Opsgenie.
- **Grouping is label-based only.** It does not correlate across services or use topology.
- **Resolved is terminal.** There is no "reopen".
- **The kind smoke test uses SQLite** on an `emptyDir` with one replica. The multi-replica Postgres setup in the Helm chart is only rendered and schema-validated in CI, not deployed.
- **Demo timings** (5s scrapes, 15s `for:`) are tuned for a fast demo, not for real alerting.

## Try it yourself

You need Docker with Compose v2, and Python 3 (standard library only) for the script.

```bash
docker compose -f demo/docker-compose.yml up -d --build --wait
python demo/run_demo.py
docker compose -f demo/docker-compose.yml down -v
```

The script injects failures, waits for the incident, checks the dry-run step and the pending approval, acknowledges, approves, fixes the app, waits for auto-resolve, and saves the postmortem to `demo/out/`. While it runs, the API docs are at <http://localhost:8080/docs> and the fake Slack messages are at <http://localhost:9000/messages>. The demo API token is `demo-api-token-not-a-secret`.

To watch remediation really run, start the stack with `AUTOPILOT_DRY_RUN=false`. Step 1 then actually calls `/admin/reset`, and the script rejects the restart, which is no longer needed.

## Glossary

- **Alertmanager webhook**: an HTTP POST that Alertmanager sends to a receiver with a batch of firing or resolved alerts.
- **Fingerprint**: a stable hash of an alert's labels. Together with `startsAt`, it identifies one occurrence of an alert.
- **Idempotent**: doing the same thing twice has the same effect as doing it once. Here, re-delivering an alert changes nothing.
- **Runbook**: a written procedure for a known problem. Here it is a YAML file of steps the service can run.
- **Guardrail**: a check that can stop an automated action, such as an allowlist, a cooldown or an approval.
- **Blast radius**: how much of the system one action, or one incident's actions, can affect.
- **Dry run**: deciding and recording what an action *would* do, without doing it.
- **MTTA / MTTR**: mean time to acknowledge and mean time to resolve. Here they are measured per incident from when it opened to when it was acknowledged or resolved.
- **Postmortem**: a blameless write-up after an incident. It covers what happened, the impact, and what to change.
- **kind**: "Kubernetes in Docker", a real Kubernetes cluster running in containers, used here for the CI smoke test.
