"""Trusted evaluator for evo-dsp (channel equaliser heuristic)."""

from __future__ import annotations

import argparse
import json
import math
import random
import sys

from guard import load_candidate

ALLOWED_IMPORTS = ["math", "random", "itertools", "heapq", "collections", "statistics"]
MAX_BYTES = 20000
N_SYMBOLS = 64
TRIALS = 8
NOISE_VAR = 0.04
CHANNELS = [
    [0.9, 0.3, -0.15],
    [0.8, 0.0, 0.4, -0.2],
    [0.7, -0.25, 0.18, 0.1],
    [0.6, 0.35, -0.3, 0.15, -0.08],
]


def make_cases(seed: int) -> list[dict]:
    rng = random.Random(seed)
    cases = []
    for ci, h in enumerate(CHANNELS):
        for _ in range(TRIALS):
            x = [1 if rng.random() < 0.5 else -1 for _ in range(N_SYMBOLS)]
            y = []
            for n in range(N_SYMBOLS):
                s = 0.0
                for k, tap in enumerate(h):
                    if n - k >= 0:
                        s += tap * x[n - k]
                y.append(s + rng.gauss(0.0, math.sqrt(NOISE_VAR)))
            cases.append({"channel_index": ci, "channel": list(h), "x": x, "received": y})
    return cases


def baseline_equalize(received, channel):
    scale = sum(abs(t) for t in channel)
    return [float(v) / scale for v in received]


def _mse(est, x) -> float:
    return sum((float(a) - b) ** 2 for a, b in zip(est, x)) / len(x)


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def evaluate(submission: str, seed: int) -> dict:
    try:
        namespace = load_candidate(submission, ALLOWED_IMPORTS, MAX_BYTES)
    except ValueError as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": str(exc)}
    except Exception as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"syntax/load error: {type(exc).__name__}: {exc}"}
    fn = namespace.get("equalize")
    if not callable(fn):
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": "missing callable equalize(received, channel, noise_var, seed)"}
    cases = make_cases(seed)
    candidate_mses: list[float] = []
    channel_mses: list[list[float]] = [[] for _ in CHANNELS]
    baseline_mses: list[float] = []
    for idx, case in enumerate(cases):
        base = baseline_equalize(case["received"], case["channel"])
        baseline_mses.append(_mse(base, case["x"]))
        try:
            out = fn(list(case["received"]), list(case["channel"]), NOISE_VAR, seed + idx)
        except Exception as exc:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"candidate error on case {idx}: {type(exc).__name__}: {exc}"}
        if not isinstance(out, (list, tuple)) or len(out) != N_SYMBOLS:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"invalid output on case {idx}: expected {N_SYMBOLS} finite numbers"}
        vals = []
        for v in out:
            try:
                fv = float(v)
            except (TypeError, ValueError):
                return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"non-numeric output on case {idx}"}
            if not math.isfinite(fv):
                return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"non-finite output on case {idx}"}
            vals.append(fv)
        m = _mse(vals, case["x"])
        candidate_mses.append(m)
        channel_mses[case["channel_index"]].append(m)
    mse = sum(candidate_mses) / len(candidate_mses)
    base_mse = sum(baseline_mses) / len(baseline_mses)
    per_channel = [sum(v) / len(v) for v in channel_mses]
    sorted_vals = sorted(candidate_mses)
    return {
        "correct": True,
        "fitness": -mse,
        "metrics": {
            "objective": -mse,
            "baseline": -base_mse,
            "improvement_pct": (base_mse - mse) / base_mse * 100.0,
            "mse": mse,
            "baseline_mse": base_mse,
            "snr_gain_db": 10.0 * math.log10(base_mse / max(mse, 1e-12)),
            "signature": [
                _quantile(sorted_vals, 0.25),
                _quantile(sorted_vals, 0.5),
                _quantile(sorted_vals, 0.75),
                per_channel[0],
                per_channel[-1],
            ],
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
    except Exception as exc:  # pragma: no cover
        result = {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"evaluator_error: {type(exc).__name__}: {exc}"}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
