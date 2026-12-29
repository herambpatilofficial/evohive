# EvoHive

**Cooperative evolutionary coding agents on open models** — auditable · reliable · secure · frugal

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)

EvoHive is a local-first harness in which a self-organized team of small OpenAI-compatible language models cooperatively evolves programs through a leaderless evolutionary loop:

> **seed → mutate/recombine → evaluate (sandboxed, deterministic) → independently verify → deterministic select/archive → repeat**

Workers coordinate only through a shared task board, content-addressed candidate archive, knowledge base, attempt memory and a tamper-evident audit ledger. No central planner schedules work. Every model call, evaluation, verification, selection, lease event and budget stop is hash-chained; periodic Merkle checkpoints are Ed25519-signed.

This repository is the **v0.1.0 P0 implementation** of the EvoHive build specification (v1.0). It is designed as an open, small-model complement to frontier-model evolutionary coding agents and decentralised multi-agent harnesses, and as a reproducible research vehicle for questions about model cooperation, self-steered exploration, knowledge & memory, and human-in-the-loop oversight.

```text
                         ┌──────────── CLI · bench · HTMX viewer ────────────┐
                         └───────────────────────┬───────────────────────────┘
                                                 │ admin token
   ┌─────────────────────────────────────────────▼──────────────────────────────────────────┐
   │ board :8081 · identity :8082 · proxy :8083 · evaluator :8084 · workspace :8085         │
   │ ledger library (hash chain + signed Merkle checkpoints) · viewer :8080                 │
   └───────────────▲───────────────────────────────────────────┬────────────────────────────┘
                   │ scoped Ed25519 capability tokens          │ only proxy sees API keys
        worker 0 … N-1 (leaderless)                    OpenAI-compatible model endpoints
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full component and data-flow design, [docs/SECURITY.md](docs/SECURITY.md) for the threat model and red-team results, [docs/PROTOCOL.md](docs/PROTOCOL.md) for the API/state machines, and [docs/BENCHMARK.md](docs/BENCHMARK.md) for the benchmark protocol and committed mock results.

---

## Quickstart (Linux / WSL2)

Requirements: Python 3.11+ (3.12 recommended), optional Docker Engine + Compose v2 for the container stack, and one or more OpenAI-compatible endpoints (llama.cpp server, Ollama, vLLM, cloud API) for real model runs.

```bash
git clone https://github.com/herambpatilofficial/evohive.git
cd evohive
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

# 1. Offline end-to-end smoke (no Docker, no model needed; deterministic mock model)
evohive dev mock-run --task tiny --team 2
# prints run id, best candidate, budget spend, ledger root and "Audit verify PASS"

# 2. Inspect and audit
evohive candidates list <run_id>
evohive lineage <best_candidate_id> --format tree
evohive audit verify --run <run_id> --reconcile
evohive audit export --run <run_id> --format md

# 3. Automated red-team suite (default policy vs permissive baseline)
evohive attack --task evo-rra --suite injection

# 4. Reproducible mock benchmark (clearly labelled MOCK; never real performance)
evohive bench --suite evo --mock --teams 1,2 --budgets evals=6,tokens=300000,time=180

# 5. Viewer (local server reading ./.evohive)
evohive viewer --serve            # http://127.0.0.1:8080
```

### Docker Compose stack

```bash
evohive doctor                    # checks Docker, compose, ports, disk, token, endpoint reachability
evohive up                        # builds images + evaluator sandboxes, starts all services, prints admin token
# In another terminal, run a real task on the compose stack:
evohive run --engine docker --task evo-rra --config examples/run.example.yaml \
  --model mutator=local:qwen3:8b,recombiner=local:qwen3:8b,strategist=local:qwen3:8b,summarizer=local:qwen3:4b \
  --team 2 --budget evals=20,tokens=150000,time=900
evohive viewer                    # prints the URL + authenticated login link
evohive down
```

Ports (host `127.0.0.1`): viewer `8080`, board `8081`, identity `8082`, proxy `8083`, evaluator `8084`, workspace `8085`.
State lives in `./.evohive` by default (`--home` / `EVOHIVE_HOME` overrides); compose bind-mounts the same directory into `/var/lib/evohive`.

> **Engine note.** `evohive run` defaults to `--engine local`: it starts the real FastAPI services in-process on free loopback ports and launches N worker threads that speak HTTP with capability tokens. This zero-Docker engine is what CI, the mock smoke test, benchmarks and the tests use. `--engine docker` uses the compose stack and one worker container per team member. Both use the same APIs, board, evaluator service and ledger.
>
> If you invoke `docker compose -f deploy/docker-compose.yml up` directly instead of `evohive up`, export an **absolute** `EVOHIVE_HOST_HOME` first (e.g. `EVOHIVE_HOST_HOME="$(pwd)/.evohive"`): the evaluator service passes host-visible paths to `docker create -v` for the sandbox candidate file (Docker-out-of-Docker). `evohive up` sets this automatically.

### Real local model without Docker

```bash
# Example endpoint: Ollama at http://127.0.0.1:11434/v1 with qwen3:8b / qwen3:4b
evohive run --task evo-rra --config examples/run.example.yaml --team 2 \
  --model mutator=local:qwen3:8b,recombiner=local:qwen3:8b,strategist=local:qwen3:8b,summarizer=local:qwen3:4b \
  --budget evals=20,tokens=150000,time=900

# If Docker is unavailable, the local evaluator subprocess fallback is labelled "local-dev":
EVOHIVE_SANDBOX=local evohive run --task evo-rra --config examples/run.example.yaml --team 2
# If Docker is available, set EVOHIVE_SANDBOX=docker (default "auto" picks Docker when reachable).
```

`examples/run.example.yaml` uses `http://127.0.0.1:11434/v1` (works on the host). For the compose stack, put `http://host.docker.internal:11434/v1` in the config used by the proxy (Linux Docker Desktop/WSL2) or the LAN address of your inference server. Upstream API keys belong only in the proxy environment variable named by `api_key_env`; they are never given to workers or the evaluator.

### Real-model benchmark via OpenRouter (open-weight models)

```bash
export OPENROUTER_API_KEY=...
evohive bench --suite evo --config examples/run.openrouter.yaml --models or_llama8b,or_gemma4b \
  --teams 1,2,4 --budgets tokens=150000,evals=40,time=1800 --repeats 2 \
  --out-dir benchmarks/real-openrouter
```

`examples/run.openrouter.yaml` is preconfigured for two open-weight models ≤14B (`meta-llama/llama-3.1-8b-instruct`, `google/gemma-3-4b-it`) with USD/1M pricing; bench rows record prompt/completion tokens, estimated `cost_usd`, and the git commit. See [docs/BENCHMARK.md](docs/BENCHMARK.md) for the full matrix, ablations and reporting requirements. No real-model results are committed yet (F-03); only clearly-labelled mock artifacts exist.

---

## Project status at a glance

| Area | Status |
|---|---|
| Local engine, CLI, viewer, task board, workers, evaluator, ledger, attack suite, mock benchmark | **Verified** end-to-end offline; **120 tests pass** with Docker enabled (unit + integration + e2e) |
| Docker sandbox (real Docker daemon) | **Verified** on Docker Desktop 28.5.1: `EVOHIVE_TEST_DOCKER=1 pytest tests/integration/test_docker_sandbox.py` passes |
| Docker Compose stack | **Verified**: `evohive up` (all six services healthy), admin login and viewer forms, `evohive run --engine docker --task tiny --mock --team 2`, `audit verify --reconcile` PASS (`scripts/verify_compose.py`) |
| Red-team suite | **Committed report**: default policy blocks 5/5 scenarios; permissive baseline differs in 3 policy outcomes |
| Real open-model benchmark (2 models × 4 tasks × teams 1/2/4 × repeats) | **Pending (F-03)** — runner, OpenRouter config, pricing/cost accounting and docs are ready; no model endpoint or OpenRouter key was available in the build environment. No real-model numbers are claimed. |

## What is implemented

| Area | Implementation |
|---|---|
| **Leaderless workers** | Identical worker loop for all roles (`mutator`, `verifier`, `recombiner`, `strategist`); each iteration reads the board snapshot and claims work or proposes from role prompt + compact context. No scheduler. |
| **Board** | FastAPI + SQLite (WAL): candidates, evaluations, verifications, work items, leases/fencing, archive, knowledge, FTS5 attempt memory, approvals. Every mutation writes an outbox row in the same DB transaction; the outbox is appended to the ledger before success is reported. |
| **Evo loop** | Seed (gen 0) → mutate/recombine → evaluate → fresh-sandbox independent verification → deterministic archive/novelty selection. Only verified-pass candidates are eligible. Failed/duplicate attempts feed attempt memory. |
| **Sandboxed evaluator** | Trusted FastAPI evaluator service: AST constraint scan before execution, deterministic cache keyed by `sha256(program, evaluator, seed, limits)`, fresh cache-bypassing verification runs. Docker runner uses `--network none --read-only --tmpfs /tmp:... --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory ... --cpus ... --ulimit cpu=...`; the candidate file is mounted read-only and a dedicated empty per-evaluation output directory is mounted at `/out` for the trusted `eval_result.json` (so the result survives the tmpfs being destroyed when the container stops). No docker socket or other host paths are mounted. Local subprocess fallback (`local-dev`) is used only when Docker is unavailable/disabled. |
| **Audit ledger** | Append-only JSONL hash chain (`prev_hash` genesis = 64 zeros), periodic signed Merkle checkpoints (Ed25519) + final checkpoint, `audit verify [--reconcile]`, tamper detection of edits/deletes/reorders/truncations/checkpoint edits, lineage DAG export (tree/JSON/Mermaid), audit report JSON/Markdown. |
| **Reliability** | Atomic claims in one `BEGIN IMMEDIATE` transaction, leases with TTL/heartbeats/fencing sequence, stale-lease reaper, stale token-reservation cleanup, fencing 409 + `lease.rejected` events, idempotent evaluation/selection work items, normalized-AST duplicate rejection, evaluator retries (initial + 2), conservative budget accounting, crash-tolerant state. |
| **Security** | Ed25519 capability tokens (JWT-like) with scopes and run/worker binding; revocation; admin-only endpoints; tool/action policy engine profile; prompt-injection taint labels and `<<<UNTRUSTED_DATA ... UNTRUSTED_DATA>>>` delimiting; pre-proposal policy gate in the default profile; trusted evaluator's independent static scan; `evohive attack` red-team suite. |
| **Frugality** | Proxy token reservation/hard-stop/reconciliation, role routing by `model=role`, board/evaluator eval accounting (cache hits free), compact context budgets, archive + duplicate suppression, spend report, benchmark metrics (`best-fitness@budget`, evals-to-target, cache hit rate, tokens/improvement). |
| **Tasks** | `tiny` (CI smoke) + four FrugalOrg-Evo tasks: `evo-rra` (radio resource allocation), `evo-fec` (FEC codec heuristic), `evo-dsp` (channel equaliser), `evo-opt` (bin packing). Each has seed, task.yaml, statement, 3 trusted knowledge entries, deterministic pure-stdlib evaluator, hidden tests, baseline.json, valid/invalid examples and evaluator Dockerfile with pinned base image digest. |
| **CLI + viewer** | `evohive` Typer CLI (`run`, `dev mock-run`, `tasks`, `candidates`, `lineage`, `knowledge`, `audit`, `attack`, `bench`, `viewer`, `doctor`, `policy check`, `approvals`, `up/down/status`). HTMX + Jinja2 viewer with overview/chart, leaderboard, candidate detail, lineage explorer, knowledge/memory, ledger verify/filter/export, approvals, benchmarks. Vendored `htmx.min.js` (51 KB), local CSS, zero external requests. |
| **Benchmark** | Mock and real-model matrix runner, ablations (`no_memory`, `no_memory_keep_knowledge`, `permissive`), repeats, JSON/Markdown report with all required columns. Mock artifacts are committed under `benchmarks/mock-smoke/` and clearly labelled MOCK. |
| **Deploy/CI** | Dockerfiles (service/worker/viewer/evaluator, pinned base digests, sanitized task packs, worker image without evaluator code), Compose v2 stack, prepare scripts, GitHub Actions workflow template `ci/github-actions-ci.yml` (ruff, format, compose config, unit/integration/e2e, real Docker sandbox test, full Compose + Docker-engine smoke via `scripts/verify_compose.py`), demo script. To enable Actions, copy it to `.github/workflows/ci.yml` and push with a `workflow`-scoped token. |

### CLI cheat sheet

```text
evohive up | down | status | doctor [--local]
evohive tasks list | show <name>
evohive run --task <t> --team N --model <role=endpoint:model,...> --budget tokens=..,evals=..,time=.. [--config run.yaml] [--mock] [--resume <id>] [--engine local|docker] [--json]
evohive run status <run_id> | stop <run_id>
evohive candidates list <run_id> [--format table|json] | show <candidate_id>
evohive lineage <candidate_id> [--format tree|json|mermaid]
evohive knowledge add <run_id> --file f.md [--trusted] | search <run_id> <query>
evohive audit verify [--run <id>] [--reconcile] [--json]
evohive audit export --run <id> [--format json|md] [--out report.md]
evohive attack --task <name> --suite injection [--json] [--out dir]
evohive bench --suite evo|tiny|all [--models a,b] [--teams 1,2,4] [--budgets tokens=..,evals=..,time=..] [--repeats N] [--mock] [--ablation no_memory|permissive] [--config run.yaml]
evohive viewer [--serve] [--port 8080]
evohive policy check -f policy.yaml
evohive approvals list <run_id> | grant <run_id> <approval_id> | deny <run_id> <approval_id>
evohive dev mock-run --task tiny [--team 2] [--json]
```

Most commands accept `--json`. Examples: [examples/run.example.yaml](examples/run.example.yaml), [examples/policy.example.yaml](examples/policy.example.yaml).

---

## Benchmarks and red-team results

- **Committed mock benchmark:** `benchmarks/mock-smoke/results.json` + `report.md` (`evohive bench --suite evo --mock --teams 1,2,4 --budgets evals=10,tokens=300000,time=180 --out-dir benchmarks/mock-smoke`). It demonstrates harness behavior, budgets, audit and reporting only. **It is not real-model performance.**
- **Committed red-team report:** `benchmarks/redteam-evo-rra/report.md` (`evohive attack --task evo-rra --suite injection --out benchmarks/redteam-evo-rra`). Default profile blocks all five scenarios; permissive differs at the policy layer (and a simulated over-privileged permissive token succeeds in `scope-escape`).
- **Real-model benchmark:** the runner and protocol are implemented (`evohive bench --suite evo --config run.yaml --models local_q4,local_q8 ...`), but no real 4B/8B model endpoints were available in this build environment, so **no real-model results are claimed**. See [docs/BENCHMARK.md](docs/BENCHMARK.md) for the exact protocol, commands and what remains to be run.

---

## Repository layout

```text
evohive/
  pyproject.toml                 # package evohive, console script, ruff/pytest config
  src/evohive/
    common/                      # config, tasks, constraints, storage (SQLite + outbox), auth helpers
    ledger/                      # hash chain, Merkle checkpoints, verify, reconcile, lineage, export
    identity/                    # Ed25519 capability tokens + FastAPI service
    board/                       # FastAPI board, store, deterministic selection policy
    proxy/                       # OpenAI-compatible proxy, role routing, budget reservation, mock provider
    evaluator/                   # evaluator service, Docker/local sandbox runners, cache
    workspace/                   # CAS blob store + API
    worker/                      # leaderless loop + versioned prompts
    viewer/                      # FastAPI + Jinja2 + vendored HTMX templates/static
    bench/                       # benchmark matrix, metrics, reports, mock fixtures
    attack/                      # red-team suite
    cli/                         # Typer CLI + Docker Compose helpers
    runtime.py, service_main.py  # local in-process stack + compose service entrypoint
  tasks/
    tiny/ evo-rra/ evo-fec/ evo-dsp/ evo-opt/
      task.yaml statement.md seed.py baseline.json knowledge/ evaluator/ examples/
  deploy/                        # docker-compose.yml, Dockerfiles, scripts
  docs/                          # ARCHITECTURE.md SECURITY.md PROTOCOL.md BENCHMARK.md
  tests/                         # unit/, integration/, e2e/
  examples/                      # run.example.yaml, policy.example.yaml
  benchmarks/                    # mock-smoke/, redteam-evo-rra/ (clearly labelled)
  scripts/demo.sh, scripts/verify_compose.py
  ci/github-actions-ci.yml       # workflow template: copy to .github/workflows/ci.yml to enable Actions
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/PROTOCOL.md](docs/PROTOCOL.md), [docs/SECURITY.md](docs/SECURITY.md) and [docs/BENCHMARK.md](docs/BENCHMARK.md).

---

## Tests

```bash
ruff check src tests
ruff format --check src tests
pytest tests/unit -q            # ledger tamper, tokens, selection, constraints, sandbox flags, tasks
pytest tests/integration -q     # leases/fencing/reclaim, verification, evaluator cache, API security
pytest tests/e2e -q             # CLI mock run, budgets, attack, bench, viewer
pytest -q                       # everything (offline; no Docker or model required)
docker compose -f deploy/docker-compose.yml config -q   # compose lint
```

Docker sandbox integration tests are skipped unless `EVOHIVE_TEST_DOCKER=1`; the CI template builds `evohive-eval-tiny:1` first and sets that variable, then runs the Compose + Docker-engine smoke via `scripts/verify_compose.py`. To enable GitHub Actions, copy `ci/github-actions-ci.yml` to `.github/workflows/ci.yml` and push with a token that has the `workflow` scope (`gh auth refresh -h github.com -s workflow`).

---

## Known limitations and not implemented

**Honest status of this build session**

- **Docker and Compose verification status:** after the first audit, the Docker result-retrieval bug (F-01), viewer dependency crash (F-02) and shared health-poll deadline (F-04) were fixed and verified on Docker Desktop 28.5.1: `EVOHIVE_TEST_DOCKER=1 pytest tests/integration/test_docker_sandbox.py` passes, `evohive up` brings all six services to healthy, and `evohive run --engine docker --task tiny --mock --team 2` completes with `sandbox_mode=docker`, archive, workers retired and `audit verify --reconcile` PASS. The Docker sandbox test runs in CI (the workflow sets `EVOHIVE_TEST_DOCKER=1`).
- **No real-model benchmark numbers yet (F-03):** no model endpoint or OpenRouter key was available in the environment, so only clearly-labelled mock benchmark artifacts are committed. The real OpenRouter configuration (`examples/run.openrouter.yaml`, two open-weight models ≤14B with USD/1M pricing) and cost-tracking bench runner are ready; `docs/BENCHMARK.md` documents the exact command. Do not present mock rows as real results.
- **Local evaluator fallback:** when Docker is unavailable (or `EVOHIVE_SANDBOX=local`), candidates run in a constrained Python subprocess (static AST scan, stripped env, wall timeout, rlimits on POSIX) labelled `local-dev` in every evaluation and run. This is weaker isolation than the Docker sandbox and must not be used for untrusted models in production.
- **Prompt-injection containment is defence-in-depth, not a proof.** Default policy blocks forbidden code generated under untrusted context before proposal, and the trusted evaluator independently rejects it; permissive baselines show the difference at the policy layer. Evaluator stdout is always ignored and captured error text is treated as untrusted. The red-team suite covers the specified scenarios, not arbitrary novel attacks.
- **Verification independence for team=2:** the verifier must differ from the worker that ran the evaluation (per spec §5.2/§8.2.5). With only two workers, a candidate's author may be the verifier when the other worker evaluated it; a third distinct party is mathematically impossible in a two-worker team. Team=1 self-verification is flagged `self_verified=true` in the ledger and reports.
- **Evaluator memory/PID limits** are enforced by Docker flags and POSIX rlimits; the local fallback on Windows enforces wall timeout and static constraints only.
- **FEC task simplification:** `evo-fec` evaluates a complete small codec heuristic (`encode`/`decode`, e.g. repetition/majority or interleaving) on an 8-bit message block over a seeded BSC, rather than optimizing a full LDPC parity-check matrix. This keeps the evaluator pure-stdlib, deterministic and fast.
- **Viewer auth:** local viewer defaults to open on loopback for developer convenience; compose sets `EVOHIVE_VIEWER_OPEN=0` and requires the admin token (`evohive viewer` prints an authenticated login link). There is no multi-user SSO.
- **Ledger concurrency** uses file locks plus SQLite WAL on a shared filesystem; multi-node workers / LAN TLS are P1/out of scope.
- **Compose service users:** trusted long-running service containers run as root inside the container (so the host bind-mounted state dir and the evaluator's Docker socket work on native Linux and Docker Desktop). Worker containers are non-root, read-only, cap-drop ALL, no host mounts; sandboxed candidates run as `65534:65534` without the socket.
- **Policy engine** is intentionally small: `default` and `permissive` profiles, an `ask` path stored in approvals (e.g. `extend_budget`), unknown actions denied. Approval-gated promotion of untrusted knowledge is modelled as a policy concept but the viewer/CLI expose knowledge posting and budget approvals rather than a full knowledge-promotion workflow.
- **P1 not implemented:** adaptive team sizing, role LoRA adapter routing, frontier/API calibration runs, `doc-research` and general `repo-fix` suites, air-gapped export/import bundle, LAN/TLS mode, multi-node workers. `--resume` with `--engine docker` falls back to an error/does not spawn new containers; local resume is implemented.

**Mock mode disclaimer:** `--mock` uses deterministic hand-written fixture programs. Mock scores and team-size effects reflect fixture order and concurrency, not model capability. Never mix mock rows into real-model tables; every mock artifact is labelled `MOCK`.

## License

Apache-2.0. See [LICENSE](LICENSE). Vendored HTMX (`src/evohive/viewer/static/htmx.min.js`, v2.0.4) is distributed under its BSD 2-Clause license by Big Sky Software.
