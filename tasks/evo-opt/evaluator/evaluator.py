"""Trusted evaluator for evo-opt (bin packing heuristic)."""

from __future__ import annotations

import argparse
import json
import random
import sys

from guard import load_candidate

ALLOWED_IMPORTS = ["math", "random", "itertools", "heapq", "collections", "statistics"]
MAX_BYTES = 20000
N_INSTANCES = 24


def make_instances(seed: int) -> list[dict]:
    rng = random.Random(seed)
    out = []
    for idx in range(N_INSTANCES):
        family = "small" if idx % 2 == 0 else "large"
        capacity = rng.choice([50, 60] if family == "small" else [80, 100])
        n_items = rng.randint(18, 45)
        items = [rng.randint(5, int(capacity * 0.6)) for _ in range(n_items)]
        out.append({"family": family, "capacity": capacity, "items": items})
    return out


def baseline_bins(items: list[int], capacity: int) -> list[list[int]]:
    bins: list[list[int]] = []
    loads: list[int] = []
    for idx, weight in enumerate(items):
        placed = False
        for b, load in enumerate(loads):
            if load + weight <= capacity:
                bins[b].append(idx)
                loads[b] += weight
                placed = True
                break
        if not placed:
            bins.append([idx])
            loads.append(weight)
    return bins


def check_solution(items: list[int], capacity: int, bins) -> tuple[bool, str | None, int]:
    if not isinstance(bins, (list, tuple)):
        return False, "packing must be a list of bins", 0
    seen: set[int] = set()
    nonempty = 0
    for bi, b in enumerate(bins):
        if not isinstance(b, (list, tuple)):
            return False, f"bin {bi} is not a list of item indices", 0
        load = 0
        for idx in b:
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= len(items):
                return False, f"bin {bi} has invalid item index {idx!r}", 0
            if idx in seen:
                return False, f"item {idx} is packed more than once", 0
            seen.add(idx)
            load += items[idx]
        if load > capacity:
            return False, f"bin {bi} exceeds capacity ({load} > {capacity})", 0
        if b:
            nonempty += 1
    if len(seen) != len(items):
        return False, f"packing misses {len(items) - len(seen)} items", 0
    return True, None, nonempty


def evaluate(submission: str, seed: int) -> dict:
    try:
        namespace = load_candidate(submission, ALLOWED_IMPORTS, MAX_BYTES)
    except ValueError as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": str(exc)}
    except Exception as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"syntax/load error: {type(exc).__name__}: {exc}"}
    fn = namespace.get("pack")
    if not callable(fn):
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": "missing callable pack(items, capacity)"}
    ratios = []
    small_ratios = []
    large_ratios = []
    wastes = []
    bin_counts = []
    failures = []
    for idx, inst in enumerate(make_instances(seed)):
        items = inst["items"]
        cap = inst["capacity"]
        seed_bins = len(baseline_bins(items, cap))
        try:
            bins = fn(list(items), cap)
        except Exception as exc:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"candidate error on instance {idx}: {type(exc).__name__}: {exc}"}
        ok, reason, used = check_solution(items, cap, bins)
        if not ok:
            failures.append(f"instance {idx}: {reason}")
            ratios.append(0.0)
            (small_ratios if inst["family"] == "small" else large_ratios).append(0.0)
            wastes.append(1.0)
            bin_counts.append(0.0)
            continue
        ratio = seed_bins / used if used > 0 else 0.0
        ratios.append(ratio)
        (small_ratios if inst["family"] == "small" else large_ratios).append(ratio)
        total_weight = sum(items)
        total_cap = used * cap
        wastes.append((total_cap - total_weight) / total_cap if total_cap > 0 else 1.0)
        bin_counts.append(float(used))
    correct = not failures
    fitness = sum(ratios) / len(ratios) if correct else -1e9
    mean_waste = sum(wastes) / len(wastes)
    mean_bins = sum(bin_counts) / len(bin_counts)
    return {
        "correct": correct,
        "fitness": fitness,
        "metrics": {
            "objective": fitness,
            "baseline": 1.0,
            "improvement_pct": (fitness - 1.0) * 100.0,
            "mean_bins": mean_bins,
            "mean_waste": mean_waste,
            "feasibility_rate": (len(ratios) - len(failures)) / len(ratios),
            "signature": [
                fitness,
                mean_waste,
                sum(small_ratios) / len(small_ratios),
                sum(large_ratios) / len(large_ratios),
                mean_bins / 50.0,
            ],
        },
        "error": None if correct else "infeasible: " + "; ".join(failures[:3]),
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
