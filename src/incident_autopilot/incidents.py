"""Incident lifecycle: triggered -> acknowledged -> mitigated -> resolved, plus the timeline."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from incident_autopilot.db import utcnow
from incident_autopilot.models import AlertStatus, Incident, IncidentStatus, TimelineEvent
from incident_autopilot.postmortem import render_postmortem

# Allowed forward transitions. Resolved is terminal: a new firing alert for the same
# group after resolution opens a new incident instead of reopening the old one.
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


class IncidentNotFoundError(LookupError):
    pass


class InvalidTransitionError(ValueError):
    pass


def add_event(
    session: Session,
    incident: Incident,
    kind: str,
    message: str,
    *,
    actor: str = "autopilot",
    data: dict[str, Any] | None = None,
    at: datetime | None = None,
) -> TimelineEvent:
    event = TimelineEvent(
        incident_id=incident.id,
        kind=kind,
        actor=actor,
        message=message,
        data=data or {},
        at=at or utcnow(),
    )
    session.add(event)
    return event


def get_incident_for_update(session: Session, incident_id: int) -> Incident:
    incident = session.execute(
        select(Incident)
        .where(Incident.id == incident_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if incident is None:
        raise IncidentNotFoundError(incident_id)
    return incident


def _check(incident: Incident, target: IncidentStatus) -> None:
    if target not in _TRANSITIONS[incident.status]:
        raise InvalidTransitionError(f"cannot move incident from {incident.status} to {target}")


def acknowledge(session: Session, incident_id: int, by: str, note: str | None = None) -> Incident:
    incident = get_incident_for_update(session, incident_id)
    _check(incident, IncidentStatus.ACKNOWLEDGED)
    now = utcnow()
    incident.status = IncidentStatus.ACKNOWLEDGED
    incident.acknowledged_at = now
    incident.acknowledged_by = by
    add_event(session, incident, "acknowledged", note or f"Acknowledged by {by}", actor=by, at=now)
    return incident


def mitigate(session: Session, incident_id: int, by: str, note: str | None = None) -> Incident:
    incident = get_incident_for_update(session, incident_id)
    _check(incident, IncidentStatus.MITIGATED)
    now = utcnow()
    if incident.acknowledged_at is None:
        # Mitigating is a stronger signal than acknowledging, so it also counts as the ack.
        incident.acknowledged_at = now
        incident.acknowledged_by = by
    incident.status = IncidentStatus.MITIGATED
    incident.mitigated_at = now
    add_event(session, incident, "mitigated", note or f"Marked mitigated by {by}", actor=by, at=now)
    return incident


def resolve(
    session: Session,
    incident: Incident,
    by: str,
    note: str | None = None,
    *,
    at: datetime | None = None,
) -> Incident:
    """Resolve an incident the caller has already locked, and draft its postmortem."""
    _check(incident, IncidentStatus.RESOLVED)
    now = at or utcnow()
    incident.status = IncidentStatus.RESOLVED
    incident.resolved_at = now
    incident.resolved_by = by
    incident.open_group_key = None
    ends = [a.ends_at for a in incident.alerts if a.ends_at is not None]
    incident.impact_ended_at = max(ends) if ends else now
    add_event(session, incident, "resolved", note or f"Resolved by {by}", actor=by, at=now)
    session.flush()
    session.expire(incident, ["events", "actions"])
    incident.postmortem_md = render_postmortem(incident)
    add_event(session, incident, "postmortem_drafted", "Postmortem draft generated", at=now)
    return incident


def resolve_by_id(session: Session, incident_id: int, by: str, note: str | None = None) -> Incident:
    incident = get_incident_for_update(session, incident_id)
    return resolve(session, incident, by, note)


def add_note(session: Session, incident_id: int, author: str, text: str) -> TimelineEvent:
    incident = session.get(Incident, incident_id)
    if incident is None:
        raise IncidentNotFoundError(incident_id)
    return add_event(session, incident, "note", text, actor=author)


def firing_alert_count(incident: Incident) -> int:
    return sum(1 for a in incident.alerts if a.status == AlertStatus.FIRING)
