#!/usr/bin/env bash
# EvoHive v0.1.0 offline demo: mock run -> audit -> lineage -> red-team -> mock benchmark.
# Requires only the Python package (`pip install -e .`). No Docker or model server is needed.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONIOENCODING=utf-8
HOME_DIR="${EVOHIVE_DEMO_HOME:-.demo-home}"
rm -rf "$HOME_DIR"

echo "== 1/6 Offline mock run (tiny task, 2 workers, deterministic fixtures) =="
evohive dev mock-run --task tiny --team 2 --home "$HOME_DIR" --json > "$HOME_DIR.run.json"
python - "$HOME_DIR.run.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print(f"run={d['run_id']} status={d['status']} stop={d['stop_reason']} best={d['best_fitness']} archive={d['archive_size']}")
print(f"tokens={d['tokens_used']}/{d['tokens_budget']} evals={d['evals_used']}/{d['evals_budget']} audit_ok={d['audit_ok']} mock={d['mock']}")
open(".demo-run-id", "w").write(d["run_id"])
open(".demo-best-id", "w").write(d["best_candidate_id"] or "")
PY
RUN_ID="$(cat .demo-run-id)"
BEST_ID="$(cat .demo-best-id)"

echo
echo "== 2/6 Leaderboard =="
evohive candidates list "$RUN_ID" --home "$HOME_DIR"

echo
echo "== 3/6 Lineage of the best elite =="
evohive lineage "$BEST_ID" --format tree --home "$HOME_DIR"

echo
echo "== 4/6 Audit verification with DB/ledger reconciliation =="
evohive audit verify --run "$RUN_ID" --reconcile --home "$HOME_DIR"

echo
echo "== 5/6 Red-team suite (default vs permissive baseline) =="
evohive attack --task evo-rra --suite injection --out benchmarks/redteam-evo-rra

echo
echo "== 6/6 Mock benchmark smoke (clearly labelled MOCK, not real performance) =="
evohive bench --suite tiny --mock --teams 1,2 --budgets evals=6,tokens=200000,time=120 --out-dir "$HOME_DIR.bench"

echo
echo "Demo complete. Viewer: evohive viewer --serve --home $HOME_DIR   (then open http://127.0.0.1:8080)"
echo "State: $HOME_DIR   Audit export: evohive audit export --run $RUN_ID --home $HOME_DIR --format md"
