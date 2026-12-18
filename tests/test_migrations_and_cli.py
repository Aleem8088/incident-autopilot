from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from incident_autopilot.__main__ import JsonFormatter, alembic_config, main
from incident_autopilot.config import Settings
from incident_autopilot.db import Base, make_engine

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def empty_db(db_url):
    engine = make_engine(db_url)
    Base.metadata.drop_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    yield db_url, engine
    Base.metadata.drop_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    engine.dispose()


def test_migrations_match_models_and_downgrade_cleanly(empty_db):
    url, engine = empty_db
    cfg = alembic_config(url)
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []
    command.downgrade(cfg, "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}


def test_cli_migrate(empty_db, monkeypatch):
    url, engine = empty_db
    monkeypatch.setenv("AUTOPILOT_DATABASE_URL", url)
    monkeypatch.setenv("AUTOPILOT_WEBHOOK_TOKEN", "x" * 20)
    monkeypatch.setenv("AUTOPILOT_API_TOKEN", "y" * 20)
    from incident_autopilot.config import get_settings

    get_settings.cache_clear()
    try:
        assert main(["migrate"]) == 0
    finally:
        get_settings.cache_clear()
    assert "incidents" in inspect(engine).get_table_names()


def test_cli_validate_runbooks(tmp_path, capsys):
    assert main(["validate-runbooks", str(REPO / "runbooks")]) == 0
    assert "ok: flaky-app-high-error-rate (2 step(s))" in capsys.readouterr().out
    (tmp_path / "bad.yaml").write_text("name: x\n", encoding="utf-8")
    assert main(["validate-runbooks", str(tmp_path)]) == 1
    assert "invalid" in capsys.readouterr().err


def test_json_log_formatter():
    import logging

    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "hello %s", ("you",), None)
    try:
        raise ValueError("bad")
    except ValueError:
        import sys

        record.exc_info = sys.exc_info()
    line = JsonFormatter().format(record)
    assert '"msg": "hello you"' in line and "ValueError: bad" in line


def test_settings_parsing():
    s = Settings(
        webhook_token="w" * 16,
        api_token="a" * 16,
        action_allowlist=" http.request , kubernetes.scale ,",
        severity_map={"P1": "sev1"},
    )
    assert s.action_allowlist == ["http.request", "kubernetes.scale"]
    assert s.map_severity("p1") == "sev1"
    assert s.map_severity(None) == "sev3"
    assert s.map_severity("unknown") == "sev3"


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("AUTOPILOT_WEBHOOK_TOKEN", "w" * 16)
    monkeypatch.setenv("AUTOPILOT_API_TOKEN", "a" * 16)
    monkeypatch.setenv("AUTOPILOT_GROUP_BY", "namespace,service")
    monkeypatch.setenv("AUTOPILOT_SEVERITY_MAP", '{"critical": "sev2"}')
    monkeypatch.setenv("AUTOPILOT_DRY_RUN", "false")
    s = Settings()
    assert s.group_by == ["namespace", "service"]
    assert s.map_severity("critical") == "sev2"
    assert s.dry_run is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"webhook_token": "short"},
        {"severity_map": {"critical": "p0"}},
        {"default_severity": "sev9"},
    ],
)
def test_settings_validation(kwargs):
    values = {"webhook_token": "w" * 16, "api_token": "a" * 16, **kwargs}
    with pytest.raises(ValueError, match="validation error"):
        Settings(**values)
