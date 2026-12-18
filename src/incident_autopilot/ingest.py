"""Turn Alertmanager webhook payloads into incidents.

Each alert is processed in its own short transaction. Correctness under retries and
concurrent deliveries comes from two database constraints rather than in-process locks:

* ``alerts (fingerprint, starts_at)`` is unique, so the same alert occurrence is stored
  once no matter how many times Alertmanager re-sends it.
* ``incidents.open_group_key`` is unique, so there is at most one open incident per group.

If two requests race, one of them hits an IntegrityError, rolls back and retries; on the
retry it finds the row the winner wrote.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from enum import Enum, auto

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from incident_autopilot import incidents as lifecycle
from incident_autopilot.config import SEVERITY_ORDER, Settings
from incident_autopilot.db import transaction, utcnow
from incident_autopilot.models import Alert, AlertStatus, Incident, IncidentStatus
from incident_autopilot.schemas import AlertmanagerWebhook, AMAlert

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5


class Disposition(Enum):
    NEW = auto()
    DUPLICATE = auto()
    RESOLVED = auto()
    IGNORED = auto()


@dataclass
class AlertResult:
    disposition: Disposition
    alert_id: int | None = None
    incident_id: int | None = None
    incident_created: bool = False
    incident_resolved: bool = False


@dataclass
class IngestOutcome:
    received: int = 0
    new_alert_ids: list[int] = field(default_factory=list)
    duplicates: int = 0
    resolved_alerts: int = 0
    ignored: int = 0
    incidents_created: list[int] = field(default_factory=list)
    incidents_resolved: list[int] = field(default_factory=list)


def group_key(group_labels: dict[str, str]) -> str:
    canonical = json.dumps(group_labels, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def more_severe(a: str, b: str) -> bool:
    return SEVERITY_ORDER.index(a) < SEVERITY_ORDER.index(b)


def _title(alert: AMAlert, group_labels: dict[str, str]) -> str:
    name = alert.labels.get("alertname", "Alert")
    scope = ", ".join(f"{k}={v}" for k, v in group_labels.items() if k != "alertname")
    title = f"{name} ({scope})" if scope else name
    return title[:300]


def ingest_webhook(
    factory: sessionmaker[Session], payload: AlertmanagerWebhook, settings: Settings
) -> IngestOutcome:
    outcome = IngestOutcome(received=len(payload.alerts))
    for am_alert in payload.alerts:
        result = ingest_alert(factory, am_alert, settings)
        if result.disposition is Disposition.NEW and result.alert_id is not None:
            outcome.new_alert_ids.append(result.alert_id)
        elif result.disposition is Disposition.DUPLICATE:
            outcome.duplicates += 1
        elif result.disposition is Disposition.RESOLVED:
            outcome.resolved_alerts += 1
        else:
            outcome.ignored += 1
        if result.incident_created and result.incident_id is not None:
            outcome.incidents_created.append(result.incident_id)
        if result.incident_resolved and result.incident_id is not None:
            outcome.incidents_resolved.append(result.incident_id)
    return outcome


def ingest_alert(
    factory: sessionmaker[Session], am_alert: AMAlert, settings: Settings
) -> AlertResult:
    last_error: IntegrityError | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with transaction(factory) as session:
                return _ingest_alert_tx(session, am_alert, settings)
        except IntegrityError as exc:
            # Lost a race on a unique constraint; the retry will see the winner's row.
            log.info("ingest conflict, retrying", extra={"attempt": attempt})
            last_error = exc
    raise RuntimeError("could not ingest alert after retries") from last_error


def _ingest_alert_tx(session: Session, am_alert: AMAlert, settings: Settings) -> AlertResult:
    now = utcnow()
    fingerprint = am_alert.effective_fingerprint()
    existing = session.execute(
        select(Alert)
        .where(Alert.fingerprint == fingerprint, Alert.starts_at == am_alert.starts_at)
        .with_for_update(key_share=True)
    ).scalar_one_or_none()

    if existing is not None:
        return _update_existing(session, existing, am_alert)

    if am_alert.status == "resolved":
        # A resolve for an occurrence we never saw firing: nothing to attach it to.
        return AlertResult(Disposition.IGNORED)

    group_labels = {k: am_alert.labels[k] for k in settings.group_by if k in am_alert.labels}
    key = group_key(group_labels)
    severity = settings.map_severity(am_alert.labels.get(settings.severity_label))

    incident = session.execute(
        select(Incident).where(Incident.open_group_key == key).with_for_update(key_share=True)
    ).scalar_one_or_none()
    created = incident is None
    if incident is None:
        incident = Incident(
            title=_title(am_alert, group_labels),
            status=IncidentStatus.TRIGGERED,
            severity=severity,
            group_key=key,
            group_labels=group_labels,
            open_group_key=key,
            triggered_at=now,
            impact_started_at=am_alert.starts_at,
        )
        session.add(incident)
        session.flush()
        lifecycle.add_event(
            session,
            incident,
            "incident_created",
            f"Incident opened at {severity.upper()} from alert {am_alert.labels.get('alertname')}",
            actor="alertmanager",
            data={"group_labels": group_labels},
            at=now,
        )

    alert = Alert(
        incident_id=incident.id,
        fingerprint=fingerprint,
        status=AlertStatus.FIRING,
        severity=severity,
        labels=am_alert.labels,
        annotations=am_alert.annotations,
        generator_url=am_alert.generator_url,
        starts_at=am_alert.starts_at,
        received_at=now,
        last_seen_at=now,
    )
    session.add(alert)
    session.flush()
    summary = am_alert.annotations.get("summary", "")
    lifecycle.add_event(
        session,
        incident,
        "alert_firing",
        f"{am_alert.labels.get('alertname', fingerprint)} firing"
        + (f": {summary}" if summary else ""),
        actor="alertmanager",
        data={"fingerprint": fingerprint, "labels": am_alert.labels},
        at=now,
    )

    if not created:
        if am_alert.starts_at < incident.impact_started_at:
            incident.impact_started_at = am_alert.starts_at
        if more_severe(severity, incident.severity):
            lifecycle.add_event(
                session,
                incident,
                "severity_changed",
                f"Severity raised from {incident.severity.upper()} to {severity.upper()}",
                data={"from": incident.severity, "to": severity},
                at=now,
            )
            incident.severity = severity

    return AlertResult(
        Disposition.NEW, alert_id=alert.id, incident_id=incident.id, incident_created=created
    )


def _update_existing(session: Session, existing: Alert, am_alert: AMAlert) -> AlertResult:
    if am_alert.status == "firing" or existing.status == AlertStatus.RESOLVED:
        existing.last_seen_at = utcnow()
        return AlertResult(
            Disposition.DUPLICATE, alert_id=existing.id, incident_id=existing.incident_id
        )

    incident = lifecycle.get_incident_for_update(session, existing.incident_id)
    existing.status = AlertStatus.RESOLVED
    existing.ends_at = am_alert.ends_at or utcnow()
    existing.last_seen_at = utcnow()
    lifecycle.add_event(
        session,
        incident,
        "alert_resolved",
        f"{existing.labels.get('alertname', existing.fingerprint)} resolved",
        actor="alertmanager",
        data={"fingerprint": existing.fingerprint},
    )
    session.flush()
    resolved_incident = False
    if incident.status != IncidentStatus.RESOLVED and lifecycle.firing_alert_count(incident) == 0:
        lifecycle.resolve(session, incident, by="alertmanager", note="All alerts resolved")
        resolved_incident = True
    return AlertResult(
        Disposition.RESOLVED,
        alert_id=existing.id,
        incident_id=incident.id,
        incident_resolved=resolved_incident,
    )
