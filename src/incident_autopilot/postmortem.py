"""Render a postmortem draft (markdown) from an incident and its timeline."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from incident_autopilot.db import utcnow

if TYPE_CHECKING:
    from incident_autopilot.models import Incident

HUMAN_SECTIONS = (
    "Root cause",
    "Contributing factors",
    "What went well",
    "What went poorly",
    "Where we got lucky",
)


def format_duration(delta: timedelta | None) -> str:
    if delta is None:
        return "n/a"
    total = int(delta.total_seconds())
    if total < 0:
        return "n/a"
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def _ts(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S UTC") if value else "n/a"


def _cell(value: object) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _delta(end: datetime | None, start: datetime | None) -> timedelta | None:
    if end is None or start is None:
        return None
    return end - start


def mtta(incident: Incident) -> timedelta | None:
    return _delta(incident.acknowledged_at, incident.triggered_at)


def mttr(incident: Incident) -> timedelta | None:
    return _delta(incident.resolved_at, incident.triggered_at)


def render_postmortem(incident: Incident, generated_at: datetime | None = None) -> str:
    generated_at = generated_at or utcnow()
    group = ", ".join(f"{k}={v}" for k, v in sorted(incident.group_labels.items())) or "n/a"
    ack = _ts(incident.acknowledged_at)
    if incident.acknowledged_by:
        ack += f" by {incident.acknowledged_by}"
    resolved = _ts(incident.resolved_at)
    if incident.resolved_by:
        resolved += f" by {incident.resolved_by}"

    lines = [
        f"# Postmortem draft: INC-{incident.id} {incident.title}",
        "",
        f"> Drafted by incident-autopilot from the incident timeline at {_ts(generated_at)}.",
        "> Everything below the timeline is for humans to fill in. Blameless, please.",
        "",
        "## Summary",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Incident | INC-{incident.id} |",
        f"| Severity | {incident.severity.upper()} |",
        f"| Status | {incident.status} |",
        f"| Alert group | {_cell(group)} |",
        f"| Impact start (first alert) | {_ts(incident.impact_started_at)} |",
        f"| Impact end | {_ts(incident.impact_ended_at)} |",
        "| Impact duration | "
        f"{format_duration(_delta(incident.impact_ended_at, incident.impact_started_at))} |",
        f"| Incident opened | {_ts(incident.triggered_at)} |",
        "| Detection delay (first alert to incident) | "
        f"{format_duration(_delta(incident.triggered_at, incident.impact_started_at))} |",
        f"| Acknowledged | {_cell(ack)} |",
        f"| Resolved | {_cell(resolved)} |",
        f"| Time to acknowledge (MTTA) | {format_duration(mtta(incident))} |",
        f"| Time to resolve (MTTR) | {format_duration(mttr(incident))} |",
        "",
        "## Alerts",
        "",
        "| Alert | Severity | Started | Ended | Summary |",
        "| --- | --- | --- | --- | --- |",
    ]
    for alert in incident.alerts:
        summary = alert.annotations.get("summary") or alert.annotations.get("description", "")
        lines.append(
            f"| {_cell(alert.labels.get('alertname', alert.fingerprint))} "
            f"| {alert.severity.upper()} | {_ts(alert.starts_at)} | {_ts(alert.ends_at)} "
            f"| {_cell(summary)} |"
        )

    lines += ["", "## Actions taken", ""]
    if incident.actions:
        lines += [
            "| # | Runbook | Action | Target | Outcome | Decided by | Detail |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for action in incident.actions:
            lines.append(
                f"| {action.id} | {_cell(action.runbook)} step {action.step_index + 1} "
                f"| {_cell(action.action_type)} | {_cell(action.target_key)} "
                f"| {action.status} | {_cell(action.decided_by or 'autopilot')} "
                f"| {_cell(action.reason)} |"
            )
    else:
        lines.append("No automated remediation ran for this incident.")

    lines += [
        "",
        "## Timeline",
        "",
        "| Time (UTC) | Actor | Event | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for event in incident.events:
        lines.append(
            f"| {_ts(event.at)} | {_cell(event.actor)} | {event.kind} | {_cell(event.message)} |"
        )

    for section in HUMAN_SECTIONS:
        lines += ["", f"## {section}", "", "_To be written._"]
    lines += [
        "",
        "## Action items",
        "",
        "| Action item | Owner | Priority | Ticket |",
        "| --- | --- | --- | --- |",
        "|  |  |  |  |",
        "",
    ]
    return "\n".join(lines)
