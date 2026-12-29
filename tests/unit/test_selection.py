"""Deterministic selection/archive policy tests."""

from __future__ import annotations

import random

from evohive.board.selection import compute_archive, policy_hash, signature_hash


def _cand(cid, fitness, sig, ast=None):
    return {
        "id": cid,
        "fitness": float(fitness),
        "metrics": {"signature": list(sig)},
        "normalized_ast_sha": ast or ("a" * 8),
    }


POLICY = {"elite_size": 2, "novelty_slots": 1, "novelty_threshold": 0.15}


def test_top_k_by_fitness_with_tie_break_lower_id():
    cands = [
        _cand("c-b", 10.0, [0.0, 0.0], "ast-b"),
        _cand("c-a", 10.0, [1.0, 0.0], "ast-a"),
        _cand("c-c", 9.0, [0.2, 0.2], "ast-c"),
        _cand("c-d", 8.0, [1.0, 1.0], "ast-d"),
    ]
    result = compute_archive(cands, POLICY)
    kinds = {e["candidate_id"]: e["kind"] for e in result["entries"]}
    assert kinds["c-a"] == "elite" and kinds["c-b"] == "elite"
    # c-d is farthest from the elite pair (novelty 1.0), so it takes the novelty slot over c-c.
    assert kinds.get("c-d") == "novelty"
    assert "c-c" not in kinds
    assert [e["rank"] for e in result["entries"]] == [1, 2, 3]


def test_deterministic_under_input_permutation():
    cands = [
        _cand("c-1", 5.0, [0.1, 0.2], "ast1"),
        _cand("c-2", 5.0, [0.9, 0.1], "ast2"),
        _cand("c-3", 4.0, [0.2, 0.9], "ast3"),
        _cand("c-4", 1.0, [0.8, 0.8], "ast4"),
        _cand("c-5", 1.0, [0.8, 0.8], "ast5"),
    ]
    baseline = compute_archive(cands, POLICY)
    for seed in range(5):
        shuffled = list(cands)
        random.Random(seed).shuffle(shuffled)
        assert compute_archive(shuffled, POLICY) == baseline


def test_identical_signature_and_ast_are_not_both_elite():
    cands = [_cand("c-1", 10.0, [1.0, 2.0], "same"), _cand("c-2", 12.0, [1.0, 2.0], "same")] + [
        _cand(f"c-x{i}", 1.0, [float(i), float(i) * 2], f"x{i}") for i in range(1, 5)
    ]
    result = compute_archive(cands, {"elite_size": 3, "novelty_slots": 0, "novelty_threshold": 0.15})
    ids = [e["candidate_id"] for e in result["entries"]]
    assert "c-2" in ids and "c-1" not in ids  # same signature+AST: only the fitter one is eligible
    assert ids[0] == "c-2"


def test_novelty_representative_beyond_elite_size():
    cands = [
        _cand("c-a", 10.0, [0.0, 0.0], "asta"),
        _cand("c-b", 9.5, [1.0, 0.0], "astb"),
        _cand("c-c", 9.0, [0.5, 0.5], "astc"),
        _cand("c-d", 0.5, [1.0, 1.0], "astd"),
    ]
    result = compute_archive(cands, {"elite_size": 1, "novelty_slots": 1, "novelty_threshold": 0.15})
    kinds = {e["candidate_id"]: e["kind"] for e in result["entries"]}
    assert kinds["c-a"] == "elite"
    assert kinds["c-d"] == "novelty"
    assert len(result["entries"]) == 2


def test_novelty_threshold_blocks_close_candidates():
    cands = [
        _cand("c-a", 10.0, [0.0, 0.0], "asta"),
        _cand("c-b", 9.0, [0.001, 0.0], "astb"),
        _cand("c-c", 8.0, [1.0, 0.0], "astc"),
    ]
    # With the far candidate present, normalisation makes c-b almost identical to c-a (distance 0.001),
    # so only c-c clears the threshold for the novelty slot.
    result = compute_archive(cands, {"elite_size": 1, "novelty_slots": 1, "novelty_threshold": 0.5})
    ids = [e["candidate_id"] for e in result["entries"]]
    assert ids == ["c-a", "c-c"]
    assert "c-b" not in ids
    # An unreachably high threshold admits only the top elite.
    strict = compute_archive(cands, {"elite_size": 1, "novelty_slots": 1, "novelty_threshold": 1.5})
    assert [e["candidate_id"] for e in strict["entries"]] == ["c-a"]
    assert all(e["kind"] == "elite" for e in strict["entries"])


def test_no_numeric_signature_falls_back_to_ast_hash():
    cands = [
        {"id": "c-1", "fitness": 5.0, "metrics": {"signature": ["bins", "family-a"]}, "normalized_ast_sha": "ast1"},
        {"id": "c-2", "fitness": 4.0, "metrics": {"signature": ["bins", "family-a"]}, "normalized_ast_sha": "ast2"},
        {"id": "c-3", "fitness": 3.0, "metrics": {}, "normalized_ast_sha": "ast1"},
    ]
    result = compute_archive(cands, {"elite_size": 1, "novelty_slots": 1, "novelty_threshold": 0.15})
    ids = [e["candidate_id"] for e in result["entries"]]
    assert ids[0] == "c-1"
    assert "c-2" in ids  # same non-numeric signature but different AST -> distance 1 -> novelty representative
    assert signature_hash({"signature": [1, 2]}, "x") != signature_hash({}, "x")


def test_policy_hash_is_stable_and_sensitive():
    assert policy_hash(POLICY) == policy_hash(dict(reversed(list(POLICY.items()))))
    assert policy_hash(POLICY) != policy_hash({**POLICY, "elite_size": 3})
