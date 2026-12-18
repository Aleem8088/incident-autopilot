"""Concurrent deliveries and decisions.

These run against SQLite by default and against Postgres in CI
(AUTOPILOT_TEST_DATABASE_URL), where row locks and unique-constraint races are real.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import func, select

from incident_autopilot.ingest import ingest_webhook
from incident_autopilot.models import ActionExecution, Alert, Incident
from incident_autopilot.remediation import ActionStateError
from incident_autopilot.schemas import AlertmanagerWebhook
from tests.conftest import am_alert, am_payload, noop_step, runbook

WORKERS = 8


def run_together(fn: Callable[[int], Any], n: int = WORKERS) -> list[Any]:
    """Start n calls at (nearly) the same instant and collect results or exceptions."""
    barrier = threading.Barrier(n)

    def wrapped(i: int) -> Any:
        barrier.wait()
        try:
            return fn(i)
        except Exception as exc:
            return exc

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(wrapped, range(n)))


def count(factory, model) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(model)) or 0


def test_same_alert_delivered_concurrently_is_stored_once(factory, settings):
    payload = AlertmanagerWebhook.model_validate(am_payload(am_alert()))
    results = run_together(lambda _i: ingest_webhook(factory, payload, settings))
    assert not [r for r in results if isinstance(r, Exception)]
    assert count(factory, Alert) == 1
    assert count(factory, Incident) == 1
    assert sum(len(r.incidents_created) for r in results) == 1
    assert sum(r.duplicates for r in results) == WORKERS - 1


def test_distinct_alerts_in_one_group_share_one_incident(factory, settings):
    def deliver(i: int):
        payload = AlertmanagerWebhook.model_validate(am_payload(am_alert(fingerprint=f"fp{i}")))
        return ingest_webhook(factory, payload, settings)

    results = run_together(deliver)
    assert not [r for r in results if isinstance(r, Exception)]
    assert count(factory, Incident) == 1
    assert count(factory, Alert) == WORKERS


def test_concurrent_runbook_triggers_respect_cooldown(factory, settings, make_engine_):
    # Every alert is in a different incident but every runbook targets the same thing.
    engine = make_engine_([runbook("rb", [noop_step("shared-target")])])
    alert_ids = []
    for i in range(WORKERS):
        payload = AlertmanagerWebhook.model_validate(
            am_payload(am_alert(fingerprint=f"fp{i}", service=f"svc{i}"))
        )
        alert_ids += ingest_webhook(factory, payload, settings).new_alert_ids

    results = run_together(lambda i: engine.on_new_alert(alert_ids[i]))
    assert not [r for r in results if isinstance(r, Exception)]
    with factory() as s:
        statuses = sorted(s.scalars(select(ActionExecution.status)))
    assert statuses.count("dry_run") == 1
    assert statuses.count("blocked") == WORKERS - 1


def test_concurrent_approvals_execute_once(factory, settings, make_engine_):
    engine = make_engine_([runbook("rb", [noop_step(requires_approval=True)])])
    payload = AlertmanagerWebhook.model_validate(am_payload(am_alert()))
    (alert_id,) = ingest_webhook(factory, payload, settings).new_alert_ids
    (action_id,) = engine.on_new_alert(alert_id)

    results = run_together(lambda i: engine.approve(action_id, f"user{i}"))
    ok = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, ActionStateError)]
    assert len(ok) == 1 and ok[0].status == "dry_run"
    assert len(conflicts) == WORKERS - 1
