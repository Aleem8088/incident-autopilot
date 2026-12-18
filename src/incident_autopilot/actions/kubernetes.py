"""Kubernetes actions, using the official Python client (no kubectl binary needed)."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from typing import Any

from incident_autopilot.actions.base import Action, ActionResult, ActionValidationError
from incident_autopilot.config import Settings
from incident_autopilot.db import utcnow

# RFC 1123 label (namespaces) and subdomain (deployment names).
_NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")

RESTARTED_AT_ANNOTATION = "kubectl.kubernetes.io/restartedAt"

AppsApiFactory = Callable[[], Any]

_lock = threading.Lock()
_cached_api: Any = None


def _default_apps_api() -> Any:
    """Build an AppsV1Api from in-cluster config, falling back to ~/.kube/config."""
    global _cached_api
    with _lock:
        if _cached_api is None:
            from kubernetes import client, config

            try:
                config.load_incluster_config()  # type: ignore[no-untyped-call]
            except config.ConfigException:
                config.load_kube_config()  # type: ignore[no-untyped-call]
            _cached_api = client.AppsV1Api()
        return _cached_api


def _api_error(exc: Exception) -> str:
    status = getattr(exc, "status", None)
    reason = getattr(exc, "reason", None)
    if status is not None:
        return f"Kubernetes API error {status}: {reason}"
    return f"{type(exc).__name__}: {exc}"


class _DeploymentAction(Action):
    extra_keys: frozenset[str] = frozenset()

    def __init__(self, api_factory: AppsApiFactory | None = None) -> None:
        self._api_factory = api_factory or _default_apps_api

    def _validate_target(self, params: dict[str, Any], settings: Settings) -> dict[str, Any]:
        unknown = set(params) - {"namespace", "deployment"} - self.extra_keys
        if unknown:
            raise ActionValidationError(f"unknown params: {sorted(unknown)}")
        namespace = params.get("namespace")
        name = params.get("deployment")
        if not isinstance(namespace, str) or not _NAMESPACE_RE.match(namespace):
            raise ActionValidationError("namespace must be a valid Kubernetes namespace name")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ActionValidationError("deployment must be a valid Kubernetes object name")
        if namespace not in settings.k8s_allowed_namespaces:
            raise ActionValidationError(f"namespace {namespace!r} is not in the allowlist")
        return {"namespace": namespace, "deployment": name}

    def target_key(self, params: dict[str, Any]) -> str:
        # Restart and scale share a key, so a cooldown on one also covers the other.
        return f"k8s:{params['namespace']}/deployment/{params['deployment']}"


class RolloutRestartAction(_DeploymentAction):
    """Equivalent of ``kubectl rollout restart deployment/<name>``."""

    type = "kubernetes.rollout_restart"

    def validate(self, params: dict[str, Any], settings: Settings) -> dict[str, Any]:
        return self._validate_target(params, settings)

    def describe(self, params: dict[str, Any]) -> str:
        return f"rollout restart deployment/{params['deployment']} -n {params['namespace']}"

    def execute(self, params: dict[str, Any], settings: Settings) -> ActionResult:
        restarted_at = utcnow().isoformat()
        body = {
            "spec": {
                "template": {"metadata": {"annotations": {RESTARTED_AT_ANNOTATION: restarted_at}}}
            }
        }
        try:
            api = self._api_factory()
            api.patch_namespaced_deployment(
                name=params["deployment"],
                namespace=params["namespace"],
                body=body,
                _request_timeout=settings.action_timeout_seconds,
            )
        except Exception as exc:  # the client raises ApiException, urllib3 and config errors
            return ActionResult(False, _api_error(exc))
        return ActionResult(True, "rollout restart triggered", {"restartedAt": restarted_at})


class ScaleDeploymentAction(_DeploymentAction):
    type = "kubernetes.scale"
    extra_keys = frozenset({"replicas"})

    def validate(self, params: dict[str, Any], settings: Settings) -> dict[str, Any]:
        out = self._validate_target(params, settings)
        replicas = params.get("replicas")
        if isinstance(replicas, str) and replicas.isdigit():
            replicas = int(replicas)
        if not isinstance(replicas, int) or isinstance(replicas, bool):
            raise ActionValidationError("replicas must be an integer")
        # Blast radius: never scale to zero and never above the configured ceiling.
        if replicas < 1 or replicas > settings.max_scale_replicas:
            raise ActionValidationError(
                f"replicas must be between 1 and {settings.max_scale_replicas}"
            )
        out["replicas"] = replicas
        return out

    def describe(self, params: dict[str, Any]) -> str:
        return (
            f"scale deployment/{params['deployment']} -n {params['namespace']} "
            f"--replicas={params['replicas']}"
        )

    def execute(self, params: dict[str, Any], settings: Settings) -> ActionResult:
        try:
            api = self._api_factory()
            current = api.read_namespaced_deployment_scale(
                name=params["deployment"],
                namespace=params["namespace"],
                _request_timeout=settings.action_timeout_seconds,
            )
            previous = current.spec.replicas
            api.patch_namespaced_deployment_scale(
                name=params["deployment"],
                namespace=params["namespace"],
                body={"spec": {"replicas": params["replicas"]}},
                _request_timeout=settings.action_timeout_seconds,
            )
        except Exception as exc:  # the client raises ApiException, urllib3 and config errors
            return ActionResult(False, _api_error(exc))
        return ActionResult(
            True,
            f"scaled from {previous} to {params['replicas']} replicas",
            {"previous_replicas": previous, "replicas": params["replicas"]},
        )
