FABRIC_ROOT ?= /home/founder/Documents/local-agent-fabric
PYTHON ?= python3
.PHONY: install dev gateway test test-safety-python test-integration test-legacy lint format

install:
	uv sync

dev:
	uv run langgraph dev --no-browser --no-reload --n-jobs-per-worker 10

gateway:
	PYTHONPATH=. uv run uvicorn app.gateway.app:app --host 0.0.0.0 --port 8001

test: test-safety-python

test-safety-python:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(FABRIC_ROOT)/src" \
		$(PYTHON) -m fabric_test_safety.launcher \
		--no-redis \
		--scan tests/test_client_e2e.py \
		--scan tests/test_client_live.py \
		-- \
		$(PYTHON) -m unittest discover -s tests/safety -v

test-integration: test-safety-python
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(FABRIC_ROOT)/src" \
		$(PYTHON) -m fabric_test_safety.os_sandbox \
		--working-directory "$(CURDIR)" \
		--pythonpath "$(FABRIC_ROOT)/src" \
		-- \
		/usr/bin/python3 -m fabric_test_safety.launcher \
		--scan tests/test_client_e2e.py \
		--scan tests/test_client_live.py \
		-- \
		/usr/bin/python3 -m unittest discover -s tests/safety -v

test-legacy:
	@echo "Direct legacy backend suites are forbidden until each entry point is migrated." >&2
	@exit 78

lint:
	uvx ruff check .
	uvx ruff format --check .

format:
	uvx ruff check . --fix && uvx ruff format .
