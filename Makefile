COMPOSE := docker compose -f serving/compose.yaml
VLLM    := http://localhost:8000

.PHONY: up up-nocache down logs health test bench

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

bench:         ## usage: make bench C=4 S=8 OUT=bench/raw/run.jsonl
	cd loadgen && go run . -url $(VLLM) -concurrency $(or $(C),4) -sessions $(or $(S),8) -out ../$(or $(OUT),bench/raw/run.jsonl)
