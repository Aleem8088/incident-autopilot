from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from incident_autopilot import incidents as lifecycle
from incident_autopilot.config import Settings
from incident_autopilot.db import transaction
from incident_autopilot.ingest import ingest_webhook
from incident_autopilot.models import ActionExecution, Incident
from incident_autopilot.remediation import ActionNotFoundError, ActionStateError
from incident_autopilot.schemas import AlertmanagerWebhook
from tests.conftest import am_alert, am_payload, noop_step, runbook


def fire(factory: sessionmaker[Session], settings: Settings, **kwargs) -> list[int]:
    payload = AlertmanagerWebhook.model_validate(am_payload(am_alert(**kwargs)))
    return ingest_webhook(factory, payload, settings).new_alert_ids


def actions(factory: sessionmaker[Session]) -> list[ActionExecution]:
    with factory() as s:
        return list(s.scalars(select(ActionExecution).order_by(ActionExecution.id)))


def timeline_kinds(factory: sessionmaker[Session]) -> list[str]:
    with factory() as s:
        incident = s.scalars(select(Incident).order_by(Incident.id)).first()
        return [e.kind for e in incident.events]


def test_dry_run_is_the_default(factory, settings, make_engine_, recording_action):
    engine = make_engine_([runbook("rb", [noop_step()])])
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "dry_run"
    assert exe.target_key == "test:flaky-app"
    assert exe.result == {"would_run": "poke flaky-app"}
    assert recording_action.calls == []
    assert "action_dry_run" in timeline_kinds(factory)
    assert "runbook_matched" in timeline_kinds(factory)


def test_live_mode_executes_and_records_success(
    factory, settings_factory, make_engine_, recording_action
):
    cfg = settings_factory(dry_run=False)
    engine = make_engine_([runbook("rb", [noop_step()])], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "succeeded"
    assert exe.result == {"detail": "poked"}
    assert recording_action.calls == [{"target": "flaky-app"}]
    kinds = timeline_kinds(factory)
    assert kinds.index("action_started") < kinds.index("action_succeeded")


def test_live_failure_is_recorded_and_halts_runbook(
    factory, settings_factory, make_engine_, recording_action
):
    recording_action.ok = False
    cfg = settings_factory(dry_run=False)
    engine = make_engine_([runbook("rb", [noop_step("a"), noop_step("b")])], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "failed"
    assert "runbook_halted" in timeline_kinds(factory)
    assert len(recording_action.calls) == 1


def test_action_exception_becomes_failure(
    factory, settings_factory, make_engine_, recording_action
):
    recording_action.raises = RuntimeError("boom")
    cfg = settings_factory(dry_run=False)
    engine = make_engine_([runbook("rb", [noop_step()])], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "failed"
    assert "RuntimeError: boom" in exe.reason


def test_step_can_force_dry_run_in_live_mode(
    factory, settings_factory, make_engine_, recording_action
):
    cfg = settings_factory(dry_run=False)
    engine = make_engine_([runbook("rb", [noop_step(dry_run=True)])], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "dry_run"
    assert "step forces dry-run" in exe.reason
    assert recording_action.calls == []


def test_action_not_in_allowlist_is_blocked(factory, settings_factory, make_engine_):
    cfg = settings_factory(action_allowlist="http.request")
    engine = make_engine_([runbook("rb", [noop_step(), noop_step("x")])], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "blocked"
    assert "allowlist" in exe.reason
    assert "runbook_halted" in timeline_kinds(factory)


def test_unknown_action_type_is_blocked(factory, settings, make_engine_):
    rb = runbook("rb", [{"name": "x", "action": "does.not.exist", "params": {}}])
    engine = make_engine_([rb])
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "blocked" and "unknown action type" in exe.reason


def test_missing_template_label_is_blocked(factory, settings, make_engine_):
    engine = make_engine_([runbook("rb", [noop_step("{{ labels.nope }}")])])
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "blocked" and "labels.nope is not set" in exe.reason


def test_http_host_outside_allowlist_is_blocked(factory, settings, make_engine_):
    step = {
        "name": "call out",
        "action": "http.request",
        "params": {"url": "http://169.254.169.254/latest/meta-data"},
    }
    engine = make_engine_([runbook("rb", [step])])
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    (exe,) = actions(factory)
    assert exe.status == "blocked" and "not in the HTTP allowlist" in exe.reason


def test_cooldown_blocks_second_action_on_same_target(factory, settings, make_engine_, clock):
    engine = make_engine_([runbook("rb", [noop_step("shared")])])
    (a1,) = fire(factory, settings, fingerprint="a")
    engine.on_new_alert(a1)
    # Second incident (different service label) hitting the same target.
    (a2,) = fire(factory, settings, fingerprint="b", service="other")
    clock.advance(60)
    engine.on_new_alert(a2)
    first, second = actions(factory)
    assert first.status == "dry_run"
    assert second.status == "blocked"
    assert second.reason.startswith("cooldown: test:shared was acted on 60s ago")


def test_cooldown_expires(factory, settings, make_engine_, clock):
    engine = make_engine_([runbook("rb", [noop_step("shared")])])
    (a1,) = fire(factory, settings, fingerprint="a")
    engine.on_new_alert(a1)
    clock.advance(301)
    (a2,) = fire(factory, settings, fingerprint="b", service="other")
    engine.on_new_alert(a2)
    assert [a.status for a in actions(factory)] == ["dry_run", "dry_run"]


def test_rate_limit_per_target(factory, settings_factory, make_engine_, clock):
    cfg = settings_factory(cooldown_seconds=0, rate_limit_max_actions=2)
    engine = make_engine_([runbook("rb", [noop_step("shared")])], cfg)
    statuses = []
    for i in range(3):
        (alert_id,) = fire(factory, cfg, fingerprint=f"f{i}", service=f"svc{i}")
        engine.on_new_alert(alert_id)
        clock.advance(10)
    statuses = [a.status for a in actions(factory)]
    assert statuses == ["dry_run", "dry_run", "blocked"]
    assert actions(factory)[-1].reason.startswith("rate limit: 2 actions on test:shared")
    # Once the window has passed the target is usable again.
    clock.advance(3600)
    (alert_id,) = fire(factory, cfg, fingerprint="late", service="svc-late")
    engine.on_new_alert(alert_id)
    assert actions(factory)[-1].status == "dry_run"


def test_blast_radius_limits_targets_per_incident(factory, settings_factory, make_engine_):
    cfg = settings_factory(max_targets_per_incident=2)
    steps = [noop_step("one"), noop_step("two"), noop_step("three")]
    engine = make_engine_([runbook("rb", steps)], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    statuses = [a.status for a in actions(factory)]
    assert statuses == ["dry_run", "dry_run", "blocked"]
    assert "blast radius: incident already touched 2 target(s)" in actions(factory)[-1].reason


def test_blast_radius_counts_same_target_once(factory, settings_factory, make_engine_):
    cfg = settings_factory(max_targets_per_incident=1, cooldown_seconds=0)
    engine = make_engine_([runbook("rb", [noop_step("same"), noop_step("same")])], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    assert [a.status for a in actions(factory)] == ["dry_run", "dry_run"]


def test_global_action_budget(factory, settings_factory, make_engine_):
    cfg = settings_factory(global_max_actions_per_window=2)
    engine = make_engine_([runbook("rb", [noop_step()])], cfg)
    for i in range(3):
        (alert_id,) = fire(factory, cfg, fingerprint=f"f{i}", service=f"svc{i}")
        engine.on_new_alert(alert_id)
    statuses = [a.status for a in actions(factory)]
    assert statuses == ["dry_run", "dry_run", "blocked"]
    assert "across all targets" in actions(factory)[-1].reason


def test_blocked_and_rejected_actions_do_not_consume_budget(
    factory, settings_factory, make_engine_, clock
):
    cfg = settings_factory(action_allowlist="http.request", cooldown_seconds=300)
    engine = make_engine_([runbook("rb", [noop_step("shared")])], cfg)
    (a1,) = fire(factory, cfg, fingerprint="a")
    engine.on_new_alert(a1)
    assert actions(factory)[0].status == "blocked"
    cfg2 = settings_factory(cooldown_seconds=300)
    engine2 = make_engine_([runbook("rb", [noop_step("shared")])], cfg2)
    (a2,) = fire(factory, cfg2, fingerprint="b", service="other")
    engine2.on_new_alert(a2)
    assert actions(factory)[1].status == "dry_run"


def test_approval_pauses_runbook_and_approval_resumes_it(
    factory, settings, make_engine_, recording_action
):
    rb = runbook("rb", [noop_step("first", requires_approval=True), noop_step("second")])
    engine = make_engine_([rb])
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    (pending,) = actions(factory)
    assert pending.status == "pending_approval"
    assert pending.requires_approval

    approved = engine.approve(pending.id, "alice")
    assert approved.status == "dry_run"
    assert approved.decided_by == "alice"
    _first, second = actions(factory)
    assert second.status == "dry_run" and second.target_key == "test:second"
    kinds = timeline_kinds(factory)
    assert kinds.index("action_pending_approval") < kinds.index("action_approved")


def test_approval_required_by_action_type(factory, settings_factory, make_engine_):
    cfg = settings_factory(approval_required_actions="test.noop")
    engine = make_engine_([runbook("rb", [noop_step()])], cfg)
    (alert_id,) = fire(factory, cfg)
    engine.on_new_alert(alert_id)
    assert actions(factory)[0].status == "pending_approval"


def test_approved_action_still_respects_cooldown(factory, settings, make_engine_):
    rb_auto = runbook("auto", [noop_step("shared")])
    rb_gated = runbook(
        "gated",
        [noop_step("shared", requires_approval=True)],
        labels={"alertname": "Other"},
    )
    engine = make_engine_([rb_auto, rb_gated])
    (a1,) = fire(factory, settings, alertname="Other", fingerprint="o")
    engine.on_new_alert(a1)
    (a2,) = fire(factory, settings, fingerprint="h")
    engine.on_new_alert(a2)
    gated = next(a for a in actions(factory) if a.runbook == "gated")
    assert gated.status == "pending_approval"
    result = engine.approve(gated.id, "bob")
    assert result.status == "blocked" and result.reason.startswith("cooldown")


def test_reject(factory, settings, make_engine_):
    rb = runbook("rb", [noop_step(requires_approval=True), noop_step("next")])
    engine = make_engine_([rb])
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    (pending,) = actions(factory)
    rejected = engine.reject(pending.id, "carol", "not during the sale")
    assert rejected.status == "rejected"
    assert rejected.reason == "not during the sale"
    assert len(actions(factory)) == 1
    with pytest.raises(ActionStateError):
        engine.approve(pending.id, "carol")


def test_approve_unknown_action(make_engine_):
    with pytest.raises(ActionNotFoundError):
        make_engine_([]).approve(999, "x")


def test_approval_after_allowlist_change_is_blocked(factory, settings_factory, make_engine_):
    rb = runbook("rb", [noop_step(requires_approval=True)])
    engine = make_engine_([rb])
    (alert_id,) = fire(factory, engine.settings)
    engine.on_new_alert(alert_id)
    engine.settings = settings_factory(action_allowlist="http.request")
    result = engine.approve(actions(factory)[0].id, "dave")
    assert result.status == "blocked" and "allowlist" in result.reason


def test_approval_on_resolved_incident_is_blocked(factory, settings, make_engine_):
    engine = make_engine_([runbook("rb", [noop_step(requires_approval=True)])])
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    pending = actions(factory)[0]
    with transaction(factory) as s:
        lifecycle.resolve_by_id(s, pending.incident_id, "erin")
    result = engine.approve(pending.id, "erin")
    assert result.status == "blocked" and "already resolved" in result.reason


def test_each_step_runs_once_per_incident(factory, settings, make_engine_):
    engine = make_engine_([runbook("rb", [noop_step()])])
    (a1,) = fire(factory, settings, fingerprint="a", pod="1")
    (a2,) = fire(factory, settings, fingerprint="b", pod="2")
    engine.on_new_alert(a1)
    engine.on_new_alert(a2)
    engine.on_new_alert(a1)
    assert len(actions(factory)) == 1


def test_no_remediation_for_resolved_incident(factory, settings, make_engine_):
    engine = make_engine_([runbook("rb", [noop_step()])])
    (alert_id,) = fire(factory, settings)
    with factory() as s:
        incident_id = s.scalars(select(Incident.id)).one()
    with transaction(factory) as s:
        lifecycle.resolve_by_id(s, incident_id, "frank")
    assert engine.on_new_alert(alert_id) == []
    assert engine.on_new_alert(424242) == []


def test_runbook_match_filters_by_severity(factory, settings, make_engine_):
    rb = runbook("rb", [noop_step()], labels={"alertname": "HighErrorRate"}, severities=["sev1"])
    engine = make_engine_([rb])
    (alert_id,) = fire(factory, settings, severity="warning")
    assert engine.on_new_alert(alert_id) == []


def test_notify_hook_called_for_approval_and_failure(
    factory, settings_factory, make_engine_, recording_action
):
    calls = []
    cfg = settings_factory(dry_run=False)
    recording_action.ok = False
    engine = make_engine_(
        [
            runbook("gated", [noop_step("g", requires_approval=True)], labels={"alertname": "A"}),
            runbook("auto", [noop_step("x")], labels={"alertname": "B"}),
        ],
        cfg,
    )
    engine.notify_hook = lambda incident_id, kind: calls.append(kind)
    (a,) = fire(factory, cfg, alertname="A", fingerprint="a")
    (b,) = fire(factory, cfg, alertname="B", fingerprint="b")
    engine.on_new_alert(a)
    engine.on_new_alert(b)
    assert calls == ["approval_needed", "action_failed"]


def test_broken_notify_hook_does_not_break_remediation(factory, settings, make_engine_):
    engine = make_engine_([runbook("rb", [noop_step(requires_approval=True)])])

    def boom(_incident_id: int, _kind: str) -> None:
        raise RuntimeError("slack down")

    engine.notify_hook = boom
    (alert_id,) = fire(factory, settings)
    engine.on_new_alert(alert_id)
    assert actions(factory)[0].status == "pending_approval"
