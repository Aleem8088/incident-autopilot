"""YAML runbooks: which alerts they match and which remediation steps they run."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from incident_autopilot.config import SEVERITY_ORDER

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")
# Only plain lookups are supported: {{ labels.name }} or {{ annotations.name }}.
# No expressions, filters or attribute access, so a label value can never execute code.
_TEMPLATE_RE = re.compile(r"\{\{\s*(labels|annotations)\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class RunbookError(ValueError):
    pass


class TemplateError(ValueError):
    pass


class Match(BaseModel):
    model_config = ConfigDict(extra="forbid")

    labels: dict[str, str] = Field(default_factory=dict)
    labels_regex: dict[str, str] = Field(default_factory=dict)
    severities: list[str] = Field(default_factory=list)

    @field_validator("labels_regex")
    @classmethod
    def _compile(cls, value: dict[str, str]) -> dict[str, str]:
        for key, pattern in value.items():
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regex for label {key!r}: {exc}") from exc
        return value

    @field_validator("severities")
    @classmethod
    def _severities(cls, value: list[str]) -> list[str]:
        unknown = [s for s in value if s not in SEVERITY_ORDER]
        if unknown:
            raise ValueError(f"unknown severities {unknown}; use {SEVERITY_ORDER}")
        return value

    @model_validator(mode="after")
    def _not_empty(self) -> Match:
        if not self.labels and not self.labels_regex:
            raise ValueError("match needs at least one label or labels_regex entry")
        return self

    def matches(self, labels: dict[str, str], severity: str) -> bool:
        for key, expected in self.labels.items():
            if labels.get(key) != expected:
                return False
        for key, pattern in self.labels_regex.items():
            if key not in labels or re.fullmatch(pattern, labels[key]) is None:
                return False
        return not self.severities or severity in self.severities


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=60)
    params: dict[str, Any] = Field(default_factory=dict)
    requires_approval: bool = False
    # A step may force dry-run even when the service runs live. It can never do the
    # opposite: the global dry-run switch always wins.
    dry_run: bool = False


class Runbook(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    match: Match
    steps: list[Step] = Field(min_length=1, max_length=20)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _NAME_RE.match(value):
            raise ValueError("runbook name must be lowercase letters, digits and dashes")
        return value


def render(value: Any, labels: dict[str, str], annotations: dict[str, str]) -> Any:
    """Substitute {{ labels.x }} / {{ annotations.x }} in every string inside value."""
    if isinstance(value, str):
        sources = {"labels": labels, "annotations": annotations}

        def _sub(match: re.Match[str]) -> str:
            source, key = match.group(1), match.group(2)
            if key not in sources[source]:
                raise TemplateError(f"{source}.{key} is not set on the alert")
            return sources[source][key]

        return _TEMPLATE_RE.sub(_sub, value)
    if isinstance(value, dict):
        return {k: render(v, labels, annotations) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, labels, annotations) for v in value]
    return value


def load_runbooks(directory: Path) -> list[Runbook]:
    if not directory.is_dir():
        raise RunbookError(f"runbook directory {directory} does not exist")
    runbooks: list[Runbook] = []
    seen: set[str] = set()
    paths = sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")])
    for path in paths:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            runbook = Runbook.model_validate(raw)
        except (yaml.YAMLError, ValidationError) as exc:
            raise RunbookError(f"{path.name}: {exc}") from exc
        if runbook.name in seen:
            raise RunbookError(f"{path.name}: duplicate runbook name {runbook.name!r}")
        seen.add(runbook.name)
        runbooks.append(runbook)
    return runbooks


def matching(runbooks: list[Runbook], labels: dict[str, str], severity: str) -> list[Runbook]:
    return [rb for rb in runbooks if rb.match.matches(labels, severity)]
