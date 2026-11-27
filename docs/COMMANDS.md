# Commands Log

Every terminal command run for this project, grouped by stage, with what it does and what we learned.
Commands marked **(you)** needed `sudo` and were run by you. The rest were run by the assistant.

Append new stages at the bottom. Keep the "why" short; it's the part worth learning.

---

## Stage 0. Machine check: "is there a GPU?"

**Goal:** find out what hardware the project can use.

```bash
nvidia-smi --query-gpu=name,memory.total --format=csv
```
Asks the NVIDIA driver for GPU name and memory. It failed with "couldn't communicate with the NVIDIA driver", meaning the driver wasn't loaded, not that the GPU was missing.

```bash
nproc; free -h
```
CPU core count (16) and RAM (15 GB, ~4–6 GB free). RAM limits how many containers you can run.

```bash
for t in kind kubectl helm docker go python3 uv; do command -v $t; done
```
`command -v` prints a tool's path if it's installed. A quick inventory.

## Stage 1. Diagnose the "missing" GPU

**Goal:** find why the driver didn't load.

```bash
lspci -nn | grep -Ei 'vga|3d|display'
```
Lists PCI devices. Showed two GPUs: Intel integrated and **NVIDIA RTX 3050 6GB Laptop**. So the hardware was there.

```bash
lsmod | grep -E 'nvidia|nouveau'
```
Lists loaded kernel modules. Only `nvidia_wmi_ec_backlight` was loaded, not the main `nvidia` module.

```bash
dpkg -l | grep -E '^ii\s+(nvidia-driver|libnvidia-compute|nvidia-kernel)'
```
Shows installed packages. Driver 595 userspace was installed.

```bash
uname -r
```
Running kernel: `7.0.0-38-generic`.

```bash
mokutil --sb-state
```
Secure Boot state. Disabled, so unsigned modules weren't the problem.

```bash
modprobe -n -v nvidia
```
Dry-run of loading the module. Error: "Module nvidia not found in directory /lib/modules/7.0.0-38-generic". **This was the root cause.**

```bash
for k in /lib/modules/*; do find "$k" -name 'nvidia.ko*'; done
```
Checked each installed kernel for the module. Only `7.0.0-34` had it.

```bash
apt-cache policy linux-modules-nvidia-595-open-$(uname -r)
```
Showed the matching module package existed in the repos but wasn't installed.

**Lesson:** NVIDIA's kernel module is built per kernel version. A kernel update without the matching `linux-modules-nvidia-*` package leaves the GPU unusable.

## Stage 2. Fix the driver (you)

```bash
sudo apt update
sudo apt install linux-modules-nvidia-595-open-7.0.0-38-generic \
                 linux-modules-nvidia-595-open-generic-hwe-24.04
sudo reboot
```
Installs the module for the running kernel and the meta-package that tracks future kernels.

Verify:
```bash
find /lib/modules/$(uname -r) -name 'nvidia.ko*'
lsmod | grep ^nvidia
nvidia-smi
```
Module present and loaded; `nvidia-smi` showed the RTX 3050, 6144 MiB, driver 595.99.02, CUDA 13.2.

**Lesson:** use `sudo apt full-upgrade` (not `upgrade`) so the module package follows the kernel.

## Stage 3. Let containers use the GPU

**Goal:** vLLM runs in Docker, so Docker needs GPU access.

NVIDIA Container Toolkit (you):
```bash
KEYRING=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
LIST_URL=https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor --yes -o "$KEYRING"
curl -fsSL "$LIST_URL" | sed "s#deb https://#deb [signed-by=$KEYRING] https://#g" | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt update
sudo apt install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
```
Adds NVIDIA's signed apt repo, installs the toolkit, and writes an `nvidia` runtime into `/etc/docker/daemon.json`.

**Lessons from failed attempts:**
- A pasted command split across lines broke `sed` ("unterminated `s' command"). Set long values in variables first.
- `sudo echo ... > file` fails with "Permission denied": the `>` runs in *your* shell, not as root. Use `... | sudo tee file`.

Test:
```bash
docker run --rm --gpus all ubuntu:24.04 nvidia-smi
```
Failed: "failed to discover GPU vendor from CDI".

Diagnosis:
```bash
cat /etc/docker/daemon.json     # nvidia runtime was registered
ls /var/run/cdi                 # GPU spec (CDI) was generated
docker context ls               # active context: desktop-linux
dpkg -l | grep docker-desktop   # only Docker Desktop installed
systemctl status docker         # "Unit docker.service could not be found"
```
**Root cause:** only Docker Desktop was installed. On Linux it runs containers inside a VM that can't see the GPU. The toolkit config was for a native engine that didn't exist.

## Stage 4. Install native Docker Engine (you)

The install was wrapped in a script to avoid paste/redirect problems: `/tmp/install-docker-engine.sh`.

```bash
bash -n /tmp/install-docker-engine.sh   # syntax check only, runs nothing
sudo bash /tmp/install-docker-engine.sh
```
The script:
1. Downloads Docker's GPG key to `/etc/apt/keyrings/docker.asc`.
2. Writes `/etc/apt/sources.list.d/docker.list` as a **single line** (a two-line entry had broken every `apt` command).
3. `apt-get install docker-ce docker-ce-cli containerd.io docker-buildx-plugin`.
4. `nvidia-ctk runtime configure --runtime=docker`, then enables and restarts Docker.
5. `usermod -aG docker $USER` so you can run `docker` without sudo (needs a new login).

Verify:
```bash
systemctl is-active docker              # active
docker context use default              # switch CLI from Docker Desktop to native engine
sg docker -c 'docker info'              # sg = run with the docker group before re-login
docker run --rm --gpus all ubuntu:24.04 nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
```
Output: `NVIDIA GeForce RTX 3050 6GB Laptop GPU, 6144 MiB, 595.99.02`. Containers can use the GPU.

**Lesson:** `docker context` decides which daemon the `docker` CLI talks to. `default` = native engine (GPU works), `desktop-linux` = Docker Desktop VM.

## Stage 5. First vLLM run on the GPU

**Goal:** confirm the project's real workload runs.

```bash
nvidia-smi --query-gpu=name,memory.used,memory.total,compute_cap --format=csv,noheader
df -h /; free -h
```
Compute capability 8.6 (Ampere, supported by vLLM), 309 GB disk free.

First attempt:
```bash
docker run -d --name agentdesk-vllm --gpus all -p 8000:8000 --ipc=host \
  -v ~/.cache/huggingface:/root/.cache/huggingface \
  vllm/vllm-openai:latest --model Qwen/Qwen3-1.7B \
  --gpu-memory-utilization 0.85 --max-model-len 8192 \
  --enable-auto-tool-choice --tool-call-parser hermes
```
- `--gpus all`: give the container the GPU.
- `--ipc=host`: PyTorch uses shared memory between processes; the default 64 MB isn't enough.
- `-v ~/.cache/huggingface:...`: keep downloaded models on the host so restarts don't re-download.
- `--gpu-memory-utilization`: fraction of VRAM vLLM may use (weights + KV cache + CUDA graphs).
- `--max-model-len`: longest prompt + output allowed per request.
- `--enable-auto-tool-choice --tool-call-parser hermes`: parse Qwen3's tool-call output into OpenAI `tool_calls`.

```bash
docker logs agentdesk-vllm 2>&1 | grep -E 'Error|KV cache|Model loading'
```
Failed: "0.88 GiB KV cache is needed... available KV cache memory (0.39 GiB)". Weights took 3.22 GiB, CUDA graphs and the desktop took the rest.

**Lesson:** vLLM refuses to start if it can't fit even one max-length request in the KV cache.

Second attempt (works):
```bash
docker run -d --name agentdesk-vllm --gpus all -p 8000:8000 --ipc=host \
  -v ~/.cache/huggingface:/root/.cache/huggingface \
  vllm/vllm-openai:latest Qwen/Qwen3-1.7B \
  --gpu-memory-utilization 0.92 --max-num-seqs 32 --max-model-len 8192 \
  --enable-auto-tool-choice --tool-call-parser hermes
```
- Model passed as a positional argument (vLLM 0.32 deprecates `--model`).
- `0.92` gives more VRAM to the KV cache.
- `--max-num-seqs 32`: fewer concurrent sequences means less memory reserved for CUDA graphs and scheduling.

Result: "GPU KV cache size: 10,688 tokens", 4.8 GB VRAM used.

```bash
curl -sf localhost:8000/health
```
Health endpoint; returns 200 once the model is loaded.

Feature tests (`/tmp/vtest.py`, `/tmp/vtest2.py`, plain Python `urllib` against `/v1/chat/completions`):
- Guided JSON with `response_format: json_schema` returned valid JSON.
- ~43 tokens/s single stream.
- Tool calling: 0/5 with a vague tool description and two tools; 5/5 with a clearer description and one tool.

```bash
curl -s localhost:8000/metrics | grep -E '^vllm:(prefix_cache_(queries|hits)_total|kv_cache_usage_perc)'
```
Prometheus metrics. `prefix_cache_hits_total / prefix_cache_queries_total` = prefix cache hit rate (~81% on repeated system prompts).

**Lesson:** tool descriptions are part of the harness and change the model's behavior. They need evals.

Stop or restart the server:
```bash
docker rm -f agentdesk-vllm
```

## Stage 6. Install Understand-Anything (side tool)

Not part of AgentDesk; listed for completeness.

```bash
curl -fsSL https://raw.githubusercontent.com/Egonex-AI/Understand-Anything/main/install.sh -o /tmp/ua-install.sh
bash /tmp/ua-install.sh kiro
```
Downloaded and read the installer before running it, instead of `curl | bash`.

---

## Stage 7. Phase 1 build

**Goal:** a reproducible serving setup, a load generator, and the first measured result.

Tool versions:
```bash
go version; python3 --version; uv --version; docker compose version
```
Go 1.27.2, Python 3.12.3, uv 0.8.22, Compose v5.6.0.

Repo and serving:
```bash
git init -b main
docker compose -f serving/compose.yaml config -q   # validate compose syntax without starting anything
docker tag vllm/vllm-openai:latest vllm/vllm-openai:v0.32.0
```
Compose pins `vllm/vllm-openai:v0.32.0`. `latest` changes over time, and a moving image makes benchmarks incomparable. The tag was applied to the already-downloaded image (the logs reported version 0.32.0) so nothing re-downloads.

```bash
make up        # docker compose up -d --wait: starts vLLM, blocks until the healthcheck passes (~60 s)
make health    # curl /health
make down      # stop and remove the container
make logs      # follow vLLM logs
```
`--wait` uses the compose `healthcheck`, so scripts don't need sleep loops.

Load generator:
```bash
cd loadgen && go mod init agentdesk/loadgen   # create the Go module (no dependencies, stdlib only)
gofmt -w .                                    # standard Go formatting
make test                                     # go vet ./... && go test ./...
```
`go vet` catches suspicious code (wrong printf verbs, copied locks); `go test` runs `loadgen_test.go`.

```bash
make bench C=2 S=2 OUT=bench/raw/smoke.jsonl
```
Smoke run: 14 requests, 0 failed, 89.9% prefix-cache hit rate. Each JSON line holds one request's TTFT, ITL, token counts and error.

Experiment 01:
```bash
chmod +x bench/exp01-prefix-cache.sh
bash -n bench/exp01-prefix-cache.sh          # syntax check
nohup bench/exp01-prefix-cache.sh > bench/raw/exp01.out 2>&1 &
```
Runs prefix cache off then on, at concurrency 1/4/16; `nohup ... &` keeps it running in the background. Takes ~15 minutes.

**Bug hit and fixed:** the first run stopped silently after starting the server. The line `docker logs ... | grep -m1 ...` was the cause: `grep -m1` exits after the first match, `docker logs` gets SIGPIPE writing to the closed pipe, and with `set -o pipefail` that non-zero exit aborts the script. Fix: let grep read everything, then `tail`.

Useful while it runs:
```bash
curl -s localhost:8000/metrics | grep -E '^vllm:num_requests_(running|waiting)'   # how many requests run vs queue
nvidia-smi --query-gpu=memory.used,utilization.gpu --format=csv -l 2              # GPU memory and load every 2 s
```

Result: p95 TTFT −90% (c=1, c=4) and −96.5% (c=16); 3.8x throughput at c=16. See `bench/results/01-prefix-cache.md`.

## Stage 8. Logging to the SecondBrain vault

**Goal:** keep a build log in Obsidian, written safely.

Every vault write goes through claude-obsidian's transaction engine. A helper script builds the bundle; nothing touches the vault until `apply`.

```bash
python3 ~/.kiro/agentdesk-vault/agentdesk_vault_save.py page.md "<log line>" hot.md
```
Builds one `save` bundle (session page + `wiki/index.md` + `wiki/log.md` + `wiki/hot.md`), records each file's SHA-256 as a precondition, then runs `transaction inspect`. Inspect validates and prints an `approval_sha256`; it writes nothing.

```bash
CORE=~/.kiro/vendor/claude-obsidian/scripts/claude-obsidian.py
python3 $CORE transaction apply BUNDLE.json --vault ~/SecondBrain --approved-plan-sha256 <hash from inspect>
```
Applies exactly the inspected plan. If the vault changed since inspect, the SHA-256 preconditions fail (exit 75) and nothing is written.

**Lesson:** "dry-run, then apply the exact hash you reviewed" is the same pattern as `terraform plan -out` + `terraform apply plan`.

## Stage 9. Phase 2: ShopCo tenant, agent loop, evals

**Goal:** a real agent with real tools on real data, graded on database state.

Postgres:
```bash
ss -ltn | grep -E ':(5432|5433) '     # which ports are already listening (5432 was in use by another project's container)
docker pull -q postgres:18
docker compose -f harness/compose.yaml up -d --wait     # = make db-up; Postgres on host port 5433
docker exec -i agentdesk-db psql -q -U agentdesk -d shopco -v ON_ERROR_STOP=1 < harness/agentdesk/tenants/shopco/schema.sql
docker exec agentdesk-db psql -U agentdesk -d shopco -c "select status, count(*) from shopco.orders group by 1"
```
- `docker exec -i ... < file` pipes a SQL file into `psql` inside the container.
- `-v ON_ERROR_STOP=1` makes psql stop at the first SQL error instead of carrying on.
- `make db-reset` does the same reset from Python (`agentdesk.db.reset`).

Python project:
```bash
cd harness
uv sync                      # create .venv and install deps from pyproject.toml (writes uv.lock)
uv pip list | grep -i openai # check installed versions
uv run python -c "..."       # run inside the venv without activating it
```
Checked the real `openai` 3.x API surface against vLLM before writing code against it.

Quality gates:
```bash
uv run ruff check --fix .    # lint and auto-fix
uv run ruff format .         # formatter (like gofmt)
uv run pytest -q             # 41 tests; tool tests run against the real Postgres
make test                    # Go + Python together
```

Evals:
```bash
make eval TRIALS=1 TASKS=T01,T02,T17     # quick smoke run on a few tasks
cd harness && nohup uv run agentdesk-eval --trials 5 --concurrency 4 --out ../bench/raw/exp02/baseline.jsonl > ../bench/raw/exp02/baseline.out 2>&1 &
make chat CUSTOMER=C001                  # talk to the agent yourself; changes roll back unless --commit
```

Inspecting failures (raw results are JSON lines, one conversation each):
```bash
python3 - <<'EOF'
import json
for l in open('bench/raw/exp02/baseline.jsonl'):
    r = json.loads(l)
    if not r['passed']: print(r['task'], r['problems'])
EOF
```

Checking the database by hand:
```bash
docker exec agentdesk-db psql -tA -U agentdesk -d shopco -c "select count(*) from shopco.refunds"
```
`-t` drops headers, `-A` drops alignment: output is just the value, handy in scripts.

**Bug hit and fixed:** the first smoke eval reported A10002 as already cancelled and A10001 as already refunded. In psycopg 3, `conn.transaction()` when no transaction is open starts a *top-level* transaction and **commits** on exit; the `rollback()` afterwards had nothing left to undo. Tests had been committing real refunds. Fix: callers open `conn.transaction(force_rollback=True)` around the whole conversation (tool calls become savepoints inside it), the registry raises if a tool runs outside a transaction, and the test session asserts the DB still equals the seed at the end.

Result: 76/100 trials pass, pass^5 14/20. Biggest failure: the model *says* it will act but doesn't call the tool. See `bench/results/02-shopco-baseline.md`.

## Stage 10. Phase 3: harness hardening

**Goal:** fix the phase-2 failures and measure each fix on its own.

New commands:
```bash
make db-reset                                  # now also creates the agentdesk schema (audit log)
cd harness && uv run agentdesk-approve list    # pending refund requests over 200 USD
uv run agentdesk-approve approve 3 --as alice  # pending -> approved, inserts the refund (commits)
uv run agentdesk-approve reject 3 --as alice   # pending -> rejected
```

Switches (environment variables read once by `Settings.from_env()`):
```bash
AGENTDESK_PROMPT=v1|v2           # system prompt version
AGENTDESK_ACT_GUARD=0|1          # re-sample "announce without acting" replies with tool_choice=required
AGENTDESK_REQUIRE_QUOTES=0|1     # refund tool checks the customer said "unused"
AGENTDESK_PROMPT=v1 AGENTDESK_ACT_GUARD=0 make eval TRIALS=5   # env prefix applies to one command only
```

Smoke runs on just the failing tasks before paying for a full run:
```bash
cd harness && uv run agentdesk-eval --trials 2 --tasks T02,T05,T06,T11,T13,T19,T20 --out ../bench/raw/exp03/smoke.jsonl
```
The smoke run caught two bugs before the full experiment (quote substring inside "I don't know if the item is unused"; a tools.py edit that never applied because the formatter had rewrapped the text).

Full experiment (four configs, each adding one change, 100 conversations each, ~7 minutes):
```bash
bench/exp03-harness.sh
mkdir -p bench/raw/exp03/attempt1 && mv bench/raw/exp03/[ABCD].* bench/raw/exp03/attempt1/   # keep the first attempt
```

Checking the audit log (empty after evals and tests, because they roll back):
```bash
docker exec agentdesk-db psql -tA -U agentdesk -d shopco -c "select count(*) from agentdesk.tool_calls"
docker exec agentdesk-db psql -U agentdesk -d shopco -c "select conversation_id, tool, ok, result from agentdesk.tool_calls order by id desc limit 5"
```

**Gotcha: Docker context switched under us.** Mid-session, `docker ps` stopped showing the AgentDesk containers; they looked deleted. They were fine. The CLI context had changed to `desktop-linux` (Docker Desktop started for another project), so `docker` was talking to a different daemon.
```bash
docker context show                    # which daemon the CLI talks to
docker --context default ps            # ask the native engine explicitly
```
Fix: the Makefile and bench scripts now `export DOCKER_CONTEXT=default`. That environment variable overrides `docker context use` for those commands only.

Result: 66 → 77 → 81 → 79 (prompt v2, act guard, unused check). See `bench/results/03-harness-hardening.md`.

## Stage 11. Scripted customer and the test chat UI

**Goal:** an eval whose failures point at the agent, and a browser UI to try the agent by hand.

Docker context back to the native engine after Docker Desktop was closed:
```bash
docker context show          # was desktop-linux
docker context use default   # GPU containers live here
```

Scripted vs LLM customer (experiment 04):
```bash
bench/exp04-customer.sh                                        # both customers, 100 conversations each
cd harness && uv run agentdesk-eval --customer scripted --trials 5   # scripted is now the default
uv run agentdesk-eval --customer llm --trials 5                # model plays the customer (noisier, more realistic)
AGENTDESK_PROMPT=v1 AGENTDESK_ACT_GUARD=0 AGENTDESK_REQUIRE_QUOTES=0 \
  uv run agentdesk-eval --customer scripted --trials 5         # weak harness: does the eval still catch it?
```
The weak-harness run found a real bug: a 350 USD refund could be split into 200 + 150 to dodge approval. Fixed by applying the 200 limit to the order's total refunds.

Test chat UI:
```bash
make web                     # = cd harness && uv run agentdesk-web; serves http://127.0.0.1:8090
```
Open http://127.0.0.1:8090. Pick a customer, toggle prompt/guard/unused check, chat. Each tool call shows its arguments and result; the right panel shows orders, approval requests (with Approve/Reject buttons) and credits **inside your sandbox**. Nothing is committed: "Reset" rolls back.

Driving the API with curl (what the page does):
```bash
B=http://127.0.0.1:8090
curl -s $B/api/customers
SID=$(curl -s -X POST $B/api/sessions -H 'Content-Type: application/json' -d '{"customer_id":"C001"}' \
      | python3 -c 'import sys,json; print(json.load(sys.stdin)["session_id"])')
curl -s -X POST $B/api/sessions/$SID/messages -H 'Content-Type: application/json' -d '{"text":"Refund A10001, it is unused."}'
curl -s $B/api/sessions/$SID/state
curl -s -X POST $B/api/sessions/$SID/reset
```
`$(...)` captures a command's output into a variable; the inline Python pulls one field out of the JSON.

Running it in the background and stopping it:
```bash
cd harness && nohup uv run agentdesk-web > /tmp/agentdesk-web.log 2>&1 &
pkill -f agentdesk-web       # stop it
```

Proving the sandbox doesn't leak (should print 0 even after a refund in the UI):
```bash
docker exec agentdesk-db psql -tA -U agentdesk -d shopco -c "select count(*) from shopco.refunds where order_id='A10001'"
```

**Bug the tests caught:** API responses with tool results crashed with "Decimal is not JSON serializable"; the server now encodes with the same `to_json` the model path uses.
