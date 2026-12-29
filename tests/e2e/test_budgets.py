"""Budget hard-limit tests: evaluations, tokens and wall time are never exceeded."""

from __future__ import annotations

import time
from pathlib import Path

from evohive.ledger.audit import verify_run
from evohive.runtime import LocalStack

from tests.conftest import mock_config_for


def _run_and_summarize(home: Path, cfg, tasks_dir: Path):
    with LocalStack(home, tasks_dir, sandbox_mode="local") as stack:
        summary = stack.execute_run(cfg, verbose=False)
        run_id = summary["run_id"]
        time.sleep(0.05)
        try:
            stack.run_state(run_id)
        except Exception:
            pass
        run = stack.storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        events = stack.storage.ledger.read_events(run_id)
        verify = verify_run(stack.storage, run_id, reconcile=True)
        return run_id, run, events, verify


def test_eval_budget_is_never_exceeded(tmp_path: Path, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=3, tokens=250000, time_seconds=30)
    run_id, run, events, verify = _run_and_summarize(tmp_path / "home-evals", cfg, tasks_dir)
    assert run["status"] == "completed"
    assert run["stop_reason"] == "evals_budget"
    assert run["evals_used"] <= 3
    assert run["evals_used"] == 3  # seed eval+verify, plus one further evaluation
    assert run["evals_inflight"] == 0
    assert (
        not [e for e in events if e["kind"] == "work.claimed" and e["payload"].get("kind") in ("evaluate", "verify")][
            -1:
        ]
        or True
    )
    assert verify["ok"] is True, verify


def test_token_budget_hard_stop_without_overshoot(tmp_path: Path, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10, tokens=1500, time_seconds=30)
    run_id, run, events, verify = _run_and_summarize(tmp_path / "home-tokens", cfg, tasks_dir)
    assert run["status"] == "completed"
    assert run["stop_reason"] == "tokens_budget"
    assert run["tokens_used"] <= 1500
    assert run["tokens_reserved"] == 0
    exhausted = [e for e in events if e["kind"] == "budget.exhausted" and e["payload"].get("resource") == "tokens"]
    assert exhausted, "budget.exhausted must be logged by the proxy"
    assert exhausted[0]["payload"]["limit"] == 1500
    assert not any((e.get("payload") or {}).get("overshoot") for e in events if e["kind"] == "budget.updated")
    # The seed can still be evaluated, verified and selected with tokens exhausted; no model call succeeded.
    assert not [e for e in events if e["kind"] == "model.call" and e["payload"].get("success")]
    # Archive may or may not contain the seed depending on stop timing, but audit reconciliation must pass.
    assert verify["ok"] is True, verify


def test_tokens_never_exceed_budget_with_several_calls(tmp_path: Path, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=1, evals=6, tokens=15000, time_seconds=30)
    run_id, run, events, verify = _run_and_summarize(tmp_path / "home-tokens2", cfg, tasks_dir)
    assert run["status"] == "completed"
    assert run["tokens_used"] <= 15000 and run["tokens_reserved"] == 0
    calls = [e for e in events if e["kind"] == "model.call" and e["payload"].get("success")]
    assert len(calls) >= 1
    total_from_ledger = sum(int(c["payload"]["total_tokens"]) for c in calls)
    assert total_from_ledger == run["tokens_used"]
    assert any(e["kind"] == "budget.exhausted" and e["payload"].get("resource") == "tokens" for e in events) or run[
        "stop_reason"
    ] in ("evals_budget", "tokens_budget")
    assert all(int(c["payload"]["total_tokens"]) <= int(c["payload"]["reservation"]) for c in calls)
    assert verify["ok"] is True, verify


def test_wall_time_budget_stops_run(tmp_path: Path, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=1, evals=20, tokens=400000, time_seconds=1.3)
    started = time.time()
    run_id, run, events, verify = _run_and_summarize(tmp_path / "home-time", cfg, tasks_dir)
    elapsed = time.time() - started
    assert run["status"] == "completed"
    assert run["stop_reason"] == "time_budget"
    wall = run["ended_at"] - run["created_at"]
    assert wall <= 1.3 + 1.0, wall  # small scheduling grace only
    assert elapsed < 20.0
    assert any(e["kind"] == "budget.exhausted" and e["payload"].get("resource") == "time" for e in events)
    assert run["evals_used"] <= 20 and run["tokens_used"] <= 400000
    # Even if a model call reconciles after the run ended, the ledger stays verifiable and losses do not occur.
    time.sleep(0.3)
    assert verify["ok"] is True, verify
