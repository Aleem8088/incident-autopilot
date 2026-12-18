from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from incident_autopilot.actions import Action, ActionRegistry, ActionResult, ActionValidationError
from incident_autopilot.actions.http import HttpRequestAction
from incident_autopilot.app import create_app
from incident_autopilot.config import Settings
from incident_autopilot.db import Base, make_engine, make_session_factory
from incident_autopilot.metrics import Metrics
from incident_autopilot.notifier import SlackNotifier
from incident_autopilot.remediation import RemediationEngine
from incident_autopilot.runbooks import Runbook

WEBHOOK_TOKEN = "test-webhook-token-0123456789"
API_TOKEN = "test-api-token-0123456789abcd"
T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


class RecordingAction(Action):
    """Test action: target comes from params, outcome is configurable."""

    type = "test.noop"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.ok = True
        self.raises: Exception | None = None

    def validate(self, params: dict[str, Any], settings: Settings) -> dict[str, Any]:
        if "target" not in params:
            raise ActionValidationError("target is required")
        return {"target": str(params["target"])}

    def target_key(self, params: dict[str, Any]) -> str:
        return f"test:{params['target']}"

    def describe(self, params: dict[str, Any]) -> str:
        return f"poke {params['target']}"

    def execute(self, params: dict[str, Any], settings: Settings) -> ActionResult:
        self.calls.append(params)
        if self.raises is not None:
            raise self.raises
        return ActionResult(self.ok, "poked" if self.ok else "poke failed")


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return os.environ.get("AUTOPILOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}"


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    eng = make_engine(db_url)
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def settings_factory(db_url: str, tmp_path: Path) -> Callable[..., Settings]:
    def build(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "database_url": db_url,
            "webhook_token": WEBHOOK_TOKEN,
            "api_token": API_TOKEN,
            "runbooks_dir": tmp_path,
            "dry_run": True,
            "action_allowlist": ["test.noop", "http.request", "kubernetes.rollout_restart"],
            "approval_required_actions": ["kubernetes.scale"],
            "http_action_allowed_hosts": ["flaky-app"],
            "k8s_allowed_namespaces": ["demo"],
            "cooldown_seconds": 300,
            "rate_limit_window_seconds": 3600,
            "rate_limit_max_actions": 3,
            "max_targets_per_incident": 2,
            "global_max_actions_per_window": 10,
            "notify_backoff_base_seconds": 0,
            "notify_backoff_max_seconds": 0,
        }
        values.update(overrides)
        return Settings(**values)

    return build


@pytest.fixture
def settings(settings_factory: Callable[..., Settings]) -> Settings:
    return settings_factory()


@pytest.fixture
def recording_action() -> RecordingAction:
    return RecordingAction()


@pytest.fixture
def registry(recording_action: RecordingAction) -> ActionRegistry:
    reg = ActionRegistry()
    reg.register(recording_action)
    reg.register(HttpRequestAction(transport=httpx.MockTransport(lambda r: httpx.Response(200))))
    return reg


def runbook(name: str, steps: list[dict[str, Any]], **match: Any) -> Runbook:
    match = match or {"labels": {"alertname": "HighErrorRate"}}
    return Runbook.model_validate({"name": name, "match": match, "steps": steps})


def noop_step(target: str = "{{ labels.service }}", **extra: Any) -> dict[str, Any]:
    return {"name": f"poke {target}", "action": "test.noop", "params": {"target": target}, **extra}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_engine_(
    factory: sessionmaker[Session],
    settings: Settings,
    registry: ActionRegistry,
    clock: FakeClock,
) -> Callable[..., RemediationEngine]:
    def build(runbooks: list[Runbook], cfg: Settings | None = None) -> RemediationEngine:
        return RemediationEngine(
            factory, cfg or settings, registry, runbooks, Metrics(), clock=clock
        )

    return build


def am_alert(
    alertname: str = "HighErrorRate",
    *,
    status: str = "firing",
    fingerprint: str | None = "fp-1",
    starts_at: datetime = T0,
    ends_at: datetime | None = None,
    severity: str = "critical",
    **labels: str,
) -> dict[str, Any]:
    all_labels = {
        "alertname": alertname,
        "namespace": "demo",
        "service": "flaky-app",
        "severity": severity,
        **labels,
    }
    alert: dict[str, Any] = {
        "status": status,
        "labels": all_labels,
        "annotations": {"summary": f"{alertname} is firing"},
        "startsAt": starts_at.isoformat(),
        "endsAt": (ends_at.isoformat() if ends_at else "0001-01-01T00:00:00Z"),
        "generatorURL": "http://prometheus:9090/graph",
    }
    if fingerprint is not None:
        alert["fingerprint"] = fingerprint
    return alert


def am_payload(*alerts: dict[str, Any]) -> dict[str, Any]:
    status = "firing" if any(a["status"] == "firing" for a in alerts) else "resolved"
    return {
        "version": "4",
        "groupKey": '{}:{alertname="HighErrorRate"}',
        "status": status,
        "receiver": "autopilot",
        "groupLabels": {},
        "commonLabels": {},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": list(alerts),
    }


class SlackSink:
    """In-memory Slack webhook used through httpx.MockTransport."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.fail_next = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_next > 0:
            self.fail_next -= 1
            return httpx.Response(503)
        import json

        self.messages.append(json.loads(request.content)["text"])
        return httpx.Response(200, text="ok")


@pytest.fixture
def slack() -> SlackSink:
    return SlackSink()


@pytest.fixture
def app_factory(
    engine: Engine,
    settings: Settings,
    registry: ActionRegistry,
    slack: SlackSink,
) -> Callable[..., TestClient]:
    def build(runbooks: list[Runbook] | None = None, cfg: Settings | None = None) -> TestClient:
        notifier = SlackNotifier(
            "http://slack.test/hook",
            transport=httpx.MockTransport(slack.handler),
            sleep=lambda _s: None,
        )
        app = create_app(
            cfg or settings,
            engine=engine,
            registry=registry,
            runbooks=runbooks or [],
            notifier=notifier,
        )
        return TestClient(app)

    return build


@pytest.fixture
def client(app_factory: Callable[..., TestClient]) -> TestClient:
    return app_factory()


WEBHOOK_HEADERS = {"Authorization": f"Bearer {WEBHOOK_TOKEN}"}
API_HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}
