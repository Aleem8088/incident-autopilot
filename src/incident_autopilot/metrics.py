"""Prometheus metrics the service exposes about itself."""

from __future__ import annotations

import logging
from collections.abc import Iterator

from prometheus_client import CollectorRegistry, Counter, Histogram
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from incident_autopilot.models import Incident, IncidentStatus

log = logging.getLogger(__name__)

# Seconds: 30s .. 24h. Wide on purpose; MTTR for real incidents spans orders of magnitude.
DURATION_BUCKETS = (30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 28800, 86400)


class OpenIncidentsCollector(Collector):
    """Reads the open-incident count from the database at scrape time.

    A gauge kept in process memory would be wrong after a restart and different on
    every replica; the database is the source of truth.
    """

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def collect(self) -> Iterator[GaugeMetricFamily]:
        family = GaugeMetricFamily(
            "incident_autopilot_incidents_open",
            "Incidents not yet resolved, by severity and status.",
            labels=["severity", "status"],
        )
        try:
            with self._factory() as session:
                rows = session.execute(
                    select(Incident.severity, Incident.status, func.count())
                    .where(Incident.status != IncidentStatus.RESOLVED)
                    .group_by(Incident.severity, Incident.status)
                ).all()
        except Exception:
            log.exception("could not read open incidents for metrics")
            return
        for severity, status, count in rows:
            family.add_metric([severity, status], count)
        yield family


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        self.alerts_received = Counter(
            "incident_autopilot_alerts_received_total",
            "Alerts received from Alertmanager, by what happened to them.",
            ["disposition"],
            registry=self.registry,
        )
        self.incidents_created = Counter(
            "incident_autopilot_incidents_created_total",
            "Incidents opened.",
            ["severity"],
            registry=self.registry,
        )
        self.mtta = Histogram(
            "incident_autopilot_mtta_seconds",
            "Time from incident opened to acknowledged.",
            ["severity"],
            buckets=DURATION_BUCKETS,
            registry=self.registry,
        )
        self.mttr = Histogram(
            "incident_autopilot_mttr_seconds",
            "Time from incident opened to resolved.",
            ["severity"],
            buckets=DURATION_BUCKETS,
            registry=self.registry,
        )
        self.remediation_actions = Counter(
            "incident_autopilot_remediation_actions_total",
            "Remediation action decisions and outcomes.",
            ["action", "result"],
            registry=self.registry,
        )
        self.notifications = Counter(
            "incident_autopilot_notifications_total",
            "Slack-compatible notifications, by final result.",
            ["result"],
            registry=self.registry,
        )

    def watch_open_incidents(self, factory: sessionmaker[Session]) -> None:
        self.registry.register(OpenIncidentsCollector(factory))

    def observe_ack(self, incident: Incident) -> None:
        if incident.acknowledged_at is not None:
            seconds = (incident.acknowledged_at - incident.triggered_at).total_seconds()
            self.mtta.labels(incident.severity).observe(max(seconds, 0.0))

    def observe_resolve(self, incident: Incident) -> None:
        if incident.resolved_at is not None:
            seconds = (incident.resolved_at - incident.triggered_at).total_seconds()
            self.mttr.labels(incident.severity).observe(max(seconds, 0.0))
