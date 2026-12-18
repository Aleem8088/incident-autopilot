"""Wires ingestion, remediation, notifications and metrics together."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from incident_autopilot import incidents as lifecycle
from incident_autopilot.actions import ActionRegistry
from incident_autopilot.config import Settings
from incident_autopilot.db import transaction
from incident_autopilot.ingest import IngestOutcome, ingest_webhook
from incident_autopilot.metrics import Metrics
from incident_autopilot.models import ActionExecution, ActionStatus, Incident
from incident_autopilot.notifier import SlackNotifier, slack_escape
from incident_autopilot.postmortem import format_duration, mttr
from incident_autopilot.remediation import RemediationEngine
from incident_autopilot.runbooks import Runbook
from incident_autopilot.schemas import AlertmanagerWebhook

log = logging.getLogger(__name__)


@dataclass
class Autopilot:
    factory: sessionmaker[Session]
    settings: Settings
    metrics: Metrics
    notifier: SlackNotifier
    engine: RemediationEngine

    @classmethod
    def build(
        cls,
        factory: sessionmaker[Session],
        settings: Settings,
        registry: ActionRegistry,
        runbooks: list[Runbook],
        metrics: Metrics,
        notifier: SlackNotifier,
    ) -> Autopilot:
        engine = RemediationEngine(factory, settings, registry, runbooks, metrics)
        autopilot = cls(factory, settings, metrics, notifier, engine)
        engine.notify_hook = autopilot.notify
        return autopilot

    def ingest(self, payload: AlertmanagerWebhook) -> IngestOutcome:
        outcome = ingest_webhook(self.factory, payload, self.settings)
        m = self.metrics
        m.alerts_received.labels("new").inc(len(outcome.new_alert_ids))
        m.alerts_received.labels("duplicate").inc(outcome.duplicates)
        m.alerts_received.labels("resolved").inc(outcome.resolved_alerts)
        m.alerts_received.labels("ignored").inc(outcome.ignored)
        with self.factory() as session:
            for incident_id in outcome.incidents_created:
                incident = session.get(Incident, incident_id)
                if incident is not None:
                    m.incidents_created.labels(incident.severity).inc()
            for incident_id in outcome.incidents_resolved:
                incident = session.get(Incident, incident_id)
                if incident is not None:
                    m.observe_resolve(incident)
        return outcome

    def after_ingest(self, outcome: IngestOutcome) -> None:
        """Slow follow-up work, run after the webhook has already been answered."""
        for incident_id in outcome.incidents_created:
            self.notify(incident_id, "created")
        for alert_id in outcome.new_alert_ids:
            try:
                self.engine.on_new_alert(alert_id)
            except Exception:
                log.exception("remediation failed for alert %s", alert_id)
        for incident_id in outcome.incidents_resolved:
            self.notify(incident_id, "resolved")

    def notify(self, incident_id: int, kind: str) -> None:
        if not self.notifier.enabled:
            return
        with self.factory() as session:
            incident = session.get(Incident, incident_id)
            if incident is None:
                return
            text = self._message(session, incident, kind)
        result = self.notifier.send(text)
        self.metrics.notifications.labels("sent" if result.ok else "failed").inc()
        with transaction(self.factory) as session:
            incident = session.get(Incident, incident_id)
            if incident is None:
                return
            lifecycle.add_event(
                session,
                incident,
                "notification_sent" if result.ok else "notification_failed",
                f"Slack notification ({kind}): {result.detail} after {result.attempts} attempt(s)",
                data={"kind": kind, "attempts": result.attempts},
            )

    def _message(self, session: Session, incident: Incident, kind: str) -> str:
        base = self.settings.public_url.rstrip("/")
        link = f"{base}/api/v1/incidents/{incident.id}"
        head = f"[{incident.severity.upper()}] INC-{incident.id} {slack_escape(incident.title)}"
        if kind == "created":
            return f":rotating_light: *{head}* triggered\n<{link}|Open incident>"
        if kind == "resolved":
            took = format_duration(mttr(incident))
            who = slack_escape(incident.resolved_by or "?")
            return (
                f":white_check_mark: *{head}* resolved by {who}"
                f" after {took}\n<{link}/postmortem|Postmortem draft>"
            )
        if kind == "approval_needed":
            pending = session.scalars(
                select(ActionExecution).where(
                    ActionExecution.incident_id == incident.id,
                    ActionExecution.status == ActionStatus.PENDING_APPROVAL,
                )
            ).all()
            lines = [
                f"- #{a.id} {a.action_type} on {slack_escape(a.target_key)}: "
                f"POST {base}/api/v1/actions/{a.id}/approve"
                for a in pending
            ]
            return f":raised_hand: *{head}* remediation waiting for approval\n" + "\n".join(lines)
        return f":warning: *{head}* remediation action failed\n<{link}|Open incident>"
