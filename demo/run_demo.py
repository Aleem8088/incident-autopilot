"""Drive the compose demo end to end and assert on what happened (standard library only).

    docker compose -f demo/docker-compose.yml up -d --build --wait
    python demo/run_demo.py

1. Inject failures into flaky-app.
2. Prometheus fires FlakyAppHighErrorRate, Alertmanager posts it to incident-autopilot.
3. An incident opens, the runbook runs: step 1 (HTTP reset) dry-runs or runs live,
   step 2 (rollout restart) waits for approval. Fake Slack gets notified.
4. The script acts as the on-call: acks, approves (dry run) or rejects (live), adds a note.
5. The app recovers (the script resets it in dry-run mode; the runbook already did in
   live mode), the alert resolves, the incident auto-resolves and a postmortem is drafted.

Exits non-zero with a message if any step does not happen in time.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _local(env: str, default: int) -> str:
    return f"http://localhost:{os.environ.get(env, default)}"


# Same variables (and defaults) as the host ports in docker-compose.yml.
API = _local("DEMO_API_PORT", 8080)
FLAKY = _local("DEMO_FLAKY_PORT", 8000)
SLACK = _local("DEMO_SLACK_PORT", 9000)
PROM = _local("DEMO_PROMETHEUS_PORT", 9090)
AM = _local("DEMO_ALERTMANAGER_PORT", 9093)
API_TOKEN = "demo-api-token-not-a-secret"  # noqa: S105 - demo value from docker-compose.yml
ALERT = "FlakyAppHighErrorRate"


class DemoFailure(RuntimeError):
    pass


def call(method: str, url: str, body: Any = None, auth: bool = False) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 - fixed localhost URLs
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if auth:
        req.add_header("Authorization", f"Bearer {API_TOKEN}")
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
        raw = resp.read().decode()
        if resp.headers.get_content_type() == "application/json":
            return json.loads(raw)
        return raw


def wait_for(what: str, check: Any, timeout: float, interval: float = 2.0) -> Any:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            result = check()
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = f" (last error: {exc})"
            result = None
        if result:
            return result
        time.sleep(interval)
    raise DemoFailure(f"timed out after {timeout:.0f}s waiting for {what}{last_error}")


def step(msg: str) -> None:
    print(f"\n==> {msg}", flush=True)


def find_incident(status: str | None = None) -> dict[str, Any] | None:
    url = f"{API}/api/v1/incidents" + (f"?status={status}" if status else "")
    for incident in call("GET", url, auth=True):
        if incident["title"].startswith(ALERT):
            return incident  # type: ignore[no-any-return]
    return None


def detail(incident_id: int) -> dict[str, Any]:
    return call("GET", f"{API}/api/v1/incidents/{incident_id}", auth=True)  # type: ignore[no-any-return]


def run(out_dir: Path, timeout: float) -> None:
    step("Waiting for the stack to be ready")
    for name, url in [
        ("incident-autopilot", f"{API}/readyz"),
        ("flaky-app", f"{FLAKY}/healthz"),
        ("fake-slack", f"{SLACK}/healthz"),
        ("prometheus", f"{PROM}/-/ready"),
        ("alertmanager", f"{AM}/-/ready"),
    ]:
        wait_for(name, lambda u=url: call("GET", u) is not None, 120)
        print(f"    {name} ready")

    if find_incident():
        raise DemoFailure("an incident for this alert already exists; run `make demo-down` first")

    step("Injecting failures: flaky-app now fails 60% of requests")
    print("   ", call("POST", f"{FLAKY}/admin/chaos?error_rate=0.6"))

    step("Waiting for Prometheus -> Alertmanager -> incident-autopilot")
    incident = wait_for("the incident to open", find_incident, timeout)
    incident_id = incident["id"]
    print(f"    INC-{incident_id} opened: {incident['title']} [{incident['severity']}]")

    step("Waiting for the runbook to run")

    def runbook_progress() -> dict[str, Any] | None:
        d = detail(incident_id)
        steps = {a["step_index"]: a for a in d["actions"]}
        if 0 in steps and steps[0]["status"] not in ("running",) and 1 in steps:
            return steps
        return None

    steps = wait_for("runbook actions", runbook_progress, 60)
    first, second = steps[0], steps[1]
    print(f"    step 1 {first['action_type']}: {first['status']} - {first['reason']}")
    print(f"    step 2 {second['action_type']}: {second['status']} - {second['reason']}")
    live = first["status"] == "succeeded"
    if first["status"] not in ("dry_run", "succeeded"):
        raise DemoFailure(f"step 1 should be dry_run or succeeded, got {first['status']}")
    if second["status"] != "pending_approval":
        raise DemoFailure(f"step 2 should wait for approval, got {second['status']}")

    step("Checking the fake Slack received the page (first attempt is refused on purpose)")

    def slack_page() -> dict[str, Any] | None:
        got = call("GET", f"{SLACK}/messages")
        hit = [m for m in got["messages"] if f"INC-{incident_id}" in m["text"]]
        return got if hit else None

    slack = wait_for("a Slack message", slack_page, 30, 1)
    print(
        f"    {len(slack['messages'])} message(s) delivered, {slack['refused']} refused and retried"
    )

    step("On-call acknowledges and takes notes")
    call("POST", f"{API}/api/v1/incidents/{incident_id}/ack", {"by": "demo-oncall"}, auth=True)
    call(
        "POST",
        f"{API}/api/v1/incidents/{incident_id}/notes",
        {"author": "demo-oncall", "text": "Error rate jumped right after a config push."},
        auth=True,
    )

    if live:
        step("Live mode: step 1 already reset the app, so the restart is rejected")
        result = call(
            "POST",
            f"{API}/api/v1/actions/{second['id']}/reject",
            {"by": "demo-oncall", "note": "reset fixed it; restart not needed"},
            auth=True,
        )
    else:
        step("Dry-run mode: approving the restart (it will be recorded as a dry run)")
        result = call(
            "POST", f"{API}/api/v1/actions/{second['id']}/approve", {"by": "demo-oncall"}, auth=True
        )
        if result["status"] != "dry_run":
            raise DemoFailure(f"approved restart should be a dry run, got {result['status']}")
        step("Nothing really changed, so the human fixes it: POST /admin/reset")
        call("POST", f"{FLAKY}/admin/reset")
    print(f"    restart action is now {result['status']}")

    step("Waiting for the alert to resolve and the incident to auto-resolve")

    def resolved() -> dict[str, Any] | None:
        d = detail(incident_id)
        return d if d["status"] == "resolved" else None

    final = wait_for("the incident to resolve", resolved, timeout)
    print(f"    resolved by {final['resolved_by']} at {final['resolved_at']}")

    step("Fetching the postmortem draft")
    postmortem = call("GET", f"{API}/api/v1/incidents/{incident_id}/postmortem", auth=True)
    for needle in (
        "Time to acknowledge (MTTA)",
        "Time to resolve (MTTR)",
        "## Actions taken",
        "## Root cause",
        "flaky-app-high-error-rate step 1",
    ):
        if needle not in postmortem:
            raise DemoFailure(f"postmortem is missing {needle!r}")
    expected_first = "succeeded" if live else "dry_run"
    if f"| {expected_first} |" not in postmortem:
        raise DemoFailure(f"postmortem does not show the {expected_first} action")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"postmortem-INC-{incident_id}.md"
    path.write_text(postmortem, encoding="utf-8")
    print(f"    written to {path}")

    step("Checking incident-autopilot's own metrics")
    metrics = call("GET", f"{API}/metrics")
    wanted = (
        "incident_autopilot_remediation_actions_total"
        f'{{action="http.request",result="{expected_first}"}}'
    )
    if wanted not in metrics:
        raise DemoFailure(f"metric missing: {wanted}")
    for line in metrics.splitlines():
        if line.startswith(
            ("incident_autopilot_remediation", "incident_autopilot_mttr_seconds_count")
        ):
            print(f"    {line}")

    kinds = [e["kind"] for e in final["timeline"]]
    print("\nTimeline:", " -> ".join(kinds))
    print(f"\nDemo passed ({'live' if live else 'dry-run'} mode).")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "out")
    parser.add_argument("--timeout", type=float, default=240)
    args = parser.parse_args()
    try:
        run(args.out, args.timeout)
    except DemoFailure as exc:
        print(f"\nDEMO FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
