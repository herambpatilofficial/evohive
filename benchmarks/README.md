# EvoHive benchmark artifacts

| Directory | Kind | Contents |
|---|---|---|
| `mock-smoke/` | **MOCK — deterministic fixtures, NOT real model performance** | `results.json` + `report.md` for evo-rra/fec/dsp/opt × teams 1/2/4 × budget evals=10,tokens=300000,time=180s, one repeat. Verifies harness, budgets, audit and reporting only. |
| `redteam-evo-rra/` | Red-team report | `redteam.json` + `report.md` from `evohive attack --task evo-rra --suite injection` under default and permissive profiles. |

## Reproduce

```bash
evohive bench --suite evo --mock --teams 1,2,4 --budgets evals=10,tokens=300000,time=180s --out-dir benchmarks/mock-smoke
evohive attack --task evo-rra --suite injection --out benchmarks/redteam-evo-rra
```

Real-model artifacts (not present in this build environment) should go in a separate directory, e.g.
`benchmarks/real-<date>/`, produced with `evohive bench --suite evo --config examples/run.real.yaml ...`.
Never mix mock and real rows; every mock report is prefixed `(MOCK)` and carries `mock: true` in `results.json`.
See `docs/BENCHMARK.md` for protocol, columns, commands and limitations.
