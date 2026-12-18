"""HTTP API: Alertmanager webhook, incident REST API, health and metrics."""

from __future__ import annotations

import hmac
import logging
from collections.abc import Callable
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, selectinload, sessionmaker

from incident_autopilot import __version__
from incident_autopilot import incidents as lifecycle
from incident_autopilot.actions import ActionRegistry, default_registry
from incident_autopilot.config import Settings, get_settings
from incident_autopilot.db import make_engine, make_session_factory, transaction
from incident_autopilot.metrics import Metrics
from incident_autopilot.models import ActionExecution, Incident
from incident_autopilot.notifier import SlackNotifier
from incident_autopilot.postmortem import render_postmortem
from incident_autopilot.remediation import ActionNotFoundError, ActionStateError
from incident_autopilot.runbooks import Runbook, load_runbooks
from incident_autopilot.schemas import (
    ActionOut,
    ActorBody,
    AlertmanagerWebhook,
    AlertOut,
    IncidentDetail,
    IncidentSummary,
    NoteBody,
    RunbookOut,
    TimelineEventOut,
    WebhookResult,
)
from incident_autopilot.service import Autopilot

log = logging.getLogger(__name__)

_bearer = HTTPBearer(auto_error=False)


def _token_checker(expected: str) -> Callable[..., None]:
    def check(
        creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        if creds is None or not hmac.compare_digest(creds.credentials.encode(), expected.encode()):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "missing or invalid bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return check


def _detail(incident: Incident) -> IncidentDetail:
    return IncidentDetail(
        **IncidentSummary.model_validate(incident).model_dump(),
        impact_started_at=incident.impact_started_at,
        impact_ended_at=incident.impact_ended_at,
        alerts=[AlertOut.model_validate(a) for a in incident.alerts],
        timeline=[TimelineEventOut.model_validate(e) for e in incident.events],
        actions=[ActionOut.model_validate(a) for a in incident.actions],
    )


def create_app(
    settings: Settings | None = None,
    *,
    engine: Engine | None = None,
    registry: ActionRegistry | None = None,
    runbooks: list[Runbook] | None = None,
    notifier: SlackNotifier | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    engine = engine or make_engine(settings.database_url)
    factory: sessionmaker[Session] = make_session_factory(engine)
    registry = registry or default_registry()
    if runbooks is None:
        runbooks = load_runbooks(settings.runbooks_dir)
    if notifier is None:
        url = settings.slack_webhook_url.get_secret_value() if settings.slack_webhook_url else None
        notifier = SlackNotifier(
            url,
            max_attempts=settings.notify_max_attempts,
            backoff_base=settings.notify_backoff_base_seconds,
            backoff_max=settings.notify_backoff_max_seconds,
        )
    metrics = Metrics()
    metrics.watch_open_incidents(factory)
    autopilot = Autopilot.build(factory, settings, registry, runbooks, metrics, notifier)
    log.info(
        "loaded %d runbook(s); dry_run=%s; allowlist=%s",
        len(runbooks),
        settings.dry_run,
        settings.action_allowlist,
    )

    app = FastAPI(title="incident-autopilot", version=__version__)
    app.state.autopilot = autopilot
    webhook_auth = Depends(_token_checker(settings.webhook_token.get_secret_value()))
    api_auth = Depends(_token_checker(settings.api_token.get_secret_value()))

    @app.exception_handler(lifecycle.IncidentNotFoundError)
    def _incident_404(_: Request, exc: lifecycle.IncidentNotFoundError) -> JSONResponse:
        return JSONResponse({"detail": f"incident {exc} not found"}, status_code=404)

    @app.exception_handler(ActionNotFoundError)
    def _action_404(_: Request, exc: ActionNotFoundError) -> JSONResponse:
        return JSONResponse({"detail": f"action {exc} not found"}, status_code=404)

    @app.exception_handler(lifecycle.InvalidTransitionError)
    @app.exception_handler(ActionStateError)
    def _conflict(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    # ---------------------------------------------------------------- probes

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> Response:
        try:
            with factory() as session:
                session.execute(text("SELECT 1"))
        except Exception:
            log.exception("readiness check failed")
            return JSONResponse({"status": "database unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.get("/metrics", include_in_schema=False)
    def prom_metrics() -> Response:
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    # --------------------------------------------------------------- webhook

    @app.post("/api/v1/alertmanager", dependencies=[webhook_auth])
    def alertmanager_webhook(
        payload: AlertmanagerWebhook, background: BackgroundTasks
    ) -> WebhookResult:
        outcome = autopilot.ingest(payload)
        background.add_task(autopilot.after_ingest, outcome)
        return WebhookResult(
            received=outcome.received,
            new_alerts=len(outcome.new_alert_ids),
            duplicates=outcome.duplicates,
            resolved_alerts=outcome.resolved_alerts,
            ignored=outcome.ignored,
            incidents_created=outcome.incidents_created,
            incidents_resolved=outcome.incidents_resolved,
        )

    # ------------------------------------------------------------- incidents

    @app.get("/api/v1/incidents", dependencies=[api_auth])
    def list_incidents(
        status_filter: Annotated[str | None, Query(alias="status")] = None,
        severity: str | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[IncidentSummary]:
        query = select(Incident).order_by(Incident.id.desc()).limit(limit).offset(offset)
        if status_filter:
            query = query.where(Incident.status == status_filter)
        if severity:
            query = query.where(Incident.severity == severity)
        with factory() as session:
            return [IncidentSummary.model_validate(i) for i in session.scalars(query)]

    def _load(session: Session, incident_id: int) -> Incident:
        incident = session.execute(
            select(Incident)
            .where(Incident.id == incident_id)
            .options(
                selectinload(Incident.alerts),
                selectinload(Incident.events),
                selectinload(Incident.actions),
            )
        ).scalar_one_or_none()
        if incident is None:
            raise lifecycle.IncidentNotFoundError(incident_id)
        return incident

    @app.get("/api/v1/incidents/{incident_id}", dependencies=[api_auth])
    def get_incident(incident_id: int) -> IncidentDetail:
        with factory() as session:
            return _detail(_load(session, incident_id))

    @app.post("/api/v1/incidents/{incident_id}/ack", dependencies=[api_auth])
    def ack(incident_id: int, body: ActorBody) -> IncidentSummary:
        with transaction(factory) as session:
            incident = lifecycle.acknowledge(session, incident_id, body.by, body.note)
            out = IncidentSummary.model_validate(incident)
        metrics.observe_ack(incident)
        return out

    @app.post("/api/v1/incidents/{incident_id}/mitigate", dependencies=[api_auth])
    def mitigate(incident_id: int, body: ActorBody) -> IncidentSummary:
        with transaction(factory) as session:
            incident = lifecycle.mitigate(session, incident_id, body.by, body.note)
            out = IncidentSummary.model_validate(incident)
        if incident.acknowledged_at == incident.mitigated_at:
            metrics.observe_ack(incident)  # mitigation without a prior ack counts as the ack
        return out

    @app.post("/api/v1/incidents/{incident_id}/resolve", dependencies=[api_auth])
    def resolve(incident_id: int, body: ActorBody, background: BackgroundTasks) -> IncidentSummary:
        with transaction(factory) as session:
            incident = lifecycle.resolve_by_id(session, incident_id, body.by, body.note)
            out = IncidentSummary.model_validate(incident)
        metrics.observe_resolve(incident)
        background.add_task(autopilot.notify, incident_id, "resolved")
        return out

    @app.post(
        "/api/v1/incidents/{incident_id}/notes",
        dependencies=[api_auth],
        status_code=status.HTTP_201_CREATED,
    )
    def add_note(incident_id: int, body: NoteBody) -> TimelineEventOut:
        with transaction(factory) as session:
            event = lifecycle.add_note(session, incident_id, body.author, body.text)
            session.flush()
            return TimelineEventOut.model_validate(event)

    @app.get(
        "/api/v1/incidents/{incident_id}/postmortem",
        dependencies=[api_auth],
        response_class=PlainTextResponse,
    )
    def postmortem(incident_id: int, fresh: bool = False) -> PlainTextResponse:
        """Stored draft from resolution time, or a live render (open incident / ?fresh=true)."""
        with factory() as session:
            incident = _load(session, incident_id)
            body = incident.postmortem_md
            if body is None or fresh:
                body = render_postmortem(incident)
        return PlainTextResponse(body, media_type="text/markdown; charset=utf-8")

    # --------------------------------------------------------------- actions

    @app.get("/api/v1/actions", dependencies=[api_auth])
    def list_actions(
        status_filter: Annotated[str | None, Query(alias="status")] = None,
        incident_id: int | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[ActionOut]:
        query = select(ActionExecution).order_by(ActionExecution.id.desc()).limit(limit)
        if status_filter:
            query = query.where(ActionExecution.status == status_filter)
        if incident_id is not None:
            query = query.where(ActionExecution.incident_id == incident_id)
        with factory() as session:
            return [ActionOut.model_validate(a) for a in session.scalars(query)]

    @app.post("/api/v1/actions/{action_id}/approve", dependencies=[api_auth])
    def approve(action_id: int, body: ActorBody) -> ActionOut:
        return ActionOut.model_validate(autopilot.engine.approve(action_id, body.by))

    @app.post("/api/v1/actions/{action_id}/reject", dependencies=[api_auth])
    def reject(action_id: int, body: ActorBody) -> ActionOut:
        return ActionOut.model_validate(autopilot.engine.reject(action_id, body.by, body.note))

    @app.get("/api/v1/runbooks", dependencies=[api_auth])
    def list_runbooks() -> list[RunbookOut]:
        return [
            RunbookOut(
                name=rb.name,
                description=rb.description,
                match=rb.match.model_dump(),
                steps=[s.model_dump() for s in rb.steps],
            )
            for rb in autopilot.engine.runbooks
        ]

    return app
