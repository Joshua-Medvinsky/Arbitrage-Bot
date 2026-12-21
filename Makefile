# arbbot: one entry point for every tier. `make verify` is the full local gate (also run by CI).
# Requires: uv, Node 24 (npm), Foundry (forge/anvil/cast). See docs/TESTING.md.

SHELL := /bin/bash
# macOS ships GNU Make 3.81, which ignores .SHELLFLAGS: any recipe that chains commands on one line must start
# with `set -euo pipefail` itself, or a failure in the middle is lost.
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

PY      := uv run --frozen
PYTEST  := $(PY) pytest -p no:cacheprovider
FRONT   := npm --prefix frontend
PAPER_S ?= 150
# macOS idle sleep suspends long network runs (paper mode then misses minutes of blocks). Hold it off for
# the duration of those targets only; a no-op where caffeinate does not exist.
KEEP_AWAKE := $(if $(shell command -v caffeinate 2>/dev/null),caffeinate -is,)

.PHONY: help setup lint build test e2e e2e-fork paper mutation-check verify dev dev-ui doctor clean

help:  ## list targets
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

setup:  ## install everything (idempotent): python env, submodules, npm artifacts, frontend, browser
	git submodule update --init --recursive
	uv sync --frozen
	npm ci --prefix sim --no-audit --no-fund
	$(FRONT) ci --no-audit --no-fund
	cd frontend && npx playwright install chromium
	cd contracts && forge build

lint:  ## ruff, mypy, forge fmt --check, TS typecheck, oxlint
	$(PY) ruff check bot sim tests scripts
	$(PY) ruff format --check bot sim tests scripts
	$(PY) mypy
	cd contracts && forge fmt --check
	$(FRONT) run typecheck
	$(FRONT) run lint

build:  ## compile contracts and the dashboard
	cd contracts && forge build
	$(FRONT) run build

test: build  ## forge tests (non-fork) + python unit and integration tests
	cd contracts && forge test
	$(PYTEST) tests/unit tests/integration

e2e: build  ## hermetic end-to-end scenarios 1-9 (local anvil, no network; 9 = API + Playwright)
	$(PYTEST) tests/e2e -m e2e -s

e2e-fork: build  ## Base-fork tests (real Aave/Uniswap/Aerodrome) via a public RPC chosen by rpc-probe
	@set -euo pipefail; \
	probe=$$($(PY) arbbot rpc-probe --print-url) || { \
		echo "$$probe"; echo "NOT RUN: no healthy public Base endpoint. This is a failure, not a pass."; exit 1; }; \
	url=$$(tail -n 1 <<< "$$probe"); echo "using $$url"; export BASE_RPC_URL="$$url"; \
	$(KEEP_AWAKE) $(PYTEST) tests/fork -m fork -s; \
	cd contracts; FOUNDRY_PROFILE=fork $(KEEP_AWAKE) forge test

paper:  ## follow live Base read-only for PAPER_S seconds (default 150); never signs
	ARBBOT_PAPER_DURATION=$(PAPER_S) $(KEEP_AWAKE) $(PYTEST) tests/paper -m paper -s

mutation-check:  ## break each safety-critical line and require the tests to catch it
	$(PY) python scripts/mutation_check.py

verify: setup lint test e2e mutation-check  ## the full local gate: everything except network tiers
	@echo "verify: OK"

doctor:  ## check every registry address against live Base (read-only)
	$(PY) arbbot doctor --network base

dev:  ## run a hermetic scenario into data/demo.sqlite and serve API + dashboard on :8765
	rm -f data/demo.sqlite
	$(PY) arbbot scenario price_shock_sequence --db data/demo.sqlite
	@echo "dashboard: http://127.0.0.1:8765"
	$(PY) arbbot api --db data/demo.sqlite

dev-ui:  ## Vite dev server with hot reload (proxies /api and /ws to :8765; run `make dev` alongside)
	$(FRONT) run dev

clean:  ## remove build outputs and local databases
	rm -rf contracts/out contracts/cache frontend/dist data .pytest_cache .mypy_cache .ruff_cache
