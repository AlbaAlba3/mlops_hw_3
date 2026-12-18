COMPOSE ?= docker compose
LLM_PROFILE ?= --profile local-llm
MODEL_REPO := Qwen/Qwen3-8B-AWQ
MODEL_REVISION := 257e300a6fb456d1b4629cd555a45e10de80a081
CONFIG ?= baseline
CONCURRENCY ?=
DEFAULT_LEVELS := 1,4,8
.DEFAULT_GOAL := help

.PHONY: help release-check release-evidence model up health seed test test-ticket-flow test-memory rebuild-memory eval load down clean check-vectors

help:
	@echo "First run: make model, then make up, make health and make seed"
	@echo "Checks: make release-check. Experiments: make eval and make load"
	@echo "Stop: make down. Delete project database and caches: make clean"

model:
	uvx --from huggingface-hub==1.33.0 hf download $(MODEL_REPO) --revision $(MODEL_REVISION) --local-dir models/Qwen3-8B-AWQ

up:
	$(COMPOSE) $(LLM_PROFILE) up --build --wait --wait-timeout 600

health:
	$(COMPOSE) exec -T postgres pg_isready
	$(COMPOSE) run --rm --no-deps agent python scripts/health.py

seed:
	$(COMPOSE) run --rm --no-deps agent python -m scripts.qdrant.init_vectors

check-vectors:
	$(COMPOSE) run --rm --no-deps agent python -m scripts.qdrant.check_vectors

test:
	$(COMPOSE) run --rm --no-deps agent python -m unittest discover -s scripts/tests -p "test_*.py"

test-ticket-flow:
	$(COMPOSE) run --rm --no-deps nimbusdesk python -m unittest scripts.tests.check_ticket_flow

test-memory:
	$(COMPOSE) run --rm --no-deps agent python -m unittest scripts.tests.check_memory_flow

rebuild-memory:
	$(COMPOSE) run --rm --no-deps agent python -m nimbusDeskService.db.memory

CASE_FILE ?= data/cases_eval.jsonl
ATTEMPTS ?= 2
LIMIT ?=
LEVELS ?= $(or $(CONCURRENCY),$(DEFAULT_LEVELS))
REQUESTS ?= 30
export CONFIG

eval:
	python -m scripts.experiment eval --config $(CONFIG) --cases $(CASE_FILE) --attempts $(ATTEMPTS) $(if $(LIMIT),--limit $(LIMIT))

load:
	python -m scripts.experiment load --config $(CONFIG) --levels $(LEVELS) --requests $(REQUESTS) $(if $(LIMIT),--limit $(LIMIT))

release-check: health test test-ticket-flow test-memory check-vectors
	python tools/validate_data.py

release-evidence:
	python -m scripts.release_evidence

down:
	$(COMPOSE) $(LLM_PROFILE) down

clean:
	$(COMPOSE) $(LLM_PROFILE) down --volumes
