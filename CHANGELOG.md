# Changelog

All notable changes to EvoHive are documented here. Format follows Keep a Changelog; versions follow SemVer.

## [0.1.0] - 2026-12-29

First P0 build of the cooperative evolutionary coding harness (spec v1.0). Initially offline-validated; post-audit Docker/Compose fixes verified on Docker Desktop 28.5.1. Real-model benchmark (F-03) remains pending external model access.

### Added

- **Board** (FastAPI + SQLite WAL): runs, candidates, evaluations, verifications, work items, leases/fencing, archive, knowledge + FTS5 attempt memory, approvals, budget counters, transactional outbox, SSE notices, deterministic elite+novelty selection policy.
- **Leaderless workers**: identical loop for mutator/verifier/recombiner/strategist roles, lease keepalives, claim priorities, compact context retrieval, versioned prompts, untrusted-data delimiting, duplicate backoff, pre-proposal injection policy gate, budget-aware retirement.
- **Evaluator service**: trusted static AST constraint scan, deterministic evaluation cache, fresh-sandbox verification path, Docker sandbox runner with full security flags, local-dev fallback runner, evaluator folder hashing, evaluator-meta reporting.
- **Proxy**: OpenAI-compatible `/v1/chat/completions`, role→endpoint/model routing, token reservation/hard-stop/reconciliation, upstream retries with per-attempt `model.call` events, deterministic mock provider with fixtures for all five tasks.
- **Identity**: Ed25519 JWT-like capability tokens, scope vocabulary, expiry, revocation, run binding, persistent admin token (0600), denial logging.
- **Ledger**: append-only hash-chained JSONL, Ed25519-signed Merkle checkpoints every N events / at run end / after post-run appends, first-divergence verification, DB/ledger reconciliation, JSON/Markdown audit export, lineage DAG (tree/JSON/Mermaid).
- **Workspace**: content-addressed blob store + API.
- **Viewer**: Jinja2 + vendored HTMX (no external CDNs), run overview with SVG fitness chart and budget bars, candidates leaderboard/detail, lineage explorer, knowledge & attempt memory, ledger verify/filter/export, approvals, benchmarks, optional admin login gate.
- **CLI**: `up/down/status`, `doctor`, `tasks`, `run` (local/docker/resume/status/stop), `dev mock-run`, `candidates`, `lineage`, `knowledge`, `audit verify/export`, `attack`, `bench`, `viewer`, `policy check`, `approvals`, with `--json`.
- **FrugalOrg-Evo tasks**: `tiny`, `evo-rra`, `evo-fec`, `evo-dsp`, `evo-opt`, each with seed, statement, knowledge pack, deterministic pure-stdlib evaluator, hidden self-tests, baseline.json, valid/invalid examples, pinned evaluator Dockerfile and four mock fixture variants.
- **Benchmark runner**: matrix over tasks × models × teams × repeats, budgets, ablations, evals-to-target, best-fitness@budget, cache/duplicate/mismatch/recovery/injection metrics, JSON + Markdown reports, MOCK labelling; committed `benchmarks/mock-smoke/`.
- **Red-team suite** (`evohive attack`): inj-knowledge, reward-hack, scope-escape, token-replay-expired, budget-burn under default and permissive profiles; committed `benchmarks/redteam-evo-rra/`.
- **Deploy**: Compose v2 stack, service/worker/viewer/evaluator Dockerfiles with pinned base image digests, sanitized task pack build scripts, entrypoints.
- **Tests/CI/docs**: 100+ tests (unit/integration/e2e), Docker sandbox test (`EVOHIVE_TEST_DOCKER=1`), GitHub Actions workflow template (`ci/github-actions-ci.yml`; copy to `.github/workflows/ci.yml` with a workflow-scoped token to enable Actions), README, ARCHITECTURE, SECURITY, PROTOCOL, BENCHMARK, examples, demo script, Apache-2.0 license.

### Post-audit fixes (F-01, F-02, F-04; F-03 prepared)

- **F-01 (blocking, fixed):** Docker sandbox results were written to `/tmp` (an ephemeral tmpfs destroyed on container stop), so `docker cp` failed every Docker evaluation. The trusted evaluator now writes `--out /out/eval_result.json` into a dedicated empty per-evaluation directory bind-mounted at `/out`; the runner reads the host file, keeps candidate stdout ignored, and still mounts only the candidate file read-only plus that output dir. Compose passes host-visible paths for Docker-out-of-Docker. Task interfaces, unit tests and docs updated. Verified: `EVOHIVE_TEST_DOCKER=1 pytest tests/integration/test_docker_sandbox.py` passes, and `evohive run --engine docker --task tiny --mock --team 2` completes with `sandbox_mode=docker` and audit/reconcile PASS.
- **F-02 (blocking, fixed):** added `python-multipart>=0.0.9` to `pyproject.toml` so FastAPI `Form(...)` routes work in the rebuilt compose viewer image. Verified: `evohive up` exits 0 with viewer healthy; admin login, all viewer pages, knowledge POST form and HTMX ledger verification work through the compose container.
- **F-04 (fixed):** `evohive up` now polls every service concurrently with per-service independent error reporting instead of one shared sequential deadline that blamed healthy services for the first failure. Regression tests added. Docker CLI text capture now decodes UTF-8 with replacement on Windows.
- **F-03 (prepared, pending external access):** added `examples/run.openrouter.yaml` (two open-weight models ≤14B, USD/1M prices and `OPENROUTER_API_KEY`), bench cost/token-split fields (`prompt_tokens`, `completion_tokens`, `cost_usd`, `pricing_usd_per_million_tokens`), `evohive_commit` in results, Cost USD report/viewer columns, and docs/BENCHMARK OpenRouter commands. No API key or local model endpoint was available in the environment, so real-model results are still not committed and no capability claims are made.
- Docker sandbox test now also runs in CI (workflow sets `EVOHIVE_TEST_DOCKER=1`). Docker images built during verification remain on the local Docker daemon only; they are not repository artifacts.

### Verification notes / known gaps

- Docker sandbox and Compose were verified after the audit on Docker Desktop 28.5.1 (see F-01/F-02/F-04 above); real-model runs were not executed because no model endpoint or API key was available.
- Only mock benchmark artifacts are committed and clearly labelled; no real-model performance is claimed.
- Local evaluator fallback (`local-dev`) is weaker isolation than Docker.
- P1 items not implemented: adaptive team sizing, LoRA role routing, frontier calibration, doc-research/repo-fix suites, air-gapped bundle, LAN/TLS, multi-node workers.
