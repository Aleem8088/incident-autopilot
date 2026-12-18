"""Command line entry point: ``incident-autopilot serve|migrate|validate-runbooks``."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level.upper(), handlers=[handler], force=True)


def alembic_config(database_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", "incident_autopilot:migrations")
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return cfg


def migrate(database_url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(database_url), revision)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="incident-autopilot")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the HTTP server")
    serve.add_argument("--host", default="0.0.0.0")  # noqa: S104 - container default
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--migrate", action="store_true", help="apply migrations first")
    sub.add_parser("migrate", help="apply database migrations and exit")
    check = sub.add_parser("validate-runbooks", help="load and validate a runbook directory")
    check.add_argument("directory", type=Path)
    args = parser.parse_args(argv)

    if args.cmd == "validate-runbooks":
        from incident_autopilot.runbooks import RunbookError, load_runbooks

        try:
            runbooks = load_runbooks(args.directory)
        except RunbookError as exc:
            print(f"invalid: {exc}", file=sys.stderr)
            return 1
        for rb in runbooks:
            print(f"ok: {rb.name} ({len(rb.steps)} step(s))")
        return 0

    from incident_autopilot.config import get_settings

    settings = get_settings()
    configure_logging(settings.log_level)

    if args.cmd == "migrate":
        migrate(settings.database_url)
        return 0

    if args.migrate:
        migrate(settings.database_url)

    import uvicorn

    from incident_autopilot.app import create_app

    uvicorn.run(
        create_app(settings),
        host=args.host,
        port=args.port,
        log_config=None,
        proxy_headers=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
