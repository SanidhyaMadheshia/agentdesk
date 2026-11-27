# GPU containers live on the native engine; pin it so a Docker Desktop context switch (used by
# other projects) does not silently send these commands to the wrong daemon. Override if needed.
export DOCKER_CONTEXT ?= default

COMPOSE := docker compose -f serving/compose.yaml
VLLM    := http://localhost:8000

.PHONY: up up-nocache down logs health test bench db-up db-reset eval chat web

up:            ## start vLLM (prefix caching on) and wait until healthy
	$(COMPOSE) up -d --wait

up-nocache:    ## start vLLM with prefix caching off
	PREFIX_CACHE=--no-enable-prefix-caching $(COMPOSE) up -d --wait --force-recreate

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f vllm

health:
	curl -sf $(VLLM)/health && echo ok

test:
	cd loadgen && go vet ./... && go test ./...
	cd harness && uv run ruff check . && uv run pytest -q

db-up:         ## start Postgres (tenant data) on :5433
	docker compose -f harness/compose.yaml up -d --wait

db-reset:      ## recreate the shopco schema with seed data
	cd harness && uv run python -c "from agentdesk import db, config; db.reset(config.Settings.from_env().database_url)"

eval:          ## usage: make eval TRIALS=3 TASKS=T01,T02
	cd harness && uv run agentdesk-eval --trials $(or $(TRIALS),3) $(if $(TASKS),--tasks $(TASKS))

web:           ## test chat UI on http://127.0.0.1:8090 (needs make up + make db-up)
	cd harness && uv run agentdesk-web

chat:          ## usage: make chat CUSTOMER=C001
	cd harness && uv run agentdesk-chat $(or $(CUSTOMER),C001)

bench:         ## usage: make bench C=4 S=8 OUT=bench/raw/run.jsonl
	cd loadgen && go run . -url $(VLLM) -concurrency $(or $(C),4) -sessions $(or $(S),8) -out ../$(or $(OUT),bench/raw/run.jsonl)
