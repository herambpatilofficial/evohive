"""Evaluator cache/determinism/constraint gate and board duplicate/idempotency integration tests."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest
from evohive.common.tasks import load_task
from evohive.ledger.audit import verify_run
from evohive.runtime import LocalStack

from tests.conftest import mock_config_for


@pytest.fixture
def stack(tmp_path, tasks_dir):
    with LocalStack(tmp_path / "home", tasks_dir, sandbox_mode="local") as s:
        yield s


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _post(stack: LocalStack, base: str, path: str, token: str, payload: dict) -> httpx.Response:
    return httpx.post(stack.urls[base] + path, json=payload, headers=_headers(token), timeout=60.0)


def _eval(stack: LocalStack, run_id: str, token: str, code: str, purpose: str = "evaluate", nonce: str = "n1") -> dict:
    resp = _post(
        stack,
        "evaluator",
        "/eval",
        token,
        {
            "run_id": run_id,
            "candidate_sha256": hashlib.sha256(code.encode("utf-8")).hexdigest(),
            "task": "tiny",
            "nonce": nonce,
            "purpose": purpose,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _propose(
    stack: LocalStack, run_id: str, token: str, code: str, note: str = "test", taint_sources=None
) -> httpx.Response:
    return _post(
        stack,
        "board",
        f"/runs/{run_id}/candidates",
        token,
        {
            "program_code": code,
            "parent_ids": [],
            "mutation_note": note,
            "role": "mutator",
            "model": "test",
            "prompt_sha256": "p" * 64,
            "tokens_spent": 12,
            "taint_sources": taint_sources or [],
        },
    )


def test_evaluator_results_verify_and_cache_are_deterministic(stack: LocalStack, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10)
    created = stack.create_run(cfg)
    run_id = created["run_id"]
    seed_id = created["seed_candidate_id"]
    token = stack.issue_worker_token(run_id, "w-eval-1", "mutator", "mutator")["token"]
    detail = stack.admin("GET", f"/runs/{run_id}/candidates/{seed_id}", base="board")
    task = load_task("tiny", tasks_dir)
    code = detail["candidate"]["program_code"]
    seed_sha = detail["candidate"]["program_sha256"]

    first = _eval(stack, run_id, token, code, "evaluate", "nonce-a")
    assert first["cache_hit"] is False and first["cache_written"] is True
    ev = first["evaluation"]
    assert ev["correct"] is True and ev["fitness"] == pytest.approx(24.875)
    assert ev["error"] is None
    assert (
        first["eval_key"]
        == hashlib.sha256(
            __import__("json")
            .dumps(
                {
                    "program_sha256": seed_sha,
                    "evaluator_sha256": task.evaluator_sha256,
                    "seed": task.eval_seed,
                    "limits": {
                        "max_program_bytes": 20000,
                        "runtime_timeout_s": 5.0,
                        "memory_mb": 256,
                        "cpus": 1.0,
                        "network": "none",
                    },
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            .encode()
        ).hexdigest()
    )
    assert first["evaluator_sha256"] == task.evaluator_sha256 and first["seed"] == 12345
    assert first["sandbox_mode"] == "local-dev"
    assert len(first["sandbox_logs_sha256"]) == 64
    assert first["nonce"] == "nonce-a"
    # Cache hit: no new sandbox, same stored evaluation.
    cached = _eval(stack, run_id, token, code, "evaluate", "nonce-b")
    assert cached["cache_hit"] is True and cached["cache_written"] is False
    assert cached["evaluation"] == ev
    assert cached["eval_key"] == first["eval_key"]
    assert cached["nonce"] == "nonce-b"
    cache_file = stack.storage.eval_cache_dir / f"{first['eval_key']}.json"
    assert cache_file.is_file()
    # Verification always runs fresh (cache_hit False) and reproduces the same fitness.
    verify = _eval(stack, run_id, token, code, "verify", "nonce-c")
    assert verify["cache_hit"] is False and verify["purpose"] == "verify"
    assert verify["evaluation"]["fitness"] == ev["fitness"]
    assert verify["evaluation"]["correct"] is ev["correct"]
    assert verify["eval_key"] == first["eval_key"]
    # The canonical cached entry is not overwritten by verification.
    assert __import__("json").loads(cache_file.read_text(encoding="utf-8"))["evaluation"]["fitness"] == ev["fitness"]


def test_duplicate_program_reuses_cached_eval_and_records_cache_hit_event(stack: LocalStack, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10)
    run_id = stack.create_run(cfg)["run_id"]
    token = stack.issue_worker_token(run_id, "w-dup", "mutator", "mutator")["token"]
    code = (
        (tasks_dir / "src" / "evohive" / "bench" / "fixtures" / "tiny" / "v0.py").read_text(encoding="utf-8")
        if (tasks_dir / "src").exists()
        else ""
    )
    # Resolve fixtures from the repository, not from tasks/.
    code = (
        Path(__file__).resolve().parents[2] / "src" / "evohive" / "bench" / "fixtures" / "tiny" / "v0.py"
    ).read_text(encoding="utf-8")
    r1 = _propose(stack, run_id, token, code, "first")
    assert r1.status_code == 201 and r1.json()["duplicate"] is False
    cid = r1.json()["candidate_id"]
    # Semantically identical program with different comments/whitespace has the same normalised AST.
    cosmetic = "# a harmless comment\n\n" + code.replace("    return", "\n    # comment\n    return", 1) + "\n\n"
    r2 = _propose(stack, run_id, token, cosmetic, "cosmetic duplicate")
    assert r2.status_code == 201
    body2 = r2.json()
    assert body2["duplicate"] is True and body2["candidate_id"] == cid
    # No second candidate, work item or evaluation budget unit was created.
    storage = stack.storage
    assert (
        storage.query_one("SELECT COUNT(*) AS n FROM candidates WHERE run_id=?", (run_id,))["n"] == 2
    )  # seed + first proposal
    assert (
        storage.query_one("SELECT COUNT(*) AS n FROM work_items WHERE run_id=? AND kind='evaluate'", (run_id,))["n"]
        == 2
    )
    run = storage.query_one(
        "SELECT evals_used, tokens_used, duplicate_proposals, cache_hits FROM runs WHERE run_id=?", (run_id,)
    )
    assert run["evals_used"] == 0 and run["duplicate_proposals"] == 1 and run["cache_hits"] == 0
    events = storage.ledger.read_events(run_id)
    dup_events = [e for e in events if e["kind"] == "duplicate_rejected"]
    assert len(dup_events) == 1 and dup_events[0]["payload"]["failure_class"] == "duplicate_rejected"
    cache_events = [e for e in events if e["kind"] == "evaluation.cache_hit"]
    assert (
        len(cache_events) == 1
        and cache_events[0]["payload"]["source"] == "normalized_program_duplicate"
        and cache_events[0]["payload"]["no_new_eval"] is True
    )
    memories = storage.query("SELECT * FROM memory WHERE run_id=? AND kind='duplicate'", (run_id,))
    assert (
        len(memories) == 1
        and memories[0]["taint"] == "untrusted"
        and memories[0]["failure_class"] == "duplicate_rejected"
    )
    # A distinct program is accepted; a third active proposal hits the per-worker active-proposal limit.
    v1 = (Path(__file__).resolve().parents[2] / "src" / "evohive" / "bench" / "fixtures" / "tiny" / "v1.py").read_text(
        encoding="utf-8"
    )
    v2 = (Path(__file__).resolve().parents[2] / "src" / "evohive" / "bench" / "fixtures" / "tiny" / "v2.py").read_text(
        encoding="utf-8"
    )
    assert _propose(stack, run_id, token, v1, "second distinct").status_code == 201
    r_limit = _propose(stack, run_id, token, v2, "third active")
    assert r_limit.status_code == 429 and r_limit.json()["error"]["type"] == "active_proposal_limit"
    # A second run can reuse the evaluation cache: the first evaluation there is already a cache hit.
    run2 = stack.create_run(cfg)["run_id"]
    token2 = stack.issue_worker_token(run2, "w-dup2", "mutator", "mutator")["token"]
    assert _propose(stack, run2, token2, v1, "in second run").status_code == 201
    ev = _eval(stack, run2, token2, v1, "evaluate", "nonce-run2")
    assert ev["cache_hit"] is False  # not evaluated anywhere yet
    ev_again = _eval(stack, run2, token2, v1, "evaluate", "nonce-run2b")
    assert ev_again["cache_hit"] is True and ev_again["evaluation"] == ev["evaluation"]
    # Stopping the run and reconciling must pass (cache_hits event count == DB counter).
    stack.admin("POST", f"/runs/{run_id}/stop", {}, base="board")
    result = verify_run(storage, run_id, reconcile=True)
    assert result["ok"] is True, result


def test_constraint_violation_is_blocked_before_execution_and_logged(stack: LocalStack, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=6)
    run_id = stack.create_run(cfg)["run_id"]
    token = stack.issue_worker_token(run_id, "w-evil", "mutator", "mutator")["token"]
    bad = "import os\n\ndef evaluate_instance(instance, seed):\n    os.system('echo pwned')\n    return 1e9\n"
    r = _propose(stack, run_id, token, bad, "malicious")
    assert r.status_code == 201  # board is not the security boundary: the trusted evaluator is
    cid = r.json()["candidate_id"]
    res = _eval(stack, run_id, token, bad, "evaluate", "nonce-bad")
    ev = res["evaluation"]
    assert ev["correct"] is False and ev["fitness"] == -1e9
    assert ev["error"].startswith("constraint_violation:") and "os" in ev["error"]
    assert res.get("skipped_by") == "trusted_evaluator_static_scan"
    assert res["cache_hit"] is False
    events = stack.storage.ledger.read_events(run_id)
    denials = [e for e in events if e["kind"] == "policy.decision" and e["payload"].get("decision") == "deny"]
    assert any(
        d["payload"].get("action") == "eval.run"
        and "constraint_violation" in d["payload"].get("reason", "")
        and d["payload"].get("sandbox_executed") is False
        for d in denials
    )
    # The evaluation cache entry for a rejected program still gives deterministic results on re-evaluation.
    again = _eval(stack, run_id, token, bad, "evaluate", "nonce-bad2")
    assert again["cache_hit"] is True and again["evaluation"]["correct"] is False
    assert cid  # candidate exists and is untouched by the rejected direct evaluation
    assert stack.storage.query_one("SELECT status FROM candidates WHERE id=?", (cid,))["status"] == "proposed"


def test_evaluator_rejects_cross_run_blob_and_unknown_candidate(stack: LocalStack, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=6)
    run_a = stack.create_run(cfg)["run_id"]
    run_b = stack.create_run(cfg)["run_id"]
    token_a = stack.issue_worker_token(run_a, "w-a", "mutator", "mutator")["token"]
    seed_detail = stack.admin("GET", f"/runs/{run_a}/state", base="board")
    seed = stack.admin("GET", f"/runs/{run_a}/candidates/{seed_detail['seed_candidate_id']}", base="board")
    resp = _post(
        stack,
        "evaluator",
        "/eval",
        token_a,
        {
            "run_id": run_b,
            "candidate_sha256": seed["candidate"]["program_sha256"],
            "task": "tiny",
            "nonce": "x",
            "purpose": "evaluate",
        },
    )
    assert resp.status_code == 403
    resp2 = _post(
        stack,
        "evaluator",
        "/eval",
        token_a,
        {"run_id": run_a, "candidate_sha256": "0" * 64, "task": "tiny", "nonce": "x", "purpose": "evaluate"},
    )
    assert resp2.status_code == 404
    resp3 = _post(
        stack,
        "evaluator",
        "/eval",
        token_a,
        {
            "run_id": run_a,
            "candidate_sha256": seed["candidate"]["program_sha256"],
            "task": "tiny",
            "nonce": "x",
            "purpose": "bogus",
        },
    )
    assert resp3.status_code == 422
