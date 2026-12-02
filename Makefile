# INPROOM developer commands. Run `make help` for the list.
SHELL := /bin/bash
COMPOSE := docker compose --env-file .env -f infra/local/docker-compose.yml
API := cd apps/api &&
WEB := cd apps/web &&

ifneq (,$(wildcard .env))
include .env
export
endif

.PHONY: help doctor setup up down reset migrate api web test test-db test-api test-security e2e lint format contracts contracts-check rbac-matrix rbac-matrix-check test-full eval-retrieval eval-models e2e-qa check-models rewrap-secrets test-changed

help: ## List available commands
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*## "}{printf "  \033[36m%-16s\033[0m %s\n",$$1,$$2}'

doctor: ## Check local prerequisites
	@bash scripts/doctor.sh

setup: ## Create .env and install API + web dependencies
	@test -f .env || (cp .env.example .env && echo "created .env from .env.example")
	$(API) uv sync --frozen
	$(WEB) npm ci --no-audit --no-fund

up: ## Start PostgreSQL, Keycloak and object store; wait until healthy
	$(COMPOSE) up -d --wait

down: ## Stop the local stack (keeps data)
	$(COMPOSE) down

reset: ## Stop the local stack and delete its data volumes
	$(COMPOSE) down -v

migrate: ## Apply database migrations
	$(API) uv run alembic upgrade head

api: ## Run the API with auto-reload on :8000
	$(API) uv run uvicorn app.main:app --reload --port $${API_PORT:-8000}

worker: ## Run the source sync worker and scheduler (INPROOM-25)
	$(API) uv run python -m app.worker

web: ## Run the web app on :3000
	$(WEB) INPROOM_API_URL=http://localhost:$${API_PORT:-8000} npm run dev -- --port $${WEB_PORT:-3000}

test: test-api contracts-check rbac-matrix-check ## Run all tests and checks (stack must be up and migrated)
	$(WEB) npm run typecheck

test-db: ## Recreate and migrate the dedicated test database (INPROOM_TEST_DATABASE_URL, e.g. inproom_test)
	$(API) uv run python scripts/reset_test_db.py

test-changed: test-db ## Only the API tests related to what changed since origin/main (BASE=... to compare with another commit)
	$(API) uv run pytest -q -m "not slow" $$(uv run python scripts/affected_tests.py $(or $(BASE),origin/main))

test-full: test-db ## Everything in `test`, plus the exhaustive role x route matrix (slow; also runs nightly in CI)
	$(API) INPROOM_FULL_MATRIX=1 uv run pytest -q
	$(MAKE) contracts-check rbac-matrix-check

eval-retrieval: test-db ## Golden retrieval set: recall@5, MRR, evidence and leaks per mode; writes apps/api/build/retrieval-eval.md
	$(API) INPROOM_RETRIEVAL_REPORT=build/retrieval-eval.md uv run pytest -q -s tests/test_retrieval_golden_integration.py tests/test_retrieval_golden_code_integration.py

e2e-qa: ## QA browser probes that need their own servers (a recording proxy in front of the API); after `make e2e`
	$(WEB) npx playwright test -c qa-settings.config.ts

eval-models: ## Optional: score each task's golden set on the REAL models in INPROOM_MODELS and write reports (costs money; never in CI)
	$(API) uv run python -m scripts.eval_models

check-models: ## Optional: run conformance cases against the REAL models in INPROOM_MODELS (costs money; never in CI)
	$(API) uv run python -m scripts.check_models

rewrap-secrets: ## Move stored secrets to the configured KMS and its newest key (INPROOM-239); safe to repeat
	$(API) uv run python -m scripts.rewrap_secrets

test-api: test-db ## API unit + integration tests (on a freshly reset test database)
	$(API) uv run pytest -v

test-security: test-db ## Tenant isolation + RBAC suites; writes apps/api/build/{isolation-matrix,rbac-matrix-results}.md
	$(API) INPROOM_ISOLATION_REPORT=build/isolation-matrix.md INPROOM_RBAC_REPORT=build/rbac-matrix-results.md \
		uv run pytest tests/security -v

e2e: ## Playwright end-to-end tests (stack up + migrated; starts API and web if not running)
	$(WEB) npx playwright test

lint: ## Lint and format-check
	$(API) uv run ruff check . && uv run ruff format --check .
	$(WEB) npm run typecheck

format: ## Auto-format API code
	$(API) uv run ruff format . && uv run ruff check --fix .

contracts: ## Regenerate packages/contracts/openapi.json
	$(API) uv run python scripts/export_openapi.py

contracts-check: ## Fail if the committed OpenAPI contract is out of date
	$(API) uv run python scripts/export_openapi.py --check

rbac-matrix: ## Regenerate docs/security/rbac-matrix.md from the authorization policy
	$(API) uv run python scripts/export_rbac_matrix.py

rbac-matrix-check: ## Fail if the committed role matrix doc is out of date
	$(API) uv run python scripts/export_rbac_matrix.py --check
