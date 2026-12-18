"""Runtime configuration, read from environment variables prefixed with ``AUTOPILOT_``."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

SEVERITY_ORDER = ("sev1", "sev2", "sev3", "sev4")

DEFAULT_SEVERITY_MAP = {
    "critical": "sev1",
    "page": "sev1",
    "error": "sev2",
    "high": "sev2",
    "warning": "sev3",
    "medium": "sev3",
    "info": "sev4",
    "low": "sev4",
}


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


CsvList = Annotated[list[str], NoDecode]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AUTOPILOT_", extra="ignore")

    database_url: str = "sqlite:///./incident-autopilot.db"

    # Two separate secrets: Alertmanager only ever gets the webhook token.
    webhook_token: SecretStr = Field(min_length=16)
    api_token: SecretStr = Field(min_length=16)

    public_url: str = "http://localhost:8080"

    # Grouping and severity
    group_by: CsvList = ["alertname", "namespace", "service"]
    severity_label: str = "severity"
    severity_map: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_SEVERITY_MAP))
    default_severity: str = "sev3"

    # Runbooks and guardrails
    runbooks_dir: Path = Path("runbooks")
    dry_run: bool = True
    action_allowlist: CsvList = ["http.request"]
    approval_required_actions: CsvList = ["kubernetes.scale"]
    cooldown_seconds: int = Field(default=300, ge=0)
    rate_limit_window_seconds: int = Field(default=3600, gt=0)
    rate_limit_max_actions: int = Field(default=3, ge=1)
    max_targets_per_incident: int = Field(default=2, ge=1)
    global_max_actions_per_window: int = Field(default=10, ge=1)
    max_scale_replicas: int = Field(default=10, ge=1)
    http_action_allowed_hosts: CsvList = []
    k8s_allowed_namespaces: CsvList = []
    action_timeout_seconds: float = Field(default=10.0, gt=0)

    # Notifications (Slack-compatible incoming webhook)
    slack_webhook_url: SecretStr | None = None
    notify_max_attempts: int = Field(default=5, ge=1)
    notify_backoff_base_seconds: float = Field(default=0.5, ge=0)
    notify_backoff_max_seconds: float = Field(default=8.0, ge=0)

    log_level: str = "INFO"

    @field_validator(
        "group_by",
        "action_allowlist",
        "approval_required_actions",
        "http_action_allowed_hosts",
        "k8s_allowed_namespaces",
        mode="before",
    )
    @classmethod
    def _csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("severity_map")
    @classmethod
    def _check_severity_map(cls, value: dict[str, str]) -> dict[str, str]:
        bad = {k: v for k, v in value.items() if v not in SEVERITY_ORDER}
        if bad:
            raise ValueError(f"severity_map values must be one of {SEVERITY_ORDER}: {bad}")
        return {k.lower(): v for k, v in value.items()}

    @field_validator("default_severity")
    @classmethod
    def _check_default_severity(cls, value: str) -> str:
        if value not in SEVERITY_ORDER:
            raise ValueError(f"default_severity must be one of {SEVERITY_ORDER}")
        return value

    def map_severity(self, raw: str | None) -> str:
        if raw is None:
            return self.default_severity
        return self.severity_map.get(raw.lower(), self.default_severity)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
