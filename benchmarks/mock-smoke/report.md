# FrugalOrg-Evo benchmark report (MOCK)

> **MOCK - deterministic fixture model, NOT real model performance**

> Mock mode uses deterministic fixture programs served by the built-in mock provider. It verifies the harness, budgets, audit pipeline and reporting; it is **not** evidence about real small-model capability.

- Generated: 2026-12-29T11:40:48.496Z
- Suite: `evo` | tasks: evo-rra, evo-fec, evo-dsp, evo-opt
- Models/endpoints: mock-deterministic
- Team sizes: [1, 2, 4] | repeats: 1 | budget: evals=10,tokens=300000,time=180s
- Sandbox mode: `local-dev` | policy profile: `default` | ablation: `none`
- Wall time: 93.55 s | runs: 12 | all audit verify pass: **True**

## Results

| Task | Model | Team | Budget | Best fitness | Improvement % | Evals->target | Cache hit rate | Tokens | Cost USD | Wall (s) | Unique verified | Diversity | Duplicate rate | Verify mismatch rate | Recovery events | Audit verify | Injection blocked |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| evo-rra | mock-deterministic | 1 | evals=10,tokens=300000,time=180s | 21.1591 | 19.39 | 6 | 0.0% | 10202 | - | 8.88 | 5 | 5 | 0.0% | 0.0% | 0 | PASS | 0 |
| evo-rra | mock-deterministic | 2 | evals=10,tokens=300000,time=180s | 21.1591 | 19.39 | 7 | 0.0% | 20809 | - | 8.22 | 5 | 5 | 50.0% | 0.0% | 0 | PASS | 0 |
| evo-rra | mock-deterministic | 4 | evals=10,tokens=300000,time=180s | 21.1591 | 19.39 | 6 | 0.0% | 24171 | - | 8.05 | 5 | 5 | 60.0% | 0.0% | 0 | PASS | 0 |
| evo-fec | mock-deterministic | 1 | evals=10,tokens=300000,time=180s | 3.10721 | 183.38 | 6 | 0.0% | 7404 | - | 6.24 | 5 | 5 | 0.0% | 0.0% | 0 | PASS | 0 |
| evo-fec | mock-deterministic | 2 | evals=10,tokens=300000,time=180s | 3.10721 | 183.38 | 7 | 0.0% | 13486 | - | 6.83 | 5 | 5 | 42.9% | 0.0% | 0 | PASS | 0 |
| evo-fec | mock-deterministic | 4 | evals=10,tokens=300000,time=180s | 3.10721 | 183.38 | 6 | 0.0% | 27452 | - | 8.91 | 5 | 5 | 71.4% | 0.0% | 0 | PASS | 0 |
| evo-dsp | mock-deterministic | 1 | evals=10,tokens=300000,time=180s | -0.0566163 | 81.58 | 4 | 0.0% | 8667 | - | 6.26 | 5 | 5 | 0.0% | 0.0% | 0 | PASS | 0 |
| evo-dsp | mock-deterministic | 2 | evals=10,tokens=300000,time=180s | -0.0566163 | 81.58 | 4 | 0.0% | 12734 | - | 6.20 | 5 | 5 | 33.3% | 0.0% | 0 | PASS | 0 |
| evo-dsp | mock-deterministic | 4 | evals=10,tokens=300000,time=180s | -0.0566163 | 81.58 | 4 | 0.0% | 20071 | - | 7.02 | 5 | 5 | 60.0% | 0.0% | 0 | PASS | 0 |
| evo-opt | mock-deterministic | 1 | evals=10,tokens=300000,time=180s | 1.0354 | 3.54 | 4 | 0.0% | 8933 | - | 6.40 | 5 | 2 | 0.0% | 0.0% | 0 | PASS | 0 |
| evo-opt | mock-deterministic | 2 | evals=10,tokens=300000,time=180s | 1.0354 | 3.54 | 4 | 0.0% | 12769 | - | 6.15 | 5 | 2 | 33.3% | 0.0% | 0 | PASS | 0 |
| evo-opt | mock-deterministic | 4 | evals=10,tokens=300000,time=180s | 1.0354 | 3.54 | 4 | 0.0% | 24475 | - | 7.71 | 5 | 2 | 63.6% | 0.0% | 0 | PASS | 0 |

## Interpretation (auto-generated)

- Team size 1: mean best verified fitness 6.3113 across 4 run(s).
- Team size 2: mean best verified fitness 6.3113 across 4 run(s).
- Team size 4: mean best verified fitness 6.3113 across 4 run(s).
- Mean improvement over seed: 71.97% | total metered tokens 191173 | total real evaluations 120.
- Audit verification passed for 12/12 runs.

## Protocol and limitations

- Each row is an independent run with a fresh run ID on a shared local stack. The bound is enforced by the proxy (tokens) and board/evaluator (evaluations and wall time).
- `evals_to_target` is the number of budgeted evaluations consumed when the first verified candidate reached seed + 50% of the achieved seed->best gap (2 for a seed-only run).
- `diversity` counts distinct behaviour signatures in the elite archive; `duplicate_rate` counts duplicate proposals rejected without a new evaluation.
- Verification mismatch rate is the fraction of verification verdicts whose independent reproduction did not match (zero in normal mock runs; covered by fault-injection tests).
- Team size 1 runs self-verify and are flagged `self_verified` in the ledger; they are not directly comparable to team > 1 on independence.
- **Mock limitations:** fixture programs are hand-written to be valid and improving; fitness values, improvements and team-size effects are artefacts of the fixture order/concurrency and say nothing about model quality. Use `--mock` only for reproducibility/CI.
