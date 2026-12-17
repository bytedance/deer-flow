DEER_FLOW_HOME ?= $(CURDIR)/.deer-flow
DEER_FLOW_HOME := $(abspath $(DEER_FLOW_HOME))
BACKEND_SANDBOX_HOME := $(abspath $(CURDIR)/sandbox)

install:
	uv sync --locked

dev:
	mkdir -p "$(DEER_FLOW_HOME)" "$(BACKEND_SANDBOX_HOME)"
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 DEER_FLOW_HOME="$(DEER_FLOW_HOME)" uv run --locked uvicorn app.gateway.app:app --host 127.0.0.1 --port 8001 \
		--reload \
		--reload-include='*.yaml' \
		--reload-include='.env' \
		--reload-exclude='*.pyc' \
		--reload-exclude='__pycache__' \
		--reload-exclude="$(BACKEND_SANDBOX_HOME)" \
		--reload-exclude="$(DEER_FLOW_HOME)"

gateway:
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run --locked uvicorn app.gateway.app:app --host 127.0.0.1 --port 8001

# Run the same duration-balanced shards as CI and wait for every shard on failure.
TEST_SHARD_TARGETS := $(addprefix test-shard-,1 2 3 4 5 6 7 8)
TEST_JOBS ?= $(words $(TEST_SHARD_TARGETS))
.PHONY: test test-shard test-bundled-extensions test-benchmark $(TEST_SHARD_TARGETS)
test:
	$(MAKE) --no-print-directory -k -j$(TEST_JOBS) $(TEST_SHARD_TARGETS)

$(TEST_SHARD_TARGETS):
	$(MAKE) --no-print-directory test-shard SPLITS=$(words $(TEST_SHARD_TARGETS)) GROUP=$(patsubst test-shard-%,%,$@)

test-live:
	DEER_FLOW_RUN_LIVE_TESTS=1 PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest -m live tests/ -v -s

test-blocking-io:
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest tests/blocking_io -q --tb=short

# Run the backend unit-test suite as one shard of a parallel CI split.
#   SPLITS = total number of shards; GROUP = 1-based shard index.
# Duration-aware: `least_duration` balances the shards by real wall-clock cost
# read from .test_durations. Only the maintenance workflow records samples,
# each in a private copy. Ordinary shards always read the same baseline.
# `make test-shard SPLITS=8 GROUP=2` runs shard 2 of 8; a bare `make test-shard`
# runs the whole offline suite as a single split; `make test` runs all shards.
SPLITS ?= 1
GROUP ?= 1
DURATIONS_FILE ?= .test_durations
TEST_SPLIT ?= cases
CORE_TESTS := -m "not live and not bundled_extension and not benchmark" --ignore=tests/blocking_io
CASE_SHARD_ARGS = --splits $(SPLITS) --group $(GROUP) --splitting-algorithm least_duration
ifeq ($(TEST_SPLIT),files)
SHARD_ARGS = -p scripts.pytest_file_shards --file-shard $(GROUP) $(SPLITS)
else ifeq ($(TEST_SPLIT),cases)
SHARD_ARGS = $(CASE_SHARD_ARGS)
else
SHARD_ARGS = $(error TEST_SPLIT must be cases or files)
endif

test-shard:
	@test -f "$(DURATIONS_FILE)" || \
		(echo "error: $(DURATIONS_FILE) is missing; run 'make test-shard-durations' to regenerate the duration baseline" >&2; exit 1)
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest $(CORE_TESTS) $(SHARD_ARGS) --durations-path=$(DURATIONS_FILE) tests/ -q

# Collect once without splitting, then measure each group against the same input.
# Use a separate output variable so nested make calls see the default DURATIONS_FILE.
.PHONY: test-shard-manifest test-shard-sample test-shard-durations
test-shard-manifest:
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest $(CORE_TESTS) --collect-only -p scripts.shard_durations --shard-manifest "$(MANIFEST)" $(words $(TEST_SHARD_TARGETS)) tests/ -qq

test-shard-sample: SPLITS = $(words $(TEST_SHARD_TARGETS))
test-shard-sample:
	cp .test_durations "$(SAMPLE_FILE)"
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest $(CORE_TESTS) $(CASE_SHARD_ARGS) --store-durations --clean-durations --durations-path="$(SAMPLE_FILE)" tests/ -q

# Regenerate .test_durations from the offline core suite (non-live,
# non-blocking-I/O, non-bundled-extension, non-benchmark) so duration-aware
# sharding reflects real wall-clock cost. Run locally or in a periodic job, then
# commit the refreshed file.
test-shard-durations:
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest $(CORE_TESTS) --store-durations --clean-durations --durations-path=$(DURATIONS_FILE) tests/ -q

# Bundled extension examples own their behavior suites; the core shards exclude
# them so an optional example cannot fail an unrelated core PR. The extension CI
# workflow runs this target when an example, the extension contract or the
# bundled tests themselves change.
test-bundled-extensions:
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest -m "bundled_extension and not live" tests/ -q

# Offline benchmark script suites carry the `benchmark` marker; the core shards
# exclude them so benchmark harness scripts do not slow down unrelated core PRs.
# The benchmark CI workflow runs this target when benchmark scripts or tests change.
test-benchmark:
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest -m "benchmark and not live" tests/ -q

# Run the informational runtime/config hot-path benchmark suite (no hard
# performance thresholds; separate from `make test`). Pass plugin options via
# BENCHMARK_ARGS, e.g. `make benchmark BENCHMARK_ARGS="--benchmark-json=out.json"`.
benchmark:
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run pytest benchmarks/ --benchmark-only $(BENCHMARK_ARGS)

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff check . --fix && uv run ruff format .

detect-blocking-io:
	@PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run python ../scripts/detect_blocking_io_static.py --output ../.deer-flow/blocking-io-findings.json

# Generate a new alembic revision by autogenerating the diff against the live
# ORM models. Usage: make migrate-rev MSG="add foo column to runs"
# The Gateway runs `alembic upgrade head` automatically at startup via
# `bootstrap_schema`, so there is intentionally no `migrate` / `migrate-stamp`
# target -- the single execution path keeps ops mistakes off the table.
# The script builds a fresh temp SQLite at head, then diffs the live models
# against it, so a clean checkout does NOT need a pre-existing ./data/deerflow.db.
migrate-rev:
	@if [ -z "$(MSG)" ]; then echo 'usage: make migrate-rev MSG="describe the change"'; exit 1; fi
	PYTHONPATH=. PYTHONIOENCODING=utf-8 PYTHONUTF8=1 uv run python scripts/_autogen_revision.py "$(MSG)"
