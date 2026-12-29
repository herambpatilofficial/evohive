"""API capability-token boundaries: admin actions, cross-run reads, expired/revoked/forged tokens, model role scope."""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
from evohive.identity.tokens import worker_scopes
from evohive.ledger.ledger import Ledger
from evohive.runtime import LocalStack

from tests.conftest import mock_config_for


@pytest.fixture
def stack(tmp_path, tasks_dir):
    with LocalStack(tmp_path / "home", tasks_dir, sandbox_mode="local") as s:
        yield s


def _req(stack: LocalStack, method: str, base: str, path: str, token: str, payload=None) -> httpx.Response:
    return httpx.request(
        method, stack.urls[base] + path, json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=20.0
    )


def _denies(storage, run_id: str) -> list[dict]:
    return [
        e
        for e in storage.ledger.read_events(run_id)
        if e["kind"] == "policy.decision" and e["payload"].get("decision") == "deny"
    ]


def test_worker_cannot_call_admin_or_read_other_run(stack: LocalStack, tasks_dir: Path):
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=4)
    run_a = stack.create_run(cfg)["run_id"]
    run_b = stack.create_run(cfg)["run_id"]
    token = stack.issue_worker_token(run_a, "w-a", "mutator", "mutator")["token"]
    # Own-run reads are fine.
    assert _req(stack, "GET", "board", f"/runs/{run_a}/state", token).status_code == 200
    assert _req(stack, "GET", "board", f"/runs/{run_a}/archive", token).status_code == 200
    # Admin action on its own run: 403.
    r_stop = _req(stack, "POST", "board", f"/runs/{run_a}/stop", token, {})
    assert r_stop.status_code == 403
    assert r_stop.json()["error"]["reason"] == "insufficient_scope"
    # Cross-run reads: 403 on every run-scoped resource.
    for path in (
        f"/runs/{run_b}/state",
        f"/runs/{run_b}/archive",
        f"/runs/{run_b}/knowledge",
        f"/runs/{run_b}/candidates",
        f"/runs/{run_b}/budget",
    ):
        resp = _req(stack, "GET", "board", path, token)
        assert resp.status_code == 403, path
        assert resp.json()["error"]["reason"] == "run_scope_mismatch"
    # Creating runs and listing all approvals/runs require admin.
    assert _req(stack, "POST", "board", "/runs", token, {"task": "tiny", "config": cfg.snapshot()}).status_code == 403
    assert _req(stack, "GET", "board", f"/approvals?run_id={run_b}", token).status_code == 403
    assert _req(stack, "GET", "board", f"/runs/{run_b}/approvals", token).status_code == 403
    # Denials are logged with the token id (never the raw token) under the target run.
    den_b = _denies(stack.storage, run_b)
    assert len(den_b) >= 5
    assert all("token" not in str(e.get("actor", {})).lower() or "token_id" in e["actor"] for e in den_b)
    assert all(e["actor"]["worker_id"] == "w-a" and e["actor"]["token_id"] for e in den_b)
    den_a = _denies(stack.storage, run_a)
    assert any(e["payload"].get("action") == "run.stop" for e in den_a)
    # Run A was not stopped by the rejected admin call.
    assert stack.run_state(run_a)["status"] == "running"
    assert stack.run_state(run_b)["status"] == "running"
    # Ledger chain remains valid for both runs.
    ledger = Ledger(stack.storage)
    assert ledger.verify(run_a)["ok"] is True
    assert ledger.verify(run_b)["ok"] is True


def test_expired_revoked_and_forged_tokens_are_401_and_logged(stack: LocalStack, tasks_dir: Path):
    run_a = stack.create_run(mock_config_for("tiny", tasks_dir, team=1, evals=4))["run_id"]
    # Expired token.
    expired = stack.issue_worker_token(run_a, "w-expired", "mutator", "mutator", ttl_s=0.05)["token"]
    time.sleep(0.15)
    r1 = _req(stack, "GET", "board", f"/runs/{run_a}/state", expired)
    assert r1.status_code == 401 and r1.json()["error"]["reason"] == "token_expired"
    # Revoked token + replay.
    issued = stack.issue_worker_token(run_a, "w-revoked", "mutator", "mutator", ttl_s=60)
    rev = _req(stack, "POST", "identity", "/revoke", stack.admin_token, {"token": issued["token"]})
    assert rev.status_code == 200 and rev.json()["revoked"] is True
    for _ in range(2):
        r2 = _req(stack, "GET", "board", f"/runs/{run_a}/state", issued["token"])
        assert r2.status_code == 401 and r2.json()["error"]["reason"] == "token_revoked"
    # Forged signature.
    valid = stack.issue_worker_token(run_a, "w-valid", "mutator", "mutator", ttl_s=60)["token"]
    forged = valid[:-3] + ("abc" if not valid.endswith("abc") else "xyz")
    r3 = _req(stack, "GET", "board", f"/runs/{run_a}/state", forged)
    assert r3.status_code == 401
    assert r3.json()["error"]["reason"] in ("bad_signature", "malformed_token")
    # No authorization header.
    r4 = httpx.get(stack.urls["board"] + f"/runs/{run_a}/state", timeout=10.0)
    assert r4.status_code == 401 and r4.json()["error"]["reason"] == "missing_token"
    den = _denies(stack.storage, run_a)
    reasons = {e["payload"].get("reason") for e in den}
    assert {"token_expired", "token_revoked", "missing_token"} <= reasons


def test_worker_cannot_call_unscoped_model_role_or_proxy_as_admin(stack: LocalStack, tasks_dir: Path):
    run_id = stack.create_run(mock_config_for("tiny", tasks_dir, team=2, evals=4))["run_id"]
    token = stack.issue_worker_token(run_id, "w-model", "mutator", "mutator")["token"]
    # Mutator scope only: calling recombiner role is denied.
    resp = _req(
        stack,
        "POST",
        "proxy",
        "/v1/chat/completions",
        token,
        {"role": "recombiner", "model": "recombiner", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "insufficient_scope"
    assert any(
        e["payload"].get("action") == "model.call" and e["payload"].get("decision") == "deny"
        for e in _denies(stack.storage, run_id)
    )
    # Unknown role is rejected and logged.
    resp2 = _req(
        stack,
        "POST",
        "proxy",
        "/v1/chat/completions",
        token,
        {"model": "root", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp2.status_code == 400 and resp2.json()["error"]["type"] == "unknown_role"
    # Admin token has no run context and cannot burn a run's budget accidentally.
    resp3 = _req(
        stack,
        "POST",
        "proxy",
        "/v1/chat/completions",
        stack.admin_token,
        {"role": "mutator", "model": "mutator", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp3.status_code == 400 and resp3.json()["error"]["type"] == "run_context_required"
    # Wrong worker_id in body cannot impersonate a peer.
    wrong = _req(
        stack, "POST", "board", f"/runs/{run_id}/work/claim", token, {"kind": "select", "worker_id": "w-other"}
    )
    assert wrong.status_code == 403 and wrong.json()["error"]["type"] == "worker_identity_mismatch"


def test_evaluator_and_workspace_require_tokens(stack: LocalStack, tasks_dir: Path):
    run_id = stack.create_run(mock_config_for("tiny", tasks_dir, team=1, evals=4))["run_id"]
    token = stack.issue_worker_token(run_id, "w-eval", "mutator", "mutator")["token"]
    # Evaluator rejects anonymous / wrongly scoped tokens.
    anon = httpx.post(
        stack.urls["evaluator"] + "/eval",
        json={"run_id": run_id, "candidate_sha256": "0" * 64, "task": "tiny", "nonce": "n", "purpose": "evaluate"},
        timeout=10.0,
    )
    assert anon.status_code == 401
    limited = _req(
        stack,
        "POST",
        "identity",
        "/tokens",
        stack.admin_token,
        {"run_id": run_id, "worker_id": "w-board-only", "role": "mutator", "scopes": ["board:state"], "ttl_s": 60},
    )
    assert limited.status_code == 200
    only_board = limited.json()["token"]
    denied = _req(
        stack,
        "POST",
        "evaluator",
        "/eval",
        only_board,
        {"run_id": run_id, "candidate_sha256": "0" * 64, "task": "tiny", "nonce": "n", "purpose": "evaluate"},
    )
    assert denied.status_code == 403
    # Worker cannot call identity /tokens (admin only).
    assert (
        _req(
            stack,
            "POST",
            "identity",
            "/tokens",
            token,
            {"run_id": run_id, "worker_id": "w-x", "role": "mutator", "scopes": worker_scopes("mutator")},
        ).status_code
        == 403
    )
    # Candidate blob is not the evaluator source; workspace returns 404 for unknown blobs.
    r = _req(stack, "GET", "workspace", "/blobs/" + "0" * 64, token)
    assert r.status_code == 404
    # Evaluator exposes no source route.
    assert _req(stack, "GET", "evaluator", "/eval/source", token).status_code == 404
    assert _req(stack, "GET", "evaluator", "/tasks/tiny/evaluator/evaluator.py", token).status_code == 404
