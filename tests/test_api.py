from __future__ import annotations

from datetime import timedelta

import pytest

from tests.conftest import (
    API_HEADERS,
    T0,
    WEBHOOK_HEADERS,
    am_alert,
    am_payload,
    noop_step,
    runbook,
)

WEBHOOK = "/api/v1/alertmanager"


def post_alerts(client, *alerts):
    response = client.post(WEBHOOK, json=am_payload(*alerts), headers=WEBHOOK_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def test_health_endpoints(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_readyz_reports_database_failure(client, engine):
    engine.dispose()
    original = engine.pool.connect

    def broken():
        raise RuntimeError("db down")

    engine.pool.connect = broken
    try:
        response = client.get("/readyz")
    finally:
        engine.pool.connect = original
    assert response.status_code == 503


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token-wrong-token"},
        {"Authorization": "Basic abc"},
        API_HEADERS,
    ],
)
def test_webhook_rejects_bad_or_wrong_tokens(client, headers):
    response = client.post(WEBHOOK, json=am_payload(am_alert()), headers=headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("headers", [{}, WEBHOOK_HEADERS])
def test_api_rejects_webhook_token_and_anonymous(client, headers):
    assert client.get("/api/v1/incidents", headers=headers).status_code == 401


def test_webhook_rejects_malformed_payload(client):
    bad = am_payload(am_alert())
    bad["alerts"][0]["status"] = "exploded"
    assert client.post(WEBHOOK, json=bad, headers=WEBHOOK_HEADERS).status_code == 422
    naive = am_payload(am_alert())
    naive["alerts"][0]["startsAt"] = "2026-12-01T12:00:00"
    assert client.post(WEBHOOK, json=naive, headers=WEBHOOK_HEADERS).status_code == 422


def test_webhook_summary_and_idempotency(client):
    first = post_alerts(client, am_alert(fingerprint="a"), am_alert(fingerprint="b", pod="x"))
    assert first["new_alerts"] == 2 and len(first["incidents_created"]) == 1
    again = post_alerts(client, am_alert(fingerprint="a"), am_alert(fingerprint="b", pod="x"))
    assert again["duplicates"] == 2 and again["incidents_created"] == []
    incidents = client.get("/api/v1/incidents", headers=API_HEADERS).json()
    assert len(incidents) == 1


def test_full_lifecycle_via_api(client, slack):
    created = post_alerts(client, am_alert())
    incident_id = created["incidents_created"][0]
    base = f"/api/v1/incidents/{incident_id}"

    ack = client.post(f"{base}/ack", json={"by": "alice"}, headers=API_HEADERS)
    assert ack.status_code == 200 and ack.json()["status"] == "acknowledged"
    assert ack.json()["acknowledged_by"] == "alice"

    note = client.post(
        f"{base}/notes", json={"author": "alice", "text": "error | spike"}, headers=API_HEADERS
    )
    assert note.status_code == 201 and note.json()["kind"] == "note"

    mitigated = client.post(f"{base}/mitigate", json={"by": "alice"}, headers=API_HEADERS)
    assert mitigated.json()["status"] == "mitigated"

    resolved = client.post(
        f"{base}/resolve", json={"by": "alice", "note": "rolled back"}, headers=API_HEADERS
    )
    assert resolved.json()["status"] == "resolved"

    detail = client.get(base, headers=API_HEADERS).json()
    kinds = [e["kind"] for e in detail["timeline"]]
    for expected in ("incident_created", "acknowledged", "note", "mitigated", "resolved"):
        assert expected in kinds
    assert detail["alerts"][0]["labels"]["service"] == "flaky-app"

    pm = client.get(f"{base}/postmortem", headers=API_HEADERS)
    assert pm.headers["content-type"].startswith("text/markdown")
    assert "error \\| spike" in pm.text
    assert "| Resolved |" in pm.text and "by alice" in pm.text

    assert any("triggered" in m for m in slack.messages)
    assert any("resolved by alice" in m for m in slack.messages)


@pytest.mark.parametrize(
    ("first", "second"),
    [("resolve", "ack"), ("resolve", "mitigate"), ("resolve", "resolve"), ("mitigate", "ack")],
)
def test_invalid_transitions_conflict(client, first, second):
    incident_id = post_alerts(client, am_alert())["incidents_created"][0]
    base = f"/api/v1/incidents/{incident_id}"
    assert client.post(f"{base}/{first}", json={"by": "x"}, headers=API_HEADERS).status_code == 200
    response = client.post(f"{base}/{second}", json={"by": "x"}, headers=API_HEADERS)
    assert response.status_code == 409


def test_mitigate_without_ack_counts_as_ack(client):
    incident_id = post_alerts(client, am_alert())["incidents_created"][0]
    body = client.post(
        f"/api/v1/incidents/{incident_id}/mitigate", json={"by": "bob"}, headers=API_HEADERS
    ).json()
    assert body["acknowledged_by"] == "bob"
    assert body["acknowledged_at"] == body["mitigated_at"]
    metrics = client.get("/metrics").text
    assert 'incident_autopilot_mtta_seconds_count{severity="sev1"} 1.0' in metrics


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/v1/incidents/99"),
        ("post", "/api/v1/incidents/99/ack"),
        ("post", "/api/v1/incidents/99/mitigate"),
        ("post", "/api/v1/incidents/99/resolve"),
        ("get", "/api/v1/incidents/99/postmortem"),
        ("post", "/api/v1/actions/99/approve"),
        ("post", "/api/v1/actions/99/reject"),
    ],
)
def test_not_found(client, method, path):
    kwargs = {"json": {"by": "x"}} if method == "post" else {}
    response = getattr(client, method)(path, headers=API_HEADERS, **kwargs)
    assert response.status_code == 404


def test_note_on_missing_incident(client):
    response = client.post(
        "/api/v1/incidents/99/notes", json={"author": "a", "text": "b"}, headers=API_HEADERS
    )
    assert response.status_code == 404


def test_list_filters_and_pagination(client):
    for i in range(3):
        post_alerts(client, am_alert(fingerprint=f"f{i}", service=f"s{i}", severity="warning"))
    post_alerts(client, am_alert(fingerprint="crit", service="db", severity="critical"))
    client.post("/api/v1/incidents/1/ack", json={"by": "x"}, headers=API_HEADERS)

    def ids(**params):
        r = client.get("/api/v1/incidents", params=params, headers=API_HEADERS)
        return [i["id"] for i in r.json()]

    assert ids() == [4, 3, 2, 1]
    assert ids(status="acknowledged") == [1]
    assert ids(severity="sev1") == [4]
    assert ids(limit=2, offset=1) == [3, 2]
    bad = client.get("/api/v1/incidents", params={"limit": 0}, headers=API_HEADERS)
    assert bad.status_code == 422


def test_live_postmortem_for_open_incident_and_fresh_render(client):
    incident_id = post_alerts(client, am_alert())["incidents_created"][0]
    open_pm = client.get(f"/api/v1/incidents/{incident_id}/postmortem", headers=API_HEADERS)
    assert "| Status | triggered |" in open_pm.text
    post_alerts(client, am_alert(status="resolved", ends_at=T0 + timedelta(minutes=4)))
    client.post(
        f"/api/v1/incidents/{incident_id}/notes",
        json={"author": "x", "text": "added after resolution"},
        headers=API_HEADERS,
    )
    stored = client.get(f"/api/v1/incidents/{incident_id}/postmortem", headers=API_HEADERS)
    assert "added after resolution" not in stored.text
    fresh = client.get(
        f"/api/v1/incidents/{incident_id}/postmortem?fresh=true", headers=API_HEADERS
    )
    assert "added after resolution" in fresh.text


def test_runbooks_actions_and_approval_endpoints(app_factory, slack):
    rb = runbook("rb", [noop_step(requires_approval=True), noop_step("second")])
    client = app_factory([rb])
    listed = client.get("/api/v1/runbooks", headers=API_HEADERS).json()
    assert listed[0]["name"] == "rb" and len(listed[0]["steps"]) == 2

    incident_id = post_alerts(client, am_alert())["incidents_created"][0]
    pending = client.get(
        "/api/v1/actions", params={"status": "pending_approval"}, headers=API_HEADERS
    ).json()
    assert len(pending) == 1
    action_id = pending[0]["id"]
    assert any(
        "waiting for approval" in m and f"/actions/{action_id}/approve" in m for m in slack.messages
    )

    approved = client.post(
        f"/api/v1/actions/{action_id}/approve", json={"by": "alice"}, headers=API_HEADERS
    )
    assert approved.status_code == 200 and approved.json()["status"] == "dry_run"
    again = client.post(
        f"/api/v1/actions/{action_id}/approve", json={"by": "alice"}, headers=API_HEADERS
    )
    assert again.status_code == 409

    by_incident = client.get(
        "/api/v1/actions", params={"incident_id": incident_id}, headers=API_HEADERS
    ).json()
    assert sorted(a["status"] for a in by_incident) == ["dry_run", "dry_run"]


def test_reject_endpoint(app_factory):
    client = app_factory([runbook("rb", [noop_step(requires_approval=True)])])
    post_alerts(client, am_alert())
    action_id = client.get("/api/v1/actions", headers=API_HEADERS).json()[0]["id"]
    response = client.post(
        f"/api/v1/actions/{action_id}/reject",
        json={"by": "bob", "note": "too risky"},
        headers=API_HEADERS,
    )
    assert response.json()["status"] == "rejected"


def test_metrics_endpoint(app_factory):
    client = app_factory([runbook("rb", [noop_step()])])
    post_alerts(client, am_alert(fingerprint="a"))
    post_alerts(client, am_alert(fingerprint="a"))
    post_alerts(client, am_alert(fingerprint="b", service="db", severity="warning"))
    text = client.get("/metrics").text
    assert 'incident_autopilot_incidents_open{severity="sev1",status="triggered"} 1.0' in text
    assert 'incident_autopilot_incidents_open{severity="sev3",status="triggered"} 1.0' in text
    assert 'incident_autopilot_alerts_received_total{disposition="duplicate"} 1.0' in text
    assert 'incident_autopilot_incidents_created_total{severity="sev1"} 1.0' in text
    assert (
        'incident_autopilot_remediation_actions_total{action="test.noop",result="dry_run"} 2.0'
        in text
    )
    assert 'incident_autopilot_notifications_total{result="sent"}' in text

    post_alerts(client, am_alert(fingerprint="a", status="resolved", ends_at=T0))
    text = client.get("/metrics").text
    assert 'incident_autopilot_mttr_seconds_count{severity="sev1"} 1.0' in text
    assert 'incident_autopilot_incidents_open{severity="sev1"' not in text


def test_failed_notifications_are_recorded(client, slack):
    slack.fail_next = 100
    incident_id = post_alerts(client, am_alert())["incidents_created"][0]
    detail = client.get(f"/api/v1/incidents/{incident_id}", headers=API_HEADERS).json()
    failed = [e for e in detail["timeline"] if e["kind"] == "notification_failed"]
    assert failed and "gave up: HTTP 503 after 5 attempt(s)" in failed[0]["message"]
    assert (
        'incident_autopilot_notifications_total{result="failed"} 1.0' in client.get("/metrics").text
    )
