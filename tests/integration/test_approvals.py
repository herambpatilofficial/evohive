"""Ask-policy approvals: request/grant extends budget, deny leaves it unchanged, actions are ledgered."""

from __future__ import annotations

import json
from pathlib import Path

from evohive.board.store import BoardStore
from evohive.common.storage import Storage
from evohive.ledger.audit import verify_run

from tests.conftest import mock_config_for


def test_approval_request_grant_extends_budget_and_deny_is_noop(tmp_path: Path, tasks_dir: Path):
    storage = Storage(tmp_path / "home", tasks_dir)
    store = BoardStore(storage, tasks_dir)
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=4, tokens=10000)
    run_id = store.create_run("tiny", cfg)["run_id"]
    before = json.loads(storage.query_one("SELECT config_json FROM runs WHERE run_id=?", (run_id,))["config_json"])[
        "budget"
    ]
    # Worker asks for a budget extension (ask policy).
    req = store.request_approval(
        run_id,
        {"action": "extend_budget", "args": {"tokens": 5000, "evals": 2, "time_seconds": 60}},
        requested_by="w-ask",
    )
    assert req["status"] == "pending" and req["action"] == "extend_budget"
    approvals = store.list_approvals(run_id)
    assert len(approvals) == 1 and approvals[0]["id"] == req["id"]
    events = storage.ledger.read_events(run_id)
    assert any(e["kind"] == "approval.requested" and e["payload"]["approval_id"] == req["id"] for e in events)
    assert any(
        e["kind"] == "policy.decision"
        and e["payload"]["decision"] == "ask"
        and e["payload"]["action"] == "extend_budget"
        for e in events
    )
    # Grant: budget counters are extended, status granted, ledger records it; run stays running.
    granted = store.decide_approval(run_id, req["id"], "granted", decided_by="human-admin")
    assert granted["status"] == "granted" and granted["decided_by"] == "human-admin"
    after = json.loads(storage.query_one("SELECT config_json FROM runs WHERE run_id=?", (run_id,))["config_json"])[
        "budget"
    ]
    assert after["tokens"] == before["tokens"] + 5000
    assert after["evals"] == before["evals"] + 2
    assert after["time_seconds"] == before["time_seconds"] + 60
    events = storage.ledger.read_events(run_id)
    assert any(e["kind"] == "approval.granted" and e["payload"]["approval_id"] == req["id"] for e in events)
    assert any(e["kind"] == "budget.updated" and e["payload"].get("reason") == "approval_granted" for e in events)
    # A second request is denied: budget unchanged, approval.denied logged.
    req2 = store.request_approval(run_id, {"action": "extend_budget", "args": {"tokens": 99999}}, requested_by="w-ask")
    denied = store.decide_approval(run_id, req2["id"], "denied", decided_by="human-admin")
    assert denied["status"] == "denied"
    still = json.loads(storage.query_one("SELECT config_json FROM runs WHERE run_id=?", (run_id,))["config_json"])[
        "budget"
    ]
    assert still == after
    events = storage.ledger.read_events(run_id)
    assert any(e["kind"] == "approval.denied" and e["payload"]["approval_id"] == req2["id"] for e in events)
    # Deciding an already-decided approval is a conflict, not a silent overwrite.
    import pytest
    from evohive.board.store import BoardError

    with pytest.raises(BoardError) as exc:
        store.decide_approval(run_id, req2["id"], "granted")
    assert exc.value.status_code == 409
    # Stop the run and verify chain + DB reconciliation after the config edit.
    store.stop(run_id)
    result = verify_run(storage, run_id, reconcile=True)
    assert result["ok"] is True, result
