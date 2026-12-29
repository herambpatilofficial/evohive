"""Crash-recovery test: a worker dies holding a lease; its lease expires, peers reclaim the work and the run completes."""

from __future__ import annotations

import time
from pathlib import Path

import httpx
from evohive.ledger.audit import verify_run
from evohive.ledger.ledger import Ledger
from evohive.runtime import LocalStack

from tests.conftest import mock_config_for


def test_dead_workers_lease_expires_is_reclaimed_and_run_completes(tmp_path: Path, tasks_dir: Path):
    home = tmp_path / "home"
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10, tokens=300000, time_seconds=60)
    cfg.worker.lease_ttl_s = 1.0
    cfg.worker.heartbeat_s = 0.3
    cfg.worker.poll_s = 0.03
    with LocalStack(home, tasks_dir, sandbox_mode="local") as stack:
        created = stack.create_run(cfg)
        run_id = created["run_id"]
        # A "dead" worker claims the seed evaluation lease and then never heartbeats or completes it.
        dead = stack.issue_worker_token(run_id, "w-dead-sim", "mutator", "mutator")
        claim = httpx.post(
            stack.urls["board"] + f"/runs/{run_id}/work/claim",
            headers={"Authorization": f"Bearer {dead['token']}"},
            json={"kind": "evaluate"},
            timeout=10.0,
        )
        assert claim.status_code == 200, claim.text
        dead_lease = claim.json()
        assert dead_lease["target_id"] == created["seed_candidate_id"]
        # Now start the two live workers while the dead lease is still active (unexpired, no heartbeats).
        task = stack.admin("GET", f"/runs/{run_id}/context", base="board")
        workers, threads = stack.start_workers(run_id, cfg, task, verbose=False)
        summary = stack.wait_workers(run_id, workers, threads, cfg)
        time.sleep(0.2)
        try:
            stack.run_state(run_id)
        except Exception:
            pass
        run = stack.storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        assert summary["status"] == "completed"
        assert run["status"] == "completed"
        assert run["evals_used"] <= 10
        events = stack.storage.ledger.read_events(run_id)
        expired = [
            e for e in events if e["kind"] == "lease.expired" and e["payload"].get("lease_id") == dead_lease["lease_id"]
        ]
        assert expired, "the dead worker's lease must expire and be logged"
        assert expired[0]["payload"]["worker_id"] == "w-dead-sim"
        assert expired[0]["payload"]["failure_class"] == "lease_expired"
        # The seed evaluation work item was reclaimed with a new lease/fencing token and completed by a live worker.
        reclaimed = [
            e
            for e in events
            if e["kind"] == "lease.reclaimed" and e["payload"].get("target_id") == created["seed_candidate_id"]
        ]
        assert reclaimed, "the expired seed evaluation must be reclaimed by a peer"
        assert reclaimed[0]["payload"]["fencing_seq"] > dead_lease["fencing_seq"]
        seed_leases = [
            e["payload"]
            for e in events
            if e["kind"] == "work.claimed"
            and e["payload"].get("target_id") == created["seed_candidate_id"]
            and e["payload"].get("kind") == "evaluate"
        ]
        assert len(seed_leases) == 2 and seed_leases[1]["fencing_seq"] > seed_leases[0]["fencing_seq"]
        # Archive non-empty, no duplicate candidate ids or duplicate selection of the same candidate.
        archive = stack.storage.query("SELECT candidate_id FROM archive WHERE run_id=? ORDER BY rank", (run_id,))
        assert len(archive) >= 1
        archive_ids = [a["candidate_id"] for a in archive]
        assert len(archive_ids) == len(set(archive_ids))
        selections = [e["payload"] for e in events if e["kind"] == "selection.made"]
        assert len({s["candidate_id"] for s in selections}) == len(selections)
        # Ledger chain + DB reconciliation pass after recovery; live workers retired cleanly.
        result = verify_run(stack.storage, run_id, reconcile=True)
        assert result["ok"] is True, result
        assert Ledger(stack.storage).verify(run_id)["ok"] is True
        retired = stack.storage.query(
            "SELECT worker_id, status FROM workers WHERE run_id=? ORDER BY worker_id", (run_id,)
        )
        assert len(retired) == 2 and all(w["status"] == "retired" for w in retired)
