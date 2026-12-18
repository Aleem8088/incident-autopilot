from __future__ import annotations

from datetime import timedelta

import pytest

from incident_autopilot.models import ActionExecution, Alert, Incident, TimelineEvent
from incident_autopilot.postmortem import HUMAN_SECTIONS, format_duration, render_postmortem
from tests.conftest import T0


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (59, "59s"), (61, "1m 01s"), (3600, "1h 00m 00s"), (3725, "1h 02m 05s")],
)
def test_format_duration(seconds, text):
    assert format_duration(timedelta(seconds=seconds)) == text


def test_format_duration_unknown_or_negative():
    assert format_duration(None) == "n/a"
    assert format_duration(timedelta(seconds=-5)) == "n/a"


def make_incident(with_actions: bool = True) -> Incident:
    incident = Incident(
        id=7,
        title="HighErrorRate (namespace=demo, service=flaky-app)",
        status="resolved",
        severity="sev1",
        group_labels={"service": "flaky-app", "namespace": "demo"},
        impact_started_at=T0 - timedelta(minutes=2),
        triggered_at=T0,
        acknowledged_at=T0 + timedelta(minutes=3),
        acknowledged_by="alice",
        resolved_at=T0 + timedelta(minutes=20),
        resolved_by="alertmanager",
        impact_ended_at=T0 + timedelta(minutes=19),
    )
    incident.alerts = [
        Alert(
            fingerprint="abc",
            status="resolved",
            severity="sev1",
            labels={"alertname": "HighErrorRate"},
            annotations={"summary": "5xx | spiking"},
            starts_at=T0 - timedelta(minutes=2),
            ends_at=T0 + timedelta(minutes=19),
        )
    ]
    incident.events = [
        TimelineEvent(at=T0, kind="incident_created", actor="alertmanager", message="opened"),
        TimelineEvent(at=T0, kind="note", actor="bob", message="line1\nline2"),
    ]
    incident.actions = (
        [
            ActionExecution(
                id=3,
                runbook="rb",
                step_index=0,
                action_type="http.request",
                target_key="http:POST flaky-app/admin/reset",
                status="dry_run",
                reason="dry run (global dry-run); would have run: POST http://flaky-app",
            )
        ]
        if with_actions
        else []
    )
    return incident


def test_postmortem_contains_metrics_actions_timeline_and_blank_sections():
    md = render_postmortem(make_incident(), generated_at=T0 + timedelta(hours=1))
    assert md.startswith("# Postmortem draft: INC-7 HighErrorRate")
    assert "| Severity | SEV1 |" in md
    assert "| Alert group | namespace=demo, service=flaky-app |" in md
    assert "| Impact duration | 21m 00s |" in md
    assert "| Detection delay (first alert to incident) | 2m 00s |" in md
    assert "| Time to acknowledge (MTTA) | 3m 00s |" in md
    assert "| Time to resolve (MTTR) | 20m 00s |" in md
    assert "by alice" in md and "by alertmanager" in md
    assert "5xx \\| spiking" in md
    assert "| 3 | rb step 1 | http.request | http:POST flaky-app/admin/reset | dry_run |" in md
    assert "line1 line2" in md
    for section in HUMAN_SECTIONS:
        assert f"## {section}\n\n_To be written._" in md
    assert "## Action items" in md


def test_postmortem_without_actions_or_ack():
    incident = make_incident(with_actions=False)
    incident.acknowledged_at = None
    incident.acknowledged_by = None
    md = render_postmortem(incident)
    assert "No automated remediation ran for this incident." in md
    assert "| Time to acknowledge (MTTA) | n/a |" in md
