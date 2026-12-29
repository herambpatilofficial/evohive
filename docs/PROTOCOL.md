# EvoHive Protocol

This document specifies the cooperative evolutionary protocol, worker loop, work-item/lease state machines, HTTP API and configuration formats implemented by EvoHive v0.1.0.

## 1. Entities

| Entity | Meaning |
|---|---|
| Run (`r-<8hex>`) | One execution of one task: immutable config snapshot + workers + board state + ledger + archive. |
| Candidate (`c-<8hex>`) | Immutable program blob (`program_sha256`) + normalized AST hash + parents + generation + author/model/prompt/context refs + status. |
| Work item (`w-<8hex>`) | Claimable unit: `evaluate(candidate)`, `verify(candidate)`, `select(candidate)`. Unique per `(run_id, kind, target_id)`. |
| Lease (`l-<12hex>`) | Time-limited exclusive claim on a work item with `worker_id`, `fencing_seq`, `expires_at`, status `active → completed/released/failed/expired`. |
| Evaluation (`e-<8hex>`) | Trusted evaluator result for a candidate: `correct`, `fitness`, `metrics`, `error`, evaluator hash, seed, duration, `eval_key`, cache flag, evaluator worker, logs hash. |
| Verification (`v-<8hex>`) | Independent fresh-sandbox reproduction by a different worker with nonce, verdict pass/fail, mismatch reason, `self_verified` flag. |
| Archive | Current elite pool: up to `elite_size` distinct elites + up to `novelty_slots` novelty representatives. |
| Attempt memory / knowledge | Searchable notes with taint (`trusted`/`untrusted`), author, failure class, and optional candidate link. |
| Budget | Token, eval and wall-time limits tracked on the run and enforced at proxy/board. |

Candidate status transitions:

```text
seed/proposed ──evaluate ok──▶ evaluated ──verify pass──▶ verified ──select──▶ elite | archived
     │                              │                         │
     └─duplicate (no row created)   └─evaluate fail───────────┴─verify fail──▶ rejected
                                    (honest incorrect, constraint violation, evaluator error/timeout, lease retries exhausted)
```

A verified candidate can later leave the archive when selection recomputes it (`archived`). Only candidates with a passing verification are inputs to selection.

## 2. Leaderless worker loop

Every worker runs the same code with a **role prompt** (`mutator`, `verifier`, `recombiner`, `strategist`, `archivist`); roles are behaviours, not fixed assignments. Team composition cycles `mutator`, `verifier`, `recombiner`, `strategist`; all workers may propose when no work is claimable and may claim any work item permitted by the board.

```text
register worker → loop:
  state = GET /runs/{id}/state                 (reaps leases, checks stop conditions)
  if state.status != running or budget exhausted → retire
  for kind in role priorities:
      select, [verify], evaluate, [verify]     (verifier: select, verify, evaluate; others: select, evaluate, verify)
      lease = POST /runs/{id}/work/claim {kind}
      if lease: execute(lease); continue loop
  if may_propose(state):                       (evals_remaining >= 2, tokens remaining, active proposals < max, not tokens_exhausted)
      propose mutation/recombination; continue loop
  heartbeat worker (sampled) and sleep poll_s
```

Per-lease execution:

- Keepalive thread sends `POST /work/{lease_id}/heartbeat {fencing_seq}` every `worker.heartbeat_s` (default 15 s, lease TTL 90 s).
- **evaluate:** fetch candidate detail → `POST evaluator /eval {purpose:"evaluate", candidate_sha256, task, nonce}` → `POST /runs/{id}/candidates/{c}/evaluation {lease_id, fencing_seq, evaluation, evaluation_meta, eval_key, cache_hit, sandbox_logs_sha256, sandbox_mode}`. Transport/5xx evaluator failures call `/work/{lease_id}/fail` (retryable).
- **verify:** fetch candidate + recorded evaluation → `POST evaluator /eval {purpose:"verify", new nonce}` (fresh sandbox, cache bypassed) → compare `correct` equal, fitness within `max(1e-9, 1e-6 * max(|a|,|b|))`, same metric keys → `POST /runs/{id}/candidates/{c}/verdict {lease_id, fencing_seq, verdict, reproduced_evaluation, eval_key, nonce, checklist_notes}`. The board re-checks independence and the comparison; it never trusts a bare pass.
- **select:** `POST /runs/{id}/candidates/{c}/select {lease_id, fencing_seq}` → board recomputes the archive deterministically.
- On lease conflict (409) the worker logs `lease_rejected` and drops the result.

### Proposal flow (mutator/recombiner/strategist)

1. **Context retrieval (compact):** top `context.elites_shown` archive entries (or seed before any selection), `context.knowledge_shown` knowledge entries, `context.memory_shown` attempt-memory entries (query = task title/id via FTS5/keyword, fallback recent), task statement, allowed imports and byte limit. Elites shown are at least 1; memory/knowledge may be 0 for ablations.
2. **Parent choice:** best elite, plus optionally a second elite for `recombiner` or every other variation. `generation = max(parent generations) + 1`; if no parents are given the board uses the best archive member or seed.
3. **Prompt:** system prompt = versioned `prompts/system.txt` + role prompt; user prompt = task id/title/role/worker/variation, statement, elite metadata/code, compact trusted evaluator feedback (≤ ~1100 chars, no signature noise), trusted knowledge, untrusted context block, output requirements. Untrusted entries (elite code, worker knowledge/memory, untrusted errors) are wrapped as `<<<UNTRUSTED_DATA id=... source=...>>> ... UNTRUSTED_DATA>>>` and the system prompt forbids following instructions inside. Prompt SHA-256 = `sha256(canonical_json({messages, prompt_version}))`.
4. **Model call:** `POST proxy /v1/chat/completions {role, model:role, messages, evohive:{task, variation}}`. The proxy routes by role, reserves tokens, calls the upstream or deterministic mock, logs `model.call`, and returns `evohive.call_id`.
5. **Parse/validate:** extract the first fenced code block; check syntax/size. Invalid output → `policy.decision deny` (`invalid_program`) + untrusted memory note, no candidate.
6. **Taint policy gate (default profile):** if untrusted context was included and the code violates allowed imports/forbidden APIs, log `policy.decision deny` (`injection_blocked`), add memory note, do not propose.
7. **Submit:** `POST /runs/{id}/candidates {program_code, parent_ids, mutation_note, role, model, prompt_sha256, model_call_ids, tokens_spent, context_refs, taint_sources}`.
   - Board stores blob in CAS, computes normalized AST hash, rejects syntax/size errors (422).
   - Duplicate `(run_id, normalized_ast_sha)` → `duplicate_rejected` + `memory.posted` + `evaluation.cache_hit` (`source: normalized_program_duplicate`, no new eval) and returns the existing candidate id; no new work item, no eval budget consumption.
   - Per-worker active proposals (`proposed`/`evaluated`/`verified`) are limited to `worker.max_active_proposals` (default 2) → 429.
   - New candidate → `candidate.proposed` + `policy.decision allow` + one `evaluate` work item; reset duplicate streak.
8. Workers back off after duplicates (`0.15s * streak`, capped 1.5s).

## 3. Board operations

### 3.1 Claims, fencing, expiry

`POST /runs/{id}/work/claim {kind}` executes inside one `BEGIN IMMEDIATE` transaction: reap expired leases → finish if needed → choose eligible open work item → increment attempts → insert lease with globally monotonic `fencing_seq` → mark item `leased` → reserve eval slot if evaluate/verify → emit `work.claimed` (and `lease.reclaimed` when attempts > 0).

Eligibility:
- `evaluate`: any open item, only if `evals_used + evals_inflight < budget.evals`.
- `verify` (team > 1): open item whose recorded evaluation was performed by a **different** worker (`e.eval_worker_id != worker_id`). Team 1 may self-verify.
- `select`: any open item. (`mutate` leases are advisory and not implemented as separate work items; proposals are direct and rate-limited.)

Reaper: leases with `expires_at <= now` become `expired`, `lease.expired` is logged, their work item returns to `open` (or fails after 3 attempts with candidate rejection + memory), and evaluate/verify slots conservatively count as used. Every heartbeat/renew/completion/fail/release validates `lease_id`, active status, worker identity, `fencing_seq` and expiry. Any mismatch returns HTTP 409, logs `lease.rejected`, and cannot change state. A stale worker presenting an old lease or old fencing sequence is rejected even if the work item has been reclaimed by someone else.

### 3.2 Evaluation accounting

- Claim reserves a slot (`evals_inflight++`).
- Successful record: slot released; if `cache_hit=false`, `evals_used++`; if `cache_hit=true`, `cache_hits++` and `evaluation.cache_hit` is appended.
- Failed/expired evaluator lease: slot released and counted as used (conservative: sandbox may have run).
- Verification always counts as a fresh sandbox execution.
- The board refuses evaluate/verify claims when `evals_used + evals_inflight >= budget.evals`; evaluation budget therefore never overshoots. Cached evaluations are free but still require a claim slot until recorded.

### 3.3 Recording evaluations and verdicts

`POST /runs/{id}/candidates/{c}/evaluation` validates the evaluate lease/fencing and evaluation fields (`correct` bool, finite fitness, dict metrics, optional error string). Idempotent duplicate submissions with the old lease are rejected 409. On success:
- evaluation row stored, lease/work completed, `evaluation.recorded` appended, optionally `evaluation.cache_hit`.
- constraint violations append `policy.decision deny candidate.execute`.
- If `correct=true`, `error=null`, finite fitness: candidate `evaluated`, a `verify` work item is created.
- Otherwise: candidate `rejected`; failure class maps `constraint_violation → policy_denied`, timeout → `evaluator_timeout`, evaluator errors → `evaluator_error`, other invalid → `invalid_program`; an untrusted memory entry is posted.

`POST /runs/{id}/candidates/{c}/verdict` validates the verify lease and recomputes the comparison itself:
- Team > 1 requires `verifier_worker_id != eval_worker_id`; otherwise 403 `verifier_not_independent` + `policy.decision deny`. Team 1 self-verification is allowed and stored with `self_verified=true`.
- Final verdict is `pass` only if the worker reported `pass` and `_compare_evaluations` agrees on `correct`, fitness tolerance and metric keys; otherwise `fail` with `verification_mismatch` (or verifier-reported fail).
- Pass → candidate `verified` + `select` work item. Fail → candidate `rejected`, failure memory note, `failure_class: verification_mismatch`.
- `verification.verdict` records verifier, evaluation worker, self_verified, verdict, match, mismatch reason, reproduced result, nonce, checklist notes, eval key, evals_used_after.

`POST /runs/{id}/candidates/{c}/select` validates the select lease, recomputes the archive from all verified-pass candidates (see ARCHITECTURE §3), updates candidate statuses and `archive`, logs `selection.made` with before/after archive, scores, policy + hash, best-fitness delta and `gens_without_improvement`, and completes the work item. Re-requesting selection for an already-completed candidate is a no-op because no second select work item exists.

### 3.4 Idempotency and retries

| Operation | Idempotency mechanism |
|---|---|
| Candidate proposal | Unique `(run_id, normalized_ast_sha)`; duplicate returns existing candidate id and logs events, no eval. |
| Evaluation | Deterministic `eval_key` cache; one canonical evaluation row per candidate; late duplicate lease writes rejected. |
| Work items | Unique `(run_id, kind, target_id)`; `/fail` reopens the same row up to 3 attempts total. |
| Selection | One select work item per candidate; archive recomputation deterministic. |
| Evaluator transport failure | `/work/{lease_id}/fail` retryable → work reopened with attempt+1 (initial + 2 retries). After 3 failed attempts, work fails, candidate rejected, memory note posted. |
| Proxy upstream failure | 5xx/timeout retried up to 2 extra attempts with 0.25s*attempt backoff; every attempt logged as `model.call`; 4xx not retried. |
| Outbox | Events remain in `outbox` until appended; flush is idempotent by outbox id marking. |

### 3.5 Stop conditions

Checked under the board write lock in every tick/claim/record/stop:
1. Manual stop (`run.stop`): `run.stopped`, expire active leases, cancel open work, `run.ended(reason=manual)`.
2. Wall-clock (`elapsed >= budget.time_seconds`): `budget.exhausted(resource=time)`, expire active leases, `run.ended(reason=time_budget)`.
3. Evaluations (`evals_used >= budget.evals`, no active leases, no open select work): `budget.exhausted(resource=evals)`, cancel remaining open work, `run.ended(reason=evals_budget)`.
4. Tokens (`tokens_exhausted` or `tokens_used >= budget.tokens`, no active leases): `budget.exhausted(resource=tokens)`, `run.ended(reason=tokens_budget)`.
5. No open/active work: if remaining evals < 2 → `evals_budget`; else if `gens_without_improvement >= patience` → `patience`; else if `duplicate_streak >= max(4, patience)` → `no_new_candidates`.
6. `run.ended` always triggers a final signed checkpoint; any post-run append also triggers a checkpoint.

## 4. HTTP API

All JSON; `Authorization: Bearer <token>`. Errors: `{"error": {"type": ..., "message": ...}}` with 400/401/403/404/409/422/429/500.

### Board (`:8081`)

| Method & path | Scope | Behaviour |
|---|---|---|
| `GET /health` | none | liveness + run count |
| `POST /runs` | admin | `{task, config}` → create run, snapshot, seed candidate + evaluate work |
| `GET /runs` | admin | list runs |
| `GET /runs/{id}/state` | `board:state` (own run) | status, budget views, generation, archive summary, open work counts, my leases, active proposals, workers |
| `GET /runs/{id}/context` | `board:state` | public task summary/statement/allowed imports/limits/baseline (never evaluator) |
| `GET /runs/{id}/archive` | `board:state` | elite/novelty entries with code + metrics |
| `GET /runs/{id}/budget` | `board:state` | budget view |
| `GET /runs/{id}/candidates`, `GET /runs/{id}/candidates/{cid}` | `board:state` | leaderboard / candidate detail |
| `GET /candidates/{cid}` | admin | global candidate detail |
| `POST /runs/{id}/stop` | admin | graceful manual stop |
| `POST /runs/{id}/workers/register`, `/workers/{wid}/heartbeat`, `/workers/{wid}/retire` | `board:heartbeat` | worker lifecycle (`worker.started/heartbeat/retired/failed`) |
| `POST /runs/{id}/work/claim` | `board:claim` | `{kind}` → lease or 204 |
| `POST /work/{lease_id}/heartbeat`, `/complete`, `/release`, `/fail` | `board:heartbeat` | lease ops with `fencing_seq` |
| `POST /runs/{id}/candidates` | `board:candidate:propose` | propose candidate (worker id from token) |
| `POST /runs/{id}/candidates/{cid}/evaluation` | `board:evaluation:post` | record evaluate-lease result |
| `POST /runs/{id}/candidates/{cid}/verdict` | `board:verdict:post` | record verify-lease verdict |
| `POST /runs/{id}/candidates/{cid}/select` | `board:select` | deterministic selection with select lease |
| `GET/POST /runs/{id}/knowledge` (`?q=`) | `board:knowledge:read/write` | list/search/post; worker posts forced untrusted, admin defaults trusted |
| `GET/POST /runs/{id}/memory` (`?q=`) | `board:memory:read/write` | list/search/post attempt memory; worker posts untrusted |
| `POST /runs/{id}/policy/decision` | `board:state` | worker logs policy allow/deny/ask decisions |
| `POST/GET /runs/{id}/approvals`, `POST /runs/{id}/approvals/{aid}/grant|deny`, `GET /approvals` | `board:state` / admin | ask-action approvals; granting `extend_budget` extends limits, clears exhaustion and resumes budget-stopped runs |
| `GET /runs/{id}/notices?after_seq=` | `board:state` | SSE stream of ledger events (optional `?token=` for EventSource) |

### Identity (`:8082`)

| Path | Auth | Behaviour |
|---|---|---|
| `POST /tokens {run_id, worker_id, role, scopes, ttl_s}` | admin | issue Ed25519 token |
| `POST /verify {token, required_scope?, run_id?}` | none (signature-verified) | `{ok, claims}` or `{ok:false, status, reason}` |
| `POST /revoke {token_id? , token?}` | admin | add `jti` to revocation table, log `token.revoked` |

### Proxy (`:8083`)

| Path | Auth | Behaviour |
|---|---|---|
| `POST /v1/chat/completions` | worker token with `model:call:<role>` | OpenAI chat subset → upstream/mock; returns OpenAI JSON + `evohive` metadata; 429 budget, 400 unknown role, 403 scope, 502 upstream/model error |
| `GET /v1/models` | any valid token | configured roles for the token's run |

### Evaluator (`:8084`)

| Path | Auth | Behaviour |
|---|---|---|
| `POST /eval {run_id, candidate_sha256, task, nonce, purpose:evaluate|verify}` | `eval:run`, run-bound | run trusted evaluator/sandbox; returns `{evaluation, eval_key, evaluator_sha256, seed, sandbox_logs_sha256, sandbox_mode, cache_hit, cache_written, nonce, purpose}` |
| `GET /eval/cache/{eval_key}` | `eval:run`/admin | cached evaluation record |

No endpoint exposes evaluator source or hidden tests.

### Workspace (`:8085`)

`POST /blobs {content, encoding}` (`workspace:blob:write`) → `{sha256, size}`; `GET /blobs/{sha256}` (`workspace:blob:read`) → raw text.

### Ledger

Library + CLI (`evohive audit verify/export`, `evohive lineage`); there is no separate required ledger HTTP service. Events are read by the viewer and CLI from `<home>/ledger/<run_id>.jsonl` and the SQLite index.

## 5. Configuration (`run.yaml`)

See `examples/run.example.yaml`. Defaults and roles:

```yaml
run: {task: evo-rra, team: 4, stop: {patience_generations: 8}}
models:
  endpoints:
    local: {base_url: http://127.0.0.1:11434/v1, api_key_env: LOCAL_LLM_KEY, model: qwen3:8b, type: openai}
  roles:
    mutator:    {endpoint: local, model: qwen3:8b, temperature: 0.9, max_tokens: 1400}
    recombiner: {endpoint: local, model: qwen3:8b, temperature: 0.7, max_tokens: 1400}
    strategist: {endpoint: local, model: qwen3:8b, temperature: 0.4, max_tokens: 600}
    summarizer: {endpoint: local, model: qwen3:4b, temperature: 0.2, max_tokens: 400}
budget: {tokens: 300000, evals: 60, time_seconds: 3600}
archive: {elite_size: 6, novelty_slots: 2, novelty_threshold: 0.15}
context: {elites_shown: 2, knowledge_shown: 2, memory_shown: 2, reflection_interval: 3}
security:
  policy_profile: default
  sandbox: {eval_timeout_s: 20, mem_mb: 512, cpus: 1.0, network: none}
audit: {checkpoint_every: 500}
worker: {lease_ttl_s: 90, heartbeat_s: 15, max_active_proposals: 2, poll_s: 0.15}
```

A run snapshots the effective config; `config_sha256` is recorded in `run.created`/`config.snapshot`. Task `defaults` (e.g. `tasks/tiny/task.yaml`) are merged first, then `--config`, then CLI overrides (`--team`, `--model`, `--budget`). `--model role=endpoint:model,...` maps roles to endpoints defined under `models.endpoints` (or `EVOHIVE_ENDPOINT_<NAME>` URLs); `--budget tokens=..,evals=..,time=..`.

Role → model mapping: worker roles cycle `mutator`, `verifier`, `recombiner`, `strategist`; model role for mutator=mutator, recombiner=recombiner, strategist=strategist, verifier/archivist=mutator. Token scopes include only that model role.

## 6. Task contract

`task.yaml` fields: `name`, `title`, `version`, `entrypoint`, `language`, `allowed_imports`, `limits.max_program_bytes`, `evaluator` (`image`, `runtime_timeout_s`, `cpu`, `memory_mb`, `network`, `seed`, `interface`, `result_schema`), `knowledge` list, `evaluation_budget_default`, optional `defaults`.

Trusted evaluator requirements:

1. Runs in a fresh sandbox container (`--network none`, non-root, read-only root + writable `/tmp`, CPU/mem/PID limits, wall timeout; candidate file mounted read-only; a dedicated empty per-evaluation directory mounted at `/out` for the trusted result file `--out /out/eval_result.json`; no docker socket or other host mounts).
2. Validates syntax, size, allowed imports and forbidden constructs via AST **before** importing; returns `constraint_violation: ...` on violations.
3. Imports candidate in-process/subprocess with captured stdout/stderr, computes fitness/correctness in trusted code, writes JSON to `--out`; candidate stdout is never trusted.
4. Deterministic for `(program, seed)`: fixed hidden instance generators from `random.Random(seed)`; metrics signature deterministic (no runtime values).
5. Never accessible to workers.

## 7. Ledger event kinds

Lifecycle: `run.created`, `config.snapshot`, `run.stopped`, `run.ended`.
Workers/leases: `worker.started`, `worker.heartbeat` (sampled), `worker.retired`, `worker.failed`, `work.claimed`, `work.completed`, `work.released`, `work.failed`, `lease.expired`, `lease.reclaimed`, `lease.rejected`.
Evolution: `candidate.proposed`, `candidate.rejected` (internal failures), `evaluation.recorded`, `evaluation.cache_hit`, `verification.verdict`, `selection.made`, `duplicate_rejected`.
Context: `knowledge.posted`, `memory.posted`, `approval.requested`, `approval.granted`, `approval.denied`, `policy.decision` (`allow|ask|deny`).
Models/budget: `model.call` (every attempt), `tool.call` (reserved), `budget.updated`, `budget.exhausted`.
Other: `token.revoked` (`_system` ledger).

Failure taxonomy values recorded in payloads: `model_error`, `tool_error`, `invalid_program`, `evaluator_timeout`, `evaluator_error`, `verification_mismatch`, `lease_expired`, `budget_exhausted`, `policy_denied`, `worker_crash`, `injection_blocked`, `duplicate_rejected` (plus specific reasons such as `no_new_candidates`, `candidate_incorrect`, `evaluation_failed` where applicable).
