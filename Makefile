.DEFAULT_GOAL := help
COMPOSE := docker compose -f demo/docker-compose.yml
UV ?= uv

.PHONY: help install lint fmt typecheck test test-postgres check-migrations helm-lint image demo demo-live demo-down

help: ## list targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-18s %s\n", $$1, $$2}'

install: ## create .venv with runtime + dev dependencies from uv.lock
	$(UV) sync --frozen

lint: ## ruff lint + format check, mypy, runbook validation
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run mypy
	$(UV) run incident-autopilot validate-runbooks runbooks

fmt: ## apply ruff formatting and safe fixes
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

typecheck: ## mypy only
	$(UV) run mypy

test: ## unit + API + concurrency tests on SQLite, with coverage
	$(UV) run pytest --cov --cov-report=term-missing

test-postgres: ## same tests against a throwaway Postgres container
	docker run -d --rm --name ia-test-pg -e POSTGRES_PASSWORD=test -p 55432:5432 postgres:18-alpine
	@until docker exec ia-test-pg pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
	AUTOPILOT_TEST_DATABASE_URL=postgresql+psycopg://postgres:test@localhost:55432/postgres \
		$(UV) run pytest --cov --cov-report=term-missing; status=$$?; docker rm -f ia-test-pg; exit $$status

check-migrations: ## fail if models and migrations have drifted (SQLite)
	rm -f .migcheck.db
	AUTOPILOT_DATABASE_URL=sqlite:///.migcheck.db $(UV) run alembic upgrade head
	AUTOPILOT_DATABASE_URL=sqlite:///.migcheck.db $(UV) run alembic check
	rm -f .migcheck.db

helm-lint: ## lint and render the chart
	helm lint deploy/helm/incident-autopilot -f deploy/helm/incident-autopilot/ci/test-values.yaml --strict
	helm template ia deploy/helm/incident-autopilot -f deploy/helm/incident-autopilot/ci/test-values.yaml > /dev/null

image: ## build the service image
	docker build -t incident-autopilot:dev .

demo: ## run the compose demo in dry-run mode and assert the whole flow
	$(COMPOSE) up -d --build --wait
	python demo/run_demo.py

demo-live: ## same demo, but remediation actually runs (dry-run off)
	AUTOPILOT_DRY_RUN=false $(COMPOSE) up -d --build --wait
	python demo/run_demo.py

demo-down: ## stop the demo and delete its data
	$(COMPOSE) down -v
