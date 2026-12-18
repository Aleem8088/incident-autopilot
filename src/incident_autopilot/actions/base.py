"""Remediation action interface and registry."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import Any, ClassVar

from incident_autopilot.config import Settings

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "incident_autopilot.actions"


class ActionValidationError(ValueError):
    """Parameters are malformed or point outside what this deployment allows."""


@dataclass
class ActionResult:
    ok: bool
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


class Action(ABC):
    """A pluggable remediation action.

    ``validate`` runs before any guardrail and must reject anything unsafe (unknown
    hosts, namespaces outside the allowlist, absurd replica counts). ``execute`` only
    ever sees parameters that passed ``validate``.
    """

    type: ClassVar[str]

    @abstractmethod
    def validate(self, params: dict[str, Any], settings: Settings) -> dict[str, Any]:
        """Return normalised params or raise ActionValidationError."""

    @abstractmethod
    def target_key(self, params: dict[str, Any]) -> str:
        """Identify what this action touches. Rate limits and cooldowns are per target."""

    @abstractmethod
    def describe(self, params: dict[str, Any]) -> str:
        """One line saying what would happen, used for dry runs and the timeline."""

    @abstractmethod
    def execute(self, params: dict[str, Any], settings: Settings) -> ActionResult:
        """Do it. Should not raise for expected failures; return ok=False instead."""


class ActionRegistry:
    def __init__(self) -> None:
        self._actions: dict[str, Action] = {}

    def register(self, action: Action) -> None:
        if action.type in self._actions:
            raise ValueError(f"action type {action.type!r} already registered")
        self._actions[action.type] = action

    def get(self, action_type: str) -> Action | None:
        return self._actions.get(action_type)

    def types(self) -> list[str]:
        return sorted(self._actions)

    def load_entry_points(self) -> None:
        """Register third-party actions exposed under the ``incident_autopilot.actions`` group."""
        for ep in entry_points(group=ENTRY_POINT_GROUP):
            action = ep.load()()
            if not isinstance(action, Action):
                raise TypeError(f"entry point {ep.name} did not produce an Action")
            self.register(action)
            log.info("registered plugin action %s", action.type)


def default_registry(load_plugins: bool = True) -> ActionRegistry:
    from incident_autopilot.actions.http import HttpRequestAction
    from incident_autopilot.actions.kubernetes import RolloutRestartAction, ScaleDeploymentAction

    registry = ActionRegistry()
    registry.register(HttpRequestAction())
    registry.register(RolloutRestartAction())
    registry.register(ScaleDeploymentAction())
    if load_plugins:
        registry.load_entry_points()
    return registry
