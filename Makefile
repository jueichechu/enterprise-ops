SERVICES := api incident supervisor readiness
API_PYTHON := services/api/.venv/bin/python

.PHONY: help setup setup-python dev test test-python test-web verify-evals check-locks test-infra

help:
	@echo "make setup       Install the dashboard and four isolated Python environments"
	@echo "make dev         Start the dashboard on localhost:3001"
	@echo "make test        Run web and Python checks"
	@echo "make verify-evals  Check recorded results against frozen labels"
	@echo "make test-infra  Validate Terraform and run mocked tests"

setup: setup-python
	npm --prefix apps/web ci

setup-python:
	uv sync --locked --project services/api --extra traces
	@set -e; for service in incident supervisor readiness; do \
		uv sync --locked --project services/$$service; \
	done

dev:
	npm --prefix apps/web run dev

test: test-python test-web

check-locks:
	@set -e; for service in $(SERVICES); do \
		(cd services/$$service && uv export --locked --no-dev --no-hashes --no-annotate \
			--no-header --no-emit-project --no-emit-local --format requirements-txt \
			| diff -u requirements.txt -); \
	done

test-python: check-locks
	@command -v initdb && command -v pg_ctl && test "$$(id -u)" != 0
	uvx ruff@0.17.7 check --select E9,F services packages evals
	services/incident/.venv/bin/python -m unittest discover -s services/incident/tests
	cd services/api && EOPS_TEST_RUNTIME="$(CURDIR)/services/incident/.venv/bin/python" \
		EOPS_TEST_SUPERVISOR="$(CURDIR)/services/supervisor/.venv/bin/python" \
		EOPS_TEST_READINESS="$(CURDIR)/services/readiness/.venv/bin/python" \
		EOPS_TEST_TRACE=1 .venv/bin/python -m unittest discover -s tests

verify-evals:
	$(API_PYTHON) -m unittest discover -s services/api/tests -p 'test_benchmark_results.py'

test-web:
	cd apps/web && npm run lint && npm run contracts:check && npm run typecheck && npm test && npm run build

test-infra:
	terraform fmt -check -recursive infra
	@set -e; for module in cloud-foundation cloud-run; do \
		(cd infra/$$module && terraform init -backend=false -lockfile=readonly -input=false && \
			terraform validate && terraform test); \
	done
