"""Lease atomicity, fencing, expiry/reclaim, independent verification and selection integration tests."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from evohive.board.store import BoardError, BoardStore
from evohive.common.storage import Storage
from evohive.ledger.audit import verify_run

from tests.conftest import mock_config_for


def _claim(store: BoardStore, run_id: str, worker_id: str, kind: str):
    return store.claim(run_id, worker_id, kind, actor={"worker_id": worker_id, "role": "test"})


def _record_eval(
    store: BoardStore, run_id: str, lease: dict, worker_id: str, fitness: float, correct: bool = True, metrics=None
):
    return store.record_evaluation(
        run_id,
        lease["target_id"],
        worker_id,
        {
            "lease_id": lease["lease_id"],
            "fencing_seq": lease["fencing_seq"],
            "evaluation": {
                "correct": correct,
                "fitness": fitness,
                "metrics": metrics or {"signature": [fitness, fitness * 2]},
                "error": None,
            },
            "evaluation_meta": {
                "evaluator_sha256": "e" * 64,
                "seed": 12345,
                "duration_ms": 5.0,
                "eval_key": "k" * 64,
                "sandbox_mode": "local-dev",
            },
            "eval_key": "k" * 64,
            "cache_hit": False,
            "sandbox_logs_sha256": "f" * 64,
            "sandbox_mode": "local-dev",
        },
        actor={"worker_id": worker_id, "role": "test"},
    )


def _record_verdict(
    store: BoardStore,
    run_id: str,
    lease: dict,
    worker_id: str,
    fitness: float,
    verdict: str = "pass",
    correct: bool = True,
    metrics=None,
):
    return store.record_verdict(
        run_id,
        lease["target_id"],
        worker_id,
        {
            "lease_id": lease["lease_id"],
            "fencing_seq": lease["fencing_seq"],
            "verdict": verdict,
            "reproduced_evaluation": {
                "correct": correct,
                "fitness": fitness,
                "metrics": metrics or {"signature": [fitness, fitness * 2]},
                "error": None,
            },
            "eval_key": "k" * 64,
            "nonce": "nonce-123",
            "checklist_notes": "reproduced in a fresh sandbox",
        },
        actor={"worker_id": worker_id, "role": "test"},
    )


def test_atomic_claim_has_exactly_one_winner(storage: Storage, tasks_dir: Path):
    store = BoardStore(storage, tasks_dir)
    cfg = mock_config_for("tiny", tasks_dir, team=4, evals=10)
    run_id = store.create_run("tiny", cfg)["run_id"]
    barrier = threading.Barrier(8)
    results: list = [None] * 8
    errors: list[Exception] = []

    def contender(i: int):
        try:
            barrier.wait()
            results[i] = store.claim(run_id, f"w-{i}", "evaluate")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=contender, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert sum(1 for r in results if r is None) == 7
    lease = winners[0]
    assert lease["target_id"] == store.state(run_id)["seed_candidate_id"]
    events = storage.ledger.read_events(run_id)
    assert sum(1 for e in events if e["kind"] == "work.claimed") == 1
    assert sum(1 for e in events if e["kind"] == "lease.rejected") == 0


def test_stale_fencing_rejected_and_work_reclaimed(storage: Storage, tasks_dir: Path):
    store = BoardStore(storage, tasks_dir)
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10)
    run_id = store.create_run("tiny", cfg)["run_id"]
    lease1 = _claim(store, run_id, "w-0", "evaluate")
    assert lease1 is not None and lease1["attempt"] == 1
    # Stale fencing token on heartbeat: 409 + lease.rejected event.
    with pytest.raises(BoardError) as exc:
        store.heartbeat(lease1["lease_id"], lease1["fencing_seq"] + 999, "w-0", actor={"worker_id": "w-0"})
    assert exc.value.status_code == 409
    events = storage.ledger.read_events(run_id)
    rejected = [e for e in events if e["kind"] == "lease.rejected"]
    assert rejected and rejected[-1]["payload"]["presented_fencing_seq"] == lease1["fencing_seq"] + 999
    # Force lease expiry, then a peer reclaims it with a strictly higher fencing token.
    with storage.tx() as conn:
        conn.execute("UPDATE leases SET expires_at=? WHERE lease_id=?", (time.time() - 5.0, lease1["lease_id"]))
    lease2 = _claim(store, run_id, "w-1", "evaluate")
    assert lease2 is not None
    assert lease2["lease_id"] != lease1["lease_id"]
    assert lease2["fencing_seq"] > lease1["fencing_seq"]
    assert lease2["attempt"] == 2
    events = storage.ledger.read_events(run_id)
    kinds = [e["kind"] for e in events]
    assert "lease.expired" in kinds and "lease.reclaimed" in kinds
    # Every write with the expired lease/fencing token is rejected and logged.
    with pytest.raises(BoardError) as exc2:
        _record_eval(store, run_id, lease1, "w-0", 99.0)
    assert exc2.value.status_code == 409
    with pytest.raises(BoardError) as exc3:
        store.heartbeat(lease1["lease_id"], lease1["fencing_seq"], "w-0")
    assert exc3.value.status_code == 409
    with pytest.raises(BoardError) as exc4:
        store.release(lease1["lease_id"], lease1["fencing_seq"], "w-0")
    assert exc4.value.status_code == 409
    # The old worker cannot write using the new lease id with the old fencing token either.
    with pytest.raises(BoardError) as exc5:
        _record_eval(store, run_id, {**lease2, "fencing_seq": lease1["fencing_seq"]}, "w-1", 25.0)
    assert exc5.value.status_code == 409
    # The legitimate new lease succeeds and consumes exactly one real evaluation.
    out = _record_eval(store, run_id, lease2, "w-1", 25.0)
    assert out["passed"] is True and out["verify_work"] is True
    run = storage.query_one("SELECT evals_used, evals_inflight FROM runs WHERE run_id=?", (run_id,))
    # 1 consumed by the expired/reclaimed attempt (conservative) + 1 by the recorded evaluation.
    assert run["evals_used"] == 2 and run["evals_inflight"] == 0


def test_voluntary_release_returns_work_without_consuming_budget(storage: Storage, tasks_dir: Path):
    store = BoardStore(storage, tasks_dir)
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10)
    run_id = store.create_run("tiny", cfg)["run_id"]
    lease = _claim(store, run_id, "w-0", "evaluate")
    store.release(lease["lease_id"], lease["fencing_seq"], "w-0", reason="test release")
    run = storage.query_one("SELECT evals_used, evals_inflight FROM runs WHERE run_id=?", (run_id,))
    assert run["evals_used"] == 0 and run["evals_inflight"] == 0
    again = _claim(store, run_id, "w-1", "evaluate")
    assert again is not None and again["fencing_seq"] > lease["fencing_seq"] and again["attempt"] == 2
    assert any(e["kind"] == "work.released" for e in storage.ledger.read_events(run_id))


def test_independent_verification_and_selection_and_reconcile(storage: Storage, tasks_dir: Path):
    store = BoardStore(storage, tasks_dir)
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10)
    run_id = store.create_run("tiny", cfg)["run_id"]
    # w-0 evaluates the seed.
    ev_lease = _claim(store, run_id, "w-0", "evaluate")
    _record_eval(store, run_id, ev_lease, "w-0", 25.0)
    # w-0 cannot verify its own evaluation; w-1 can.
    assert _claim(store, run_id, "w-0", "verify") is None
    ver_lease = _claim(store, run_id, "w-1", "verify")
    assert ver_lease is not None and ver_lease["target_id"] == ev_lease["target_id"]
    # A verifier submitting a mismatching reproduction gets a failed verdict, never pass.
    ver_fail = _record_verdict(store, run_id, {**ver_lease}, "w-1", 26.0, verdict="pass")
    assert (
        ver_fail["verdict"] == "fail"
        and ver_fail["match"] is False
        and ver_fail["mismatch_reason"].startswith("fitness_mismatch")
    )
    # The candidate is now rejected; no select work exists.
    assert _claim(store, run_id, "w-1", "select") is None
    # A second, honest run of the flow should pass and be selected.
    cfg2 = mock_config_for("tiny", tasks_dir, team=2, evals=10)
    run2 = store.create_run("tiny", cfg2)["run_id"]
    e1 = _claim(store, run2, "w-0", "evaluate")
    _record_eval(store, run2, e1, "w-0", 25.0)
    assert _claim(store, run2, "w-0", "verify") is None
    v1 = _claim(store, run2, "w-1", "verify")
    verdict = _record_verdict(store, run2, v1, "w-1", 25.0)
    assert verdict["verdict"] == "pass" and verdict["match"] is True and verdict["self_verified"] is False
    s1 = _claim(store, run2, "w-1", "select")
    assert s1 is not None
    sel = store.record_selection(
        run2, s1["target_id"], "w-1", {"lease_id": s1["lease_id"], "fencing_seq": s1["fencing_seq"]}
    )
    assert sel["selected"] is True and sel["elite"] is True and sel["archive_size"] == 1
    # Selection is idempotent at the work-item level: no second select lease exists.
    assert _claim(store, run2, "w-0", "select") is None
    archive_before = storage.query(
        "SELECT candidate_id, rank, fitness FROM archive WHERE run_id=? ORDER BY rank", (run2,)
    )
    # Manual stop finalizes the run, then reconciliation against the ledger must pass.
    store.stop(run_id, actor={"worker_id": "test", "role": "admin"})
    assert verify_run(storage, run_id, reconcile=True)["ok"] is True
    stop2 = store.stop(run2, actor={"worker_id": "test", "role": "admin"})
    assert stop2["status"] == "completed" and stop2["stop_reason"] == "manual"
    res = verify_run(storage, run2, reconcile=True)
    assert res["ok"] is True, res
    archive_after = storage.query(
        "SELECT candidate_id, rank, fitness FROM archive WHERE run_id=? ORDER BY rank", (run2,)
    )
    assert archive_after == archive_before
    tail = [e["kind"] for e in storage.ledger.read_events(run2)[-2:]]
    assert tail == ["run.stopped", "run.ended"]


def test_team_one_self_verification_is_flagged(storage: Storage, tasks_dir: Path):
    store = BoardStore(storage, tasks_dir)
    cfg = mock_config_for("tiny", tasks_dir, team=1, evals=10)
    run_id = store.create_run("tiny", cfg)["run_id"]
    e = _claim(store, run_id, "w-0", "evaluate")
    _record_eval(store, run_id, e, "w-0", 30.0)
    v = _claim(store, run_id, "w-0", "verify")
    assert v is not None
    verdict = _record_verdict(store, run_id, v, "w-0", 30.0)
    assert verdict["verdict"] == "pass" and verdict["self_verified"] is True
    ver_events = [ev for ev in storage.ledger.read_events(run_id) if ev["kind"] == "verification.verdict"]
    assert ver_events[-1]["payload"]["self_verified"] is True
