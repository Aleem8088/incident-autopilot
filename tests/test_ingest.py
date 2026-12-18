from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from incident_autopilot.config import Settings
from incident_autopilot.ingest import Disposition, group_key, ingest_alert, ingest_webhook
from incident_autopilot.models import Alert, Incident, TimelineEvent
from incident_autopilot.schemas import AlertmanagerWebhook, AMAlert
from tests.conftest import T0, am_alert, am_payload


def _ingest(factory: sessionmaker[Session], settings: Settings, *alerts: dict) -> object:
    return ingest_webhook(
        factory, AlertmanagerWebhook.model_validate(am_payload(*alerts)), settings
    )


def _count(factory: sessionmaker[Session], model: type) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(model)) or 0


def test_first_alert_opens_incident(factory, settings):
    outcome = _ingest(factory, settings, am_alert())
    assert len(outcome.incidents_created) == 1
    with factory() as s:
        incident = s.get(Incident, outcome.incidents_created[0])
        assert incident.status == "triggered"
        assert incident.severity == "sev1"
        assert incident.group_labels == {
            "alertname": "HighErrorRate",
            "namespace": "demo",
            "service": "flaky-app",
        }
        assert incident.title == "HighErrorRate (namespace=demo, service=flaky-app)"
        assert incident.impact_started_at == T0
        kinds = [e.kind for e in incident.events]
        assert kinds == ["incident_created", "alert_firing"]


def test_redelivery_is_idempotent(factory, settings):
    first = _ingest(factory, settings, am_alert())
    events_after_first = _count(factory, TimelineEvent)
    second = _ingest(factory, settings, am_alert())
    third = _ingest(factory, settings, am_alert())
    assert second.duplicates == 1 and third.duplicates == 1
    assert second.incidents_created == [] and second.new_alert_ids == []
    assert _count(factory, Incident) == 1
    assert _count(factory, Alert) == 1
    assert _count(factory, TimelineEvent) == events_after_first
    assert first.new_alert_ids


def test_alerts_with_same_group_labels_share_an_incident(factory, settings):
    _ingest(factory, settings, am_alert(fingerprint="a", pod="p1"))
    outcome = _ingest(factory, settings, am_alert(fingerprint="b", pod="p2"))
    assert outcome.incidents_created == []
    assert _count(factory, Incident) == 1
    assert _count(factory, Alert) == 2


def test_different_group_labels_open_separate_incidents(factory, settings):
    _ingest(factory, settings, am_alert(fingerprint="a"))
    _ingest(factory, settings, am_alert(fingerprint="b", service="checkout"))
    assert _count(factory, Incident) == 2


def test_group_by_is_configurable(factory, settings_factory):
    cfg = settings_factory(group_by="namespace")
    _ingest(factory, cfg, am_alert("A", fingerprint="a"))
    _ingest(factory, cfg, am_alert("B", fingerprint="b", service="other"))
    assert _count(factory, Incident) == 1


def test_severity_escalates_but_never_downgrades(factory, settings):
    _ingest(factory, settings, am_alert(fingerprint="a", severity="warning"))
    _ingest(factory, settings, am_alert(fingerprint="b", severity="critical"))
    _ingest(factory, settings, am_alert(fingerprint="c", severity="info"))
    with factory() as s:
        incident = s.scalars(select(Incident)).one()
        assert incident.severity == "sev1"
        changes = [e for e in incident.events if e.kind == "severity_changed"]
        assert len(changes) == 1
        assert changes[0].data == {"from": "sev3", "to": "sev1"}


def test_unknown_or_missing_severity_uses_default(factory, settings):
    _ingest(factory, settings, am_alert(fingerprint="a", severity="weird"))
    with factory() as s:
        assert s.scalars(select(Incident)).one().severity == "sev3"


def test_earlier_alert_moves_impact_start(factory, settings):
    _ingest(factory, settings, am_alert(fingerprint="a"))
    _ingest(factory, settings, am_alert(fingerprint="b", starts_at=T0 - timedelta(minutes=5)))
    with factory() as s:
        assert s.scalars(select(Incident)).one().impact_started_at == T0 - timedelta(minutes=5)


def test_resolving_all_alerts_resolves_incident_and_drafts_postmortem(factory, settings):
    _ingest(factory, settings, am_alert(fingerprint="a"), am_alert(fingerprint="b"))
    partial = _ingest(
        factory,
        settings,
        am_alert(fingerprint="a", status="resolved", ends_at=T0 + timedelta(minutes=3)),
    )
    assert partial.resolved_alerts == 1 and partial.incidents_resolved == []
    with factory() as s:
        assert s.scalars(select(Incident)).one().status == "triggered"

    done = _ingest(
        factory,
        settings,
        am_alert(fingerprint="b", status="resolved", ends_at=T0 + timedelta(minutes=7)),
    )
    assert len(done.incidents_resolved) == 1
    with factory() as s:
        incident = s.scalars(select(Incident)).one()
        assert incident.status == "resolved"
        assert incident.resolved_by == "alertmanager"
        assert incident.open_group_key is None
        assert incident.impact_ended_at == T0 + timedelta(minutes=7)
        assert incident.postmortem_md and "## Root cause" in incident.postmortem_md
        assert [e.kind for e in incident.events][-2:] == ["resolved", "postmortem_drafted"]


def test_repeated_resolve_is_a_duplicate(factory, settings):
    _ingest(factory, settings, am_alert())
    _ingest(factory, settings, am_alert(status="resolved", ends_at=T0 + timedelta(minutes=1)))
    again = _ingest(
        factory, settings, am_alert(status="resolved", ends_at=T0 + timedelta(minutes=1))
    )
    assert again.duplicates == 1 and again.incidents_resolved == []


def test_resolve_for_unknown_alert_is_ignored(factory, settings):
    outcome = _ingest(factory, settings, am_alert(status="resolved", ends_at=T0))
    assert outcome.ignored == 1
    assert _count(factory, Incident) == 0


def test_refire_after_resolution_opens_new_incident(factory, settings):
    _ingest(factory, settings, am_alert())
    _ingest(factory, settings, am_alert(status="resolved", ends_at=T0 + timedelta(minutes=1)))
    outcome = _ingest(factory, settings, am_alert(starts_at=T0 + timedelta(minutes=10)))
    assert len(outcome.incidents_created) == 1
    with factory() as s:
        statuses = sorted(i.status for i in s.scalars(select(Incident)))
    assert statuses == ["resolved", "triggered"]


def test_manually_resolved_incident_is_not_reopened_by_repeats(factory, settings):
    from incident_autopilot import incidents as lifecycle
    from incident_autopilot.db import transaction

    created = _ingest(factory, settings, am_alert())
    with transaction(factory) as s:
        lifecycle.resolve_by_id(s, created.incidents_created[0], "alice")
    repeat = _ingest(factory, settings, am_alert())
    assert repeat.duplicates == 1
    late = _ingest(factory, settings, am_alert(status="resolved", ends_at=T0 + timedelta(hours=1)))
    assert late.resolved_alerts == 1 and late.incidents_resolved == []
    assert _count(factory, Incident) == 1


def test_missing_fingerprint_falls_back_to_label_hash(factory, settings):
    a = AMAlert.model_validate(am_alert(fingerprint=None))
    b = AMAlert.model_validate(am_alert(fingerprint=None))
    assert a.effective_fingerprint() == b.effective_fingerprint()
    assert ingest_alert(factory, a, settings).disposition is Disposition.NEW
    assert ingest_alert(factory, b, settings).disposition is Disposition.DUPLICATE


def test_zero_ends_at_is_treated_as_unset():
    alert = AMAlert.model_validate(am_alert())
    assert alert.ends_at is None


def test_group_key_is_order_independent():
    assert group_key({"a": "1", "b": "2"}) == group_key({"b": "2", "a": "1"})
