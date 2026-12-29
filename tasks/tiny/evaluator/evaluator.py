"""Trusted evaluator for the tiny smoke task."""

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


def make_instances(seed: int) -> list[dict]:
    rng = random.Random(seed)
    return [{"values": [rng.randint(1, 20) for _ in range(5)]} for _ in range(8)]


def evaluate(submission: str, seed: int) -> dict:
    try:
        namespace = load_candidate(submission, ALLOWED_IMPORTS, MAX_BYTES)
    except ValueError as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": str(exc)}
    except Exception as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"syntax/load error: {type(exc).__name__}: {exc}"}
    fn = namespace.get("evaluate_instance")
    if not callable(fn):
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": "missing callable evaluate_instance(instance, seed)"}
    values = []
    instances = make_instances(seed)
    for i, inst in enumerate(instances):
        try:
            out = fn({"values": list(inst["values"])}, seed + i)
            val = float(out)
        except Exception as exc:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"candidate error on instance {i}: {type(exc).__name__}: {exc}"}
        if not math.isfinite(val) or abs(val) > 1e5:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"non-finite or out-of-range result on instance {i}: {val}"}
        values.append(val)
    mean = sum(values) / len(values)
    return {
        "correct": True,
        "fitness": mean,
        "metrics": {
            "objective": mean,
            "min": min(values),
            "max": max(values),
            "std": statistics.pstdev(values),
            "signature": [mean, min(values), max(values), statistics.pstdev(values)],
        },
        "error": None,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("candidate")
    parser.add_argument("--seed", type=int, default=12345)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    try:
        result = evaluate(args.candidate, args.seed)
    except Exception as exc:  # pragma: no cover - last-resort guard
        result = {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"evaluator_error: {type(exc).__name__}: {exc}"}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
