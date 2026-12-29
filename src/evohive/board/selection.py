"""Deterministic elite archive + novelty selection policy.

The policy is a pure function of verified candidates and configuration, so any
worker (or auditor) can replay it and obtain the same archive.
"""

from __future__ import annotations

import math
from typing import Any

from evohive.common.util import sha256_json


def signature_values(metrics: dict[str, Any] | None) -> list[float] | None:
    sig = (metrics or {}).get("signature")
    if not isinstance(sig, (list, tuple)) or not sig:
        return None
    try:
        return [float(x) for x in sig]
    except (TypeError, ValueError):
        return None


def signature_hash(metrics: dict[str, Any] | None, normalized_ast_sha: str | None) -> str:
    vals = signature_values(metrics)
    if vals is not None:
        return sha256_json({"signature": [round(v, 12) for v in vals]})
    return sha256_json({"ast": normalized_ast_sha or "unknown"})


def policy_hash(policy: dict[str, Any]) -> str:
    return sha256_json(
        {
            "elite_size": int(policy.get("elite_size", 6)),
            "novelty_slots": int(policy.get("novelty_slots", 2)),
            "novelty_threshold": float(policy.get("novelty_threshold", 0.15)),
            "tie_break": "lower_candidate_id",
        }
    )


def _scales(vectors: list[list[float]]) -> list[float]:
    if not vectors:
        return []
    dim = len(vectors[0])
    scales = []
    for i in range(dim):
        col = [v[i] for v in vectors]
        spread = max(col) - min(col)
        scales.append(spread if spread > 1e-12 else 1.0)
    return scales


def distance(a: dict[str, Any], b: dict[str, Any], scales: list[float]) -> float:
    va, vb = a.get("_sig"), b.get("_sig")
    if va is not None and vb is not None and len(va) == len(vb):
        if not va:
            return 1.0 if a["signature_hash"] != b["signature_hash"] else 0.0
        total = sum(abs(x - y) / s for x, y, s in zip(va, vb, scales, strict=False)) / len(va)
        return float(min(1.0, max(0.0, total)))
    return 0.0 if a["signature_hash"] == b["signature_hash"] else 1.0


def _prepare(c: dict[str, Any]) -> dict[str, Any]:
    item = dict(c)
    item["_sig"] = signature_values(c.get("metrics"))
    item["signature_hash"] = signature_hash(c.get("metrics"), c.get("normalized_ast_sha"))
    return item


def compute_archive(verified: list[dict[str, Any]], policy: dict[str, Any]) -> dict[str, Any]:
    """Compute the elite archive from verified candidates.

    Each input candidate needs: id, fitness, normalized_ast_sha, metrics.
    Returns {"entries": [...], "scores": {candidate_id: novelty_score}}.
    """
    elite_size = max(1, int(policy.get("elite_size", 6)))
    novelty_slots = max(0, int(policy.get("novelty_slots", 2)))
    threshold = float(policy.get("novelty_threshold", 0.15))
    items = [_prepare(c) for c in verified]
    scales = _scales([i["_sig"] for i in items if i["_sig"] is not None])
    ordered = sorted(items, key=lambda c: (-float(c["fitness"]), str(c["id"])))

    elites: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for c in ordered:
        key = (c["signature_hash"], str(c.get("normalized_ast_sha") or ""))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        score = min((distance(c, e, scales) for e in elites), default=1.0)
        entry = dict(c)
        entry["_novelty"] = score
        entry["_kind"] = "elite"
        elites.append(entry)
        if len(elites) >= elite_size:
            break

    remaining = [c for c in ordered if c["id"] not in {e["id"] for e in elites}]
    novelty_added = 0
    while novelty_added < novelty_slots and remaining:
        best = None
        best_score = -1.0
        for c in remaining:
            score = min((distance(c, e, scales) for e in elites), default=1.0)
            if score >= threshold and (
                score > best_score + 1e-15
                or (
                    abs(score - best_score) <= 1e-15
                    and best is not None
                    and (-float(c["fitness"]), str(c["id"])) < (-float(best["fitness"]), str(best["id"]))
                )
            ):
                best, best_score = c, score
        if best is None:
            break
        entry = dict(best)
        entry["_novelty"] = best_score
        entry["_kind"] = "novelty"
        elites.append(entry)
        remaining = [c for c in remaining if c["id"] != best["id"]]
        novelty_added += 1

    scores: dict[str, float] = {}
    for c in items:
        scores[str(c["id"])] = float(min((distance(c, e, scales) for e in elites if e["id"] != c["id"]), default=1.0))

    ranked = sorted(elites, key=lambda e: (-float(e["fitness"]), str(e["id"])))
    entries: list[dict[str, Any]] = []
    for rank, e in enumerate(ranked, start=1):
        novelty = float(e["_novelty"])
        if e["_kind"] == "novelty":
            scores[str(e["id"])] = novelty
        entries.append(
            {
                "candidate_id": e["id"],
                "rank": rank,
                "kind": e["_kind"],
                "fitness": float(e["fitness"]),
                "novelty_score": round(novelty, 12),
                "signature_hash": e["signature_hash"],
            }
        )
    return {"entries": entries, "scores": scores}


def distances_to_archive(candidate: dict[str, Any], archive: list[dict[str, Any]]) -> float:
    """Novelty of one candidate relative to a known archive (all candidates needed for scaling)."""
    if not archive:
        return 1.0
    items = [_prepare(c) for c in [candidate, *archive]]
    scales = _scales([i["_sig"] for i in items if i["_sig"] is not None])
    c = items[0]
    return float(min((distance(c, _prepare(e), scales) for e in archive), default=1.0))


def is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(float(value))
