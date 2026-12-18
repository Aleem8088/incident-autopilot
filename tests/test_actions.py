from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from incident_autopilot.actions import ActionRegistry, ActionValidationError, default_registry
from incident_autopilot.actions import base as actions_base
from incident_autopilot.actions.http import HttpRequestAction
from incident_autopilot.actions.kubernetes import (
    RESTARTED_AT_ANNOTATION,
    RolloutRestartAction,
    ScaleDeploymentAction,
)
from tests.conftest import RecordingAction


def http_action(handler) -> HttpRequestAction:
    return HttpRequestAction(transport=httpx.MockTransport(handler))


# ------------------------------------------------------------------- http.request


def test_http_validate_normalises(settings):
    params = http_action(lambda r: httpx.Response(200)).validate(
        {"url": "http://flaky-app:8000/admin/reset", "method": "post", "json": {"a": 1}}, settings
    )
    assert params == {
        "method": "POST",
        "url": "http://flaky-app:8000/admin/reset",
        "headers": {},
        "json": {"a": 1},
    }


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"url": "http://flaky-app/x", "bogus": 1}, "unknown params"),
        ({"url": "http://flaky-app/x", "method": "TRACE"}, "method must be"),
        ({}, "url is required"),
        ({"url": "file:///etc/passwd"}, "absolute http"),
        ({"url": "http://evil.example/x"}, "not in the HTTP allowlist"),
        ({"url": "http://flaky-app/x", "headers": {"a": 1}}, "headers must be"),
        ({"url": "http://flaky-app/x", "expect_status": ["200"]}, "expect_status"),
    ],
)
def test_http_validate_rejects(settings, params, message):
    with pytest.raises(ActionValidationError, match=message):
        http_action(lambda r: httpx.Response(200)).validate(params, settings)


def test_http_execute_success_and_target(settings):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="reset")

    action = http_action(handler)
    params = action.validate(
        {"url": "http://flaky-app:8000/admin/reset", "headers": {"X-Why": "inc"}}, settings
    )
    assert action.target_key(params) == "http:POST flaky-app/admin/reset"
    assert action.describe(params) == "POST http://flaky-app:8000/admin/reset"
    result = action.execute(params, settings)
    assert result.ok and result.data == {"status_code": 200, "body": "reset"}
    assert seen[0].headers["X-Why"] == "inc"


def test_http_execute_non_2xx_and_expected_status(settings):
    action = http_action(lambda r: httpx.Response(503))
    params = action.validate({"url": "http://flaky-app/"}, settings)
    assert not action.execute(params, settings).ok
    params = action.validate({"url": "http://flaky-app/", "expect_status": [503]}, settings)
    assert action.execute(params, settings).ok


def test_http_execute_network_error(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    action = http_action(handler)
    result = action.execute(action.validate({"url": "http://flaky-app/"}, settings), settings)
    assert not result.ok and "ConnectError" in result.detail


# -------------------------------------------------------------------- kubernetes


class FakeAppsApi:
    def __init__(self, fail: Exception | None = None, replicas: int = 2) -> None:
        self.fail = fail
        self.replicas = replicas
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def patch_namespaced_deployment(self, **kwargs: Any) -> None:
        self.calls.append(("patch_deployment", kwargs))
        if self.fail:
            raise self.fail

    def read_namespaced_deployment_scale(self, **kwargs: Any) -> Any:
        self.calls.append(("read_scale", kwargs))
        if self.fail:
            raise self.fail
        return SimpleNamespace(spec=SimpleNamespace(replicas=self.replicas))

    def patch_namespaced_deployment_scale(self, **kwargs: Any) -> None:
        self.calls.append(("patch_scale", kwargs))


class ApiException(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def test_rollout_restart_patches_template_annotation(settings):
    api = FakeAppsApi()
    action = RolloutRestartAction(api_factory=lambda: api)
    params = action.validate({"namespace": "demo", "deployment": "flaky-app"}, settings)
    assert action.target_key(params) == "k8s:demo/deployment/flaky-app"
    assert action.describe(params) == "rollout restart deployment/flaky-app -n demo"
    result = action.execute(params, settings)
    assert result.ok
    name, kwargs = api.calls[0]
    assert name == "patch_deployment"
    assert kwargs["name"] == "flaky-app" and kwargs["namespace"] == "demo"
    annotations = kwargs["body"]["spec"]["template"]["metadata"]["annotations"]
    assert annotations[RESTARTED_AT_ANNOTATION] == result.data["restartedAt"]


def test_rollout_restart_reports_api_errors(settings):
    action = RolloutRestartAction(
        api_factory=lambda: FakeAppsApi(fail=ApiException(403, "Forbidden"))
    )
    params = action.validate({"namespace": "demo", "deployment": "x"}, settings)
    result = action.execute(params, settings)
    assert not result.ok and result.detail == "Kubernetes API error 403: Forbidden"


def test_rollout_restart_reports_config_errors(settings):
    def no_cluster() -> Any:
        raise RuntimeError("no kubeconfig")

    action = RolloutRestartAction(api_factory=no_cluster)
    params = action.validate({"namespace": "demo", "deployment": "x"}, settings)
    result = action.execute(params, settings)
    assert not result.ok and "RuntimeError: no kubeconfig" in result.detail


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"namespace": "Demo", "deployment": "x"}, "namespace must be"),
        ({"namespace": "demo", "deployment": "bad_name"}, "deployment must be"),
        ({"namespace": "kube-system", "deployment": "coredns"}, "not in the allowlist"),
        ({"namespace": "demo", "deployment": "x", "force": True}, "unknown params"),
    ],
)
def test_kubernetes_validation(settings, params, message):
    with pytest.raises(ActionValidationError, match=message):
        RolloutRestartAction(api_factory=FakeAppsApi).validate(params, settings)


def test_scale_reads_then_patches(settings):
    api = FakeAppsApi(replicas=2)
    action = ScaleDeploymentAction(api_factory=lambda: api)
    params = action.validate({"namespace": "demo", "deployment": "web", "replicas": "4"}, settings)
    assert params["replicas"] == 4
    assert action.describe(params) == "scale deployment/web -n demo --replicas=4"
    result = action.execute(params, settings)
    assert result.ok and result.data == {"previous_replicas": 2, "replicas": 4}
    assert [c[0] for c in api.calls] == ["read_scale", "patch_scale"]
    assert api.calls[1][1]["body"] == {"spec": {"replicas": 4}}


def test_scale_api_error(settings):
    action = ScaleDeploymentAction(
        api_factory=lambda: FakeAppsApi(fail=ApiException(404, "Not Found"))
    )
    params = action.validate({"namespace": "demo", "deployment": "web", "replicas": 3}, settings)
    assert action.execute(params, settings).detail == "Kubernetes API error 404: Not Found"


@pytest.mark.parametrize("replicas", [0, -1, 11, "many", True, None])
def test_scale_blast_radius_bounds(settings, replicas):
    with pytest.raises(ActionValidationError):
        ScaleDeploymentAction(api_factory=FakeAppsApi).validate(
            {"namespace": "demo", "deployment": "web", "replicas": replicas}, settings
        )


def test_restart_and_scale_share_a_target():
    params = {"namespace": "demo", "deployment": "web", "replicas": 2}
    assert RolloutRestartAction().target_key(params) == ScaleDeploymentAction().target_key(params)


# ---------------------------------------------------------------------- registry


def test_default_registry_types():
    assert default_registry(load_plugins=False).types() == [
        "http.request",
        "kubernetes.rollout_restart",
        "kubernetes.scale",
    ]


def test_registry_rejects_duplicates():
    registry = ActionRegistry()
    registry.register(RecordingAction())
    with pytest.raises(ValueError, match="already registered"):
        registry.register(RecordingAction())
    assert registry.get("nope") is None


def test_registry_loads_entry_point_plugins(monkeypatch):
    class EP:
        name = "noop"

        def __init__(self, target: Any) -> None:
            self.target = target

        def load(self) -> Any:
            return self.target

    monkeypatch.setattr(actions_base, "entry_points", lambda group: [EP(RecordingAction)])
    assert "test.noop" in default_registry().types()

    monkeypatch.setattr(actions_base, "entry_points", lambda group: [EP(object)])
    with pytest.raises(TypeError):
        default_registry()
