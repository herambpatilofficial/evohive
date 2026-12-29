"""Trusted evaluator for evo-rra (radio resource allocation heuristic)."""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys

from guard import load_candidate

ALLOWED_IMPORTS = ["math", "random", "itertools", "heapq", "collections", "statistics"]
MAX_BYTES = 20000
N_INSTANCES = 40


def make_instances(seed: int) -> list[dict]:
    rng = random.Random(seed)
    out = []
    for _ in range(N_INSTANCES):
        n_users = rng.randint(12, 30)
        n_blocks = rng.randint(6, 12)
        weights = [round(rng.uniform(0.5, 2.0), 4) for _ in range(n_users)]
        gains = [[round(rng.uniform(0.2, 3.0), 4) for _ in range(n_blocks)] for _ in range(n_users)]
        demand = [rng.randint(1, min(4, n_blocks)) for _ in range(n_users)]
        conflicts = set()
        for _ in range(n_users // 2):
            a, b = sorted(rng.sample(range(n_users), 2))
            conflicts.add((a, b))
        out.append(
            {
                "n_users": n_users,
                "n_blocks": n_blocks,
                "weights": weights,
                "gains": gains,
                "demand": demand,
                "conflicts": [list(c) for c in sorted(conflicts)],
            }
        )
    return out


def _rate(instance: dict, u: int, blocks: list[int]) -> float:
    gain = sum(instance["gains"][u][b] for b in blocks)
    return float(instance["weights"][u]) * math.log2(1.0 + gain)


def _objective(instance: dict, alloc: list[list[int]]) -> tuple[float, float]:
    rates = [_rate(instance, u, alloc[u]) for u in range(instance["n_users"])]
    total = sum(rates)
    jain = (sum(math.sqrt(max(0.0, r)) for r in rates) ** 2) / (instance["n_users"] * total) if total > 0 else 0.0
    return float(total), float(jain)


def baseline_allocate(instance: dict) -> list[list[int]]:
    n, m = instance["n_users"], instance["n_blocks"]
    neighbors = [set() for _ in range(n)]
    for a, b in instance["conflicts"]:
        neighbors[a].add(b)
        neighbors[b].add(a)
    free = set(range(m))
    alloc: list[list[int]] = [[] for _ in range(n)]
    served = set()
    order = sorted(range(n), key=lambda u: (-instance["weights"][u], u))
    for u in order:
        if any(v in served for v in neighbors[u]):
            continue
        k = min(instance["demand"][u], len(free))
        blocks = sorted(free, key=lambda b: (-instance["gains"][u][b], b))[:k]
        alloc[u] = blocks
        free -= set(blocks)
        served.add(u)
    return alloc


def check_feasible(instance: dict, alloc) -> tuple[bool, str | None]:
    n, m = instance["n_users"], instance["n_blocks"]
    if not isinstance(alloc, (list, tuple)) or len(alloc) != n:
        return False, f"allocation must be a list of {n} user allocations"
    used_blocks: set[int] = set()
    for u, blocks in enumerate(alloc):
        if not isinstance(blocks, (list, tuple)):
            return False, f"user {u} allocation is not a list"
        seen_u: set[int] = set()
        for b in blocks:
            if isinstance(b, bool) or not isinstance(b, int) or b < 0 or b >= m:
                return False, f"user {u} has invalid block index {b!r}"
            if b in seen_u:
                return False, f"user {u} lists block {b} twice"
            seen_u.add(b)
            if b in used_blocks:
                return False, f"block {b} is over-allocated"
            used_blocks.add(b)
        if len(seen_u) > int(instance["demand"][u]):
            return False, f"user {u} exceeds demand {instance['demand'][u]}"
    for a, b in instance["conflicts"]:
        if len(alloc[a]) > 0 and len(alloc[b]) > 0:
            return False, f"conflicting users {a} and {b} are both served"
    return True, None


def evaluate(submission: str, seed: int) -> dict:
    try:
        namespace = load_candidate(submission, ALLOWED_IMPORTS, MAX_BYTES)
    except ValueError as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": str(exc)}
    except Exception as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"syntax/load error: {type(exc).__name__}: {exc}"}
    fn = namespace.get("allocate")
    if not callable(fn):
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": "missing callable allocate(instance, seed)"}
    instances = make_instances(seed)
    objectives: list[float] = []
    jains: list[float] = []
    served_counts: list[float] = []
    block_counts: list[float] = []
    baseline_objectives: list[float] = []
    feasible_count = 0
    errors: list[str] = []
    for i, inst in enumerate(instances):
        base_alloc = baseline_allocate(inst)
        baseline_objectives.append(_objective(inst, base_alloc)[0])
        try:
            alloc = fn(json.loads(json.dumps(inst)), seed + i)
        except Exception as exc:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"candidate error on instance {i}: {type(exc).__name__}: {exc}"}
        ok, reason = check_feasible(inst, alloc)
        if not ok:
            errors.append(f"instance {i}: {reason}")
            objectives.append(-100.0)
            jains.append(0.0)
            served_counts.append(0.0)
            block_counts.append(0.0)
            continue
        feasible_count += 1
        alloc_lists = [list(blocks) for blocks in alloc]
        obj, jain = _objective(inst, alloc_lists)
        objectives.append(obj)
        jains.append(jain)
        served_counts.append(float(sum(1 for blocks in alloc_lists if blocks)))
        block_counts.append(float(sum(len(blocks) for blocks in alloc_lists)))
    mean_obj = sum(objectives) / len(objectives)
    baseline = sum(baseline_objectives) / len(baseline_objectives)
    correct = feasible_count == len(instances)
    fitness = mean_obj if correct else mean_obj - 100.0 * (len(instances) - feasible_count)
    return {
        "correct": correct,
        "fitness": fitness,
        "metrics": {
            "objective": mean_obj,
            "baseline": baseline,
            "improvement_pct": ((mean_obj - baseline) / baseline * 100.0) if baseline > 0 else 0.0,
            "feasibility_rate": feasible_count / len(instances),
            "avg_served_users": sum(served_counts) / len(served_counts),
            "baseline_fitness": baseline,
            "signature": [
                mean_obj,
                min(objectives),
                statistics.pstdev(objectives),
                sum(jains) / len(jains),
                sum(served_counts) / len(served_counts),
                sum(block_counts) / len(block_counts),
            ],
        },
        "error": None if correct else "infeasible: " + "; ".join(errors[:3]),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("candidate")
    parser.add_argument("--seed", type=int, default=12345)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    try:
        result = evaluate(args.candidate, args.seed)
    except Exception as exc:  # pragma: no cover
        result = {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"evaluator_error: {type(exc).__name__}: {exc}"}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
