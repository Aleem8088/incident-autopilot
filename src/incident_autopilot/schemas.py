"""Request/response models, including the Alertmanager webhook payload (version 4)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AMAlert(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    status: Literal["firing", "resolved"]
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: datetime = Field(alias="startsAt")
    ends_at: datetime | None = Field(default=None, alias="endsAt")
    generator_url: str | None = Field(default=None, alias="generatorURL")
    fingerprint: str = ""

    @field_validator("starts_at", "ends_at")
    @classmethod
    def _require_tz(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("timestamps must include a timezone")
        return value

    @field_validator("ends_at")
    @classmethod
    def _zero_time_is_none(cls, value: datetime | None) -> datetime | None:
        # Alertmanager sends 0001-01-01T00:00:00Z for alerts that have no end yet.
        if value is not None and value.year <= 1:
            return None
        return value

    def effective_fingerprint(self) -> str:
        if self.fingerprint:
            return self.fingerprint[:64]
        canonical = json.dumps(self.labels, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


class AlertmanagerWebhook(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    version: str = "4"
    group_key: str = Field(default="", alias="groupKey")
    status: Literal["firing", "resolved"] = "firing"
    receiver: str = ""
    group_labels: dict[str, str] = Field(default_factory=dict, alias="groupLabels")
    common_labels: dict[str, str] = Field(default_factory=dict, alias="commonLabels")
    external_url: str = Field(default="", alias="externalURL")
    alerts: list[AMAlert] = Field(max_length=1000)


class WebhookResult(BaseModel):
    received: int
    new_alerts: int
    duplicates: int
    resolved_alerts: int
    ignored: int
    incidents_created: list[int]
    incidents_resolved: list[int]


class ActorBody(BaseModel):
    by: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=5000)


class NoteBody(BaseModel):
    author: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=5000)


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    fingerprint: str
    status: str
    severity: str
    labels: dict[str, str]
    annotations: dict[str, str]
    starts_at: datetime
    ends_at: datetime | None


class TimelineEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    at: datetime
    kind: str
    actor: str
    message: str
    data: dict[str, Any]


class ActionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: int
    runbook: str
    step_index: int
    action_type: str
    target_key: str
    params: dict[str, Any]
    status: str
    reason: str | None
    result: dict[str, Any] | None
    requires_approval: bool
    requested_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None


class IncidentSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    status: str
    severity: str
    group_labels: dict[str, str]
    triggered_at: datetime
    acknowledged_at: datetime | None
    acknowledged_by: str | None
    mitigated_at: datetime | None
    resolved_at: datetime | None
    resolved_by: str | None


class IncidentDetail(IncidentSummary):
    impact_started_at: datetime
    impact_ended_at: datetime | None
    alerts: list[AlertOut]
    timeline: list[TimelineEventOut]
    actions: list[ActionOut]


class RunbookOut(BaseModel):
    name: str
    description: str
    match: dict[str, Any]
    steps: list[dict[str, Any]]
