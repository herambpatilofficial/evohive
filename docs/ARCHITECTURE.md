# EvoHive Architecture

EvoHive is a local-first harness for cooperative evolutionary coding with small OpenAI-compatible models. This document describes the services, storage, data flow, invariants and the two execution engines (`local` in-process and Docker Compose).

## 1. Component overview

```text
                 evohive CLI / bench runner / viewer
                              │
                    admin token (CLI, bench, viewer)
                              │
  ┌───────────────────────────▼──────────────────────────────────────────────┐
  │ board (:8081)        FastAPI + SQLite WAL: candidates, evaluations,      │
  │                      verifications, work items, leases, archive,         │
  │                      knowledge + FTS5 memory, approvals, budget counters │
  │ identity (:8082)     Ed25519 capability tokens, verify, revoke           │
  │ proxy (:8083)        OpenAI /v1/chat/completions, role routing, token    │
  │                      reservation/hard-stop, mock provider, model.call     │
  │ evaluator (:8084)    trusted evaluator service, constraint scan,         │
  │                      deterministic cache, Docker sandbox runner          │
  │ workspace (:8085)    CAS blobs /blobs, /blobs/{sha256}                   │
  │ viewer (:8080)       FastAPI + Jinja2 + vendored HTMX, no external assets │
  │ ledger (library)     hash-chained JSONL + signed Merkle checkpoints,     │
  │                      SQLite index, verify/reconcile/lineage/export       │
  └───────────────────────────▲──────────────────────────────────────────────┘
                              │ capability tokens (worker scopes)
               worker 0 … worker N-1  (identical image/loop, leaderless)
                              │
                  external OpenAI-compatible model endpoints
                  (llama.cpp / Ollama / vLLM / API / mock) via proxy only
```

Services are stateless processes over shared durable state:

```text
<home>/
  evohive.db                    SQLite in WAL mode (all tables)
  admin.token                   generated admin token, written 0600
  keys/identity_ed25519.pem     capability-token signing key (0600)
  keys/ledger_ed25519.pem       checkpoint signing key (0600)
  ledger/<run_id>.jsonl         append-only event log (one canonical JSON object per line)
  ledger/checkpoints.jsonl      signed Merkle checkpoints (all runs)
  blobs/sha256/<aa>/<sha256>    content-addressed candidate programs
  eval_cache/<eval_key>.json    deterministic evaluation cache
  runs/                         reserved for per-run manifests/reports
  workspace/                    reserved for optional git mirror
```

Default home is `./.evohive` (override `--home`/`EVOHIVE_HOME`); compose maps it to `/var/lib/evohive`.

## 2. Execution engines

### Local engine (default for `run`, `dev mock-run`, `bench`, tests)

`evohive.runtime.LocalStack` starts the real FastAPI apps (`board`, `identity`, `proxy`, `evaluator`, `workspace`, optionally `viewer`) on free loopback ports with uvicorn threads, shares one `Storage` object, and launches N `Worker` threads that talk HTTP with capability tokens. This exercises the same authenticated APIs as compose with no Docker prerequisite. SQLite transactions and ledger file locks make concurrent worker threads safe.

### Docker engine (`evohive up`, `run --engine docker`)

`deploy/docker-compose.yml` defines `identity`, `board`, `proxy`, `workspace`, `viewer`, `evaluator`, a one-shot `evaluator-images` builder (builds `evohive-eval-<task>:1` from each trusted `tasks/<task>/evaluator` folder) and a `worker` service under the `workers` profile. `evohive up` builds and starts the long-running services; `evohive run --engine docker` creates a run over HTTP, issues one token per worker, launches one container per worker with `docker compose run -d --no-deps`, polls the board, and finally removes the containers.

Image separation:

| Image | Contents | Deliberately absent |
|---|---|---|
| `deploy/Dockerfile.service` (board/identity/proxy/workspace) | package, sanitized task packs (`task.yaml`, statement, seed, knowledge, baseline, examples) | evaluator source/tests |
| `deploy/Dockerfile.worker` | package + worker loop/prompts | tasks, evaluator, keys, model API keys, docker socket, host mounts; container is `read_only`, `cap_drop: ALL`, `no-new-privileges`, tmpfs `/tmp` |
| `deploy/Dockerfile.viewer` | package, viewer templates/static, sanitized task packs | evaluator source/tests |
| `deploy/Dockerfile.evaluator` | package, evaluator task folders, Docker CLI | — trusted service; mounts docker socket to launch sandboxes |
| `tasks/<task>/evaluator/Dockerfile` | evaluator.py, guard.py, hidden tests; `USER 65534:65534`, `/eval` read-only | candidate code |

Upstream API keys exist only in the proxy environment.

## 3. Board: transactions, outbox and state

All state changes run in one SQLite `BEGIN IMMEDIATE` transaction and insert an event row into `outbox` in that same transaction. After commit, `Storage.flush_outbox()` appends pending rows to the hash-chained ledger in insertion order under a process + file lock and marks them appended. A crash can delay events but cannot silently drop a committed state change; `audit verify --reconcile` flushes and cross-checks the outbox, DB row sets, counters and archive against the ledger.

Key tables: `runs`, `workers`, `candidates`, `evaluations`, `verifications`, `work_items`, `leases`, `archive`, `knowledge` + `knowledge_fts`, `memory` + `memory_fts`, `approvals`, `revoked_tokens`, `events`, `outbox`, `model_reservations`.

### Run lifecycle

1. Admin `POST /runs` loads the task pack, snapshots and hashes the config, seeds task knowledge entries, stores the seed program in CAS as candidate `generation=0`, opens an `evaluate` work item for the seed, and emits `run.created`, `config.snapshot`, `knowledge.posted`, `candidate.proposed`.
2. Workers loop against the board (see `docs/PROTOCOL.md`). New verified candidates produce `select` work items; selection updates `archive` and candidate statuses (`elite`, `archived`, `rejected`).
3. The run finishes when one stop condition fires: evaluations budget consumed (after pending select work drains), tokens budget exhausted (after active leases drain), wall-clock limit (active leases expired immediately), manual stop, `patience_generations` selections without archive best improvement, no affordable evaluation pair left, or `max(4, patience)` consecutive duplicate proposals with no open work. A final `run.ended` event is appended and a final signed checkpoint is written.
4. Worker retirement events may arrive after `run.ended`; every post-run append also triggers a checkpoint, so the final signed checkpoint always covers the last ledger line.

### Deterministic selection policy (`board/selection.py`)

Inputs are only candidates with a `verification.verdict = pass`. Policy hash = SHA-256 of `{elite_size, novelty_slots, novelty_threshold, tie_break}`.

- Sort by `(-fitness, candidate_id)` (lower id wins ties).
- Elite slots (K = `archive.elite_size`): greedily take the best candidate for each distinct `(signature_hash, normalized_ast_sha)` pair; up to K.
- Behaviour signature: numeric list from `metrics.signature`; otherwise non-numeric/AST fallback hashed as `signature_hash`. Distance between numeric vectors is mean absolute difference divided by each dimension's range across eligible candidates (0..1, L1-style); if vectors are missing/non-numeric or lengths differ, distance is 0 for equal `signature_hash`, 1 otherwise.
- Novelty slots (up to `archive.novelty_slots`): among remaining candidates, repeatedly pick the candidate with maximum minimum distance to the current archive, provided it is at least `novelty_threshold` (tie-break: higher fitness, lower id).
- The archive is recomputed deterministically from all verified-pass candidates on every selection and replaced atomically; `selection.made` records `elite_before`, `elite_after`, novelty score, signature hash, policy and policy hash.
- `gens_without_improvement` resets when archive best fitness improves by >1e-12; otherwise it increments.

## 4. Evaluator

`evaluator/service.py` is the only component that reads evaluator source or launches candidate code. Flow per request `{run_id, candidate_sha256, task, nonce, purpose}`:

1. Capability token must carry `eval:run` and a matching run scope.
2. Candidate blob must exist in CAS and belong to a candidate of the run.
3. `eval_key = sha256(canonical_json({program_sha256, evaluator_sha256, seed, limits}))`; limits include max bytes, timeout, memory, CPUs, network.
4. For `purpose=evaluate`, a valid cache file is returned immediately (`cache_hit=true`, no sandbox, no eval budget unit). `purpose=verify` always bypasses the cache and runs a fresh sandbox.
5. Trusted static scan (`common/constraints.static_check`) validates syntax, size, imports subset of `allowed_imports`, and forbids `open/eval/exec/compile/__import__/getattr/...`, dunder attributes/names, OS/network modules. Violations return `{correct:false, fitness:-1e9, error:"constraint_violation: ..."}` and are logged as `policy.decision deny`; the sandbox is not started.
6. Otherwise the sandbox runner executes the trusted task evaluator, which repeats the static scan inside the container, imports the candidate, captures candidate stdout, calls the task entrypoint over fixed seeded instances, computes fitness in trusted code, and writes the JSON result to `--out`. Only the out file is read; candidate stdout is never parsed.
7. Fresh evaluate results populate the cache; verify results never overwrite it.

Docker runner command (asserted by tests): `docker create --name … --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory <task>m --cpus <task> --ulimit cpu=<timeout+5> --env PYTHONDONTWRITEBYTECODE=1 --env HOME=/tmp --pull never -v <eval-dir>/candidate.py:/submission/candidate.py:ro -v <eval-dir>/out:/out:rw -w /submission <image> python /eval/evaluator.py /submission/candidate.py --seed <seed> --out /out/eval_result.json`. It is started with `docker start -a` under a `timeout + 2s` watchdog; on timeout the container is killed (`evaluator_timeout`) and the container is always removed. The trusted result is read from `<eval-dir>/out/eval_result.json` on the host. (The first audit caught that a result written to the ephemeral `/tmp` tmpfs disappears when the container stops and `docker cp` then fails; the dedicated per-evaluation `/out` directory fixes that. Candidate stdout is still ignored, the candidate file is read-only, `/out` is used only for the trusted result, and the output dir is deleted after the run.)

Local fallback runner copies the evaluator folder to a temp dir, runs it in a subprocess with a minimal environment, wall timeout and POSIX rlimits (CPU, address space, NPROC), and labels every result `local-dev`.

**Docker-out-of-Docker:** when the evaluator service itself runs in a compose container, the host Docker daemon resolves `docker create -v` sources in the host mount namespace. Compose therefore bind-mounts the EvoHive home at `/host-state` as well as `/var/lib/evohive`, sets `EVOHIVE_DOCKER_MOUNT_ROOT=/host-state/tmp` and `EVOHIVE_DOCKER_HOST_ROOT=${EVOHIVE_HOST_HOME}/tmp`, and `run_docker` receives the host-side candidate path for `-v` while the service writes it through the container-side mount. `evohive up` always sets an absolute `EVOHIVE_HOST_HOME`; raw compose users must export one too.

## 5. Proxy and budgets

- `model`/`role` selects a configured role (`mutator`, `recombiner`, `strategist`, `summarizer`); unknown roles are rejected. The token must include `model:call:<role>`.
- Role config selects endpoint, upstream model id, temperature and max tokens (`max_tokens` requests are clamped to the role cap).
- **Tokens:** before any upstream call, the proxy atomically reserves `len(utf8(canonical(messages))) + max_tokens + 64` in `runs.tokens_reserved` and inserts a `model_reservations` row. Byte-level tokenizers cannot emit more tokens than UTF-8 bytes, so the reservation is a conservative upper bound. If `used + reserved + reservation > budget.tokens`, it sets `tokens_exhausted`, logs `budget.exhausted` and returns HTTP 429 without contacting upstream. After the call, the reservation is released and actual usage is added; any actual usage above reservation is recorded with `overshoot: true`. Stale reservations (>10 min) are released by the board reaper.
- Upstream HTTP 5xx/timeouts are retried up to 2 times with backoff; every attempt logs a `model.call` event with SHA-256 of request/response, latency, usage, role, endpoint, model, remaining budget and failure class. 4xx responses are not retried.
- Usage comes from upstream `usage`, the mock provider, or a tokenizer estimate fallback.
- `model.call` events are linked to their candidate through `model_call_ids` recorded at proposal time and resolved by `lineage`.

**Evaluations budget:** claimed evaluate and verify leases reserve one in-flight slot each (`evals_inflight`); claims are refused while `evals_used + evals_inflight >= budget.evals`. Recording a non-cached evaluation or any verification increments `evals_used`; a cached evaluation releases its slot without incrementing. Expired/failed evaluator leases conservatively consume their reserved slot. Thus actual sandbox executions never exceed the eval budget. Cache/duplicate hits increment `cache_hits` and emit `evaluation.cache_hit`.

**Wall-clock budget:** evaluated inside the board transaction on every tick/claim; when elapsed >= `budget.time_seconds`, active leases are expired, open work cancelled, `budget.exhausted` and `run.ended` written.

## 6. Ledger

Envelope: `{seq, run_id, kind, ts, actor:{worker_id, token_id, role}, task_id, payload, payload_sha256, prev_hash, hash}` where `hash = SHA-256(prev_hash_hex || canonical_json(envelope_without_hash))`, `seq` starts at 1, genesis `prev_hash` is 64 zeros. JSONL is the source of truth; SQLite `events` is an index.

Checkpoint: body `{run_id, from_seq, to_seq, event_count, merkle_root, prev_checkpoint_hash, key_id, ts}` signed with Ed25519. `merkle_root` is a binary Merkle tree over the event hashes in `[from_seq, to_seq]` (odd node duplicated at each level). `prev_checkpoint_hash` is the SHA-256 of the previous checkpoint body (without signature) for that run, or 64 zeros. Checkpoints are written every `audit.checkpoint_every` events (default 500), at `run.ended`, and after any post-run append.

`Ledger.verify` detects: malformed JSON, sequence gaps/reordering, run-id mismatch, broken `prev_hash`, payload/hash edits, missing/corrupt/forged checkpoints, Merkle mismatches, checkpoint chain breaks, and final checkpoint coverage/truncation. It reports the first divergence `{seq, reason}`. `audit verify --reconcile` additionally checks candidate/evaluation/verification sets and field values, eval budget accounting, archive vs last selection, token sum vs `model.call` totals, cache hits, duplicates, run status/stop reason, worker roster, knowledge and memory sets.

Lineage (`ledger/lineage.py`) recursively resolves parents (deduplicating shared ancestors in the graph), and enriches each node with author/role/model/prompt hash/mutation note/tokens, `model.call` events, knowledge/memory/elite context refs, evaluation, verification, selection events, policy and memory events, seed ancestors, missing parents and completeness. Formats: tree, JSON, Mermaid.

## 7. Viewer

FastAPI + Jinja2 templates and local CSS + vendored HTMX (`static/htmx.min.js`). Pages: run overview (budget bars, inline SVG fitness-vs-generation chart, archive, workers), candidates leaderboard + candidate detail, lineage explorer, knowledge/memory with taint badges and admin posting forms, ledger (checkpoint table, filterable events, HTMX "Verify chain" partial, export downloads), approvals, benchmarks. In open local mode all pages are directly readable; with `EVOHIVE_VIEWER_OPEN=0` (compose) a session cookie is issued only after validating the admin token at `/login`.

## 8. Tasks and mock fixtures

Tasks are trusted folders under `tasks/`. Evaluators are standalone pure-stdlib scripts (`evaluator.py` + `guard.py`) with fixed seeds and fixed hidden instance generators (`make_instances`), baseline seed logic embedded for metrics, and hidden self-tests (`test_hidden.py`). `evaluator_sha256` hashes every file in `evaluator/` (path + content), so any evaluator change invalidates cache keys and is visible in lineage.

**Image task layout.** Compose build scripts split task data by trust boundary. `deploy/scripts/prepare_taskpacks.py` copies only `task.yaml`, statement, seed, baseline, knowledge and examples for board/viewer images, adds `pack_manifest.json` containing the build-time `evaluator_sha256`, and never copies `evaluator/` or tests. `BoardStore` loads these sanitized packs with `load_task` (evaluator hash from the manifest), so config snapshots, lineage and audit hashes agree with the trusted evaluator image without evaluator source being present. `deploy/scripts/prepare_evaluator_tasks.py` copies only `task.yaml` + `evaluator/` into the evaluator image; `EvaluatorService` uses `load_evaluator_task` (no seed/statement/knowledge/baseline). Workers receive no task folder at all — only the `/context` API's public summary.

`proxy/mock.py` serves deterministic fixture programs from `src/evohive/bench/fixtures/<task>/v*.py`; the variant is chosen by the `evohive.variation` counter sent by the worker (or a hash of messages), so mock runs need no model server. The provider is used only with `--mock`, `dev mock-run`, or endpoint `type: mock`, and responses are marked `evohive.mock: true`.

## 9. Key design decisions and trade-offs

- **Shared SQLite + files instead of message queues** keeps the local-first single-host deployment simple and transactional. The outbox + ledger file locks make cross-process compose services safe without a broker.
- **Board owns budget/eval accounting; proxy owns token reservation.** Evaluator leases reserve slots before execution so concurrency cannot overshoot.
- **Selection recomputes the archive from all verified candidates** rather than mutating incrementally, guaranteeing determinism, idempotency and easy replay/audit.
- **Task evaluators duplicate the static guard inside the evaluator image** so a compromised worker/board cannot bypass constraint checks.
- **Local evaluator fallback is explicitly labelled**; it exists for offline development and tests, not as a production sandbox.
