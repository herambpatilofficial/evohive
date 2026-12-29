"""Trusted evaluator for evo-fec (forward error correction codec heuristic)."""

from __future__ import annotations

import argparse
import json
import math
import random
import sys

from guard import load_candidate

ALLOWED_IMPORTS = ["math", "random", "itertools", "heapq", "collections", "statistics"]
MAX_BYTES = 20000
N_MESSAGES = 16
TRIALS = 20
BSC_P = 0.08
BASELINE_FITNESS = -math.log10(BSC_P + 1e-9)


def make_messages(seed: int) -> list[list[int]]:
    rng = random.Random(seed)
    return [[rng.randint(0, 1) for _ in range(8)] for _ in range(N_MESSAGES)]


def _as_bits(value, min_len: int = 0, max_len: int = 64) -> list[int] | None:
    if not isinstance(value, (list, tuple)) or not (min_len <= len(value) <= max_len):
        return None
    out = []
    for bit in value:
        if isinstance(bit, bool) or not isinstance(bit, int) or bit not in (0, 1):
            return None
        out.append(bit)
    return out


def evaluate(submission: str, seed: int) -> dict:
    try:
        namespace = load_candidate(submission, ALLOWED_IMPORTS, MAX_BYTES)
    except ValueError as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": str(exc)}
    except Exception as exc:
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"syntax/load error: {type(exc).__name__}: {exc}"}
    encode = namespace.get("encode")
    decode = namespace.get("decode")
    if not callable(encode) or not callable(decode):
        return {"correct": False, "fitness": -1e9, "metrics": {}, "error": "missing callable encode(message_bits) and decode(received_bits, max_iter=8)"}
    messages = make_messages(seed)
    channel_rng = random.Random(seed + 999)
    bit_errors = 0
    frame_errors = 0
    total_bits = 0
    total_frames = 0
    code_lengths: list[int] = []
    for m_idx, msg in enumerate(messages):
        try:
            raw_code = encode(list(msg))
        except Exception as exc:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"encode error on message {m_idx}: {type(exc).__name__}: {exc}"}
        code = _as_bits(raw_code, min_len=8, max_len=64)
        if code is None:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"invalid encoded frame on message {m_idx}: need 8..64 bits"}
        code_lengths.append(len(code))
        try:
            clean = _as_bits(decode(list(code), 8), min_len=8, max_len=8)
        except Exception as exc:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"decode error on clean codeword {m_idx}: {type(exc).__name__}: {exc}"}
        if clean != msg:
            return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"codec validity failed: clean round-trip mismatch on message {m_idx}"}
        for _ in range(TRIALS):
            noisy = [1 - b if channel_rng.random() < BSC_P else b for b in code]
            try:
                out = _as_bits(decode(list(noisy), 8), min_len=8, max_len=64)
            except Exception as exc:
                return {"correct": False, "fitness": -1e9, "metrics": {}, "error": f"decode error on noisy frame: {type(exc).__name__}: {exc}"}
            if out is None or len(out) < 8:
                return {"correct": False, "fitness": -1e9, "metrics": {}, "error": "decode must return at least 8 bits (0/1 ints)"}
            errs = sum(1 for a, b in zip(msg, out[:8]) if a != b)
            bit_errors += errs
            frame_errors += 1 if errs else 0
            total_bits += 8
            total_frames += 1
    ber = bit_errors / total_bits
    fer = frame_errors / total_frames
    mean_len = sum(code_lengths) / len(code_lengths)
    code_rate = 8.0 / mean_len
    fitness = -math.log10(ber + 1e-9)
    return {
        "correct": True,
        "fitness": fitness,
        "metrics": {
            "objective": fitness,
            "baseline": BASELINE_FITNESS,
            "improvement_pct": (fitness - BASELINE_FITNESS) / BASELINE_FITNESS * 100.0,
            "ber": ber,
            "fer": fer,
            "code_length": mean_len,
            "code_rate": code_rate,
            "bit_errors": bit_errors,
            "frames": total_frames,
            "signature": [ber, fer, mean_len / 64.0, code_rate, 1.0 / mean_len],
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
