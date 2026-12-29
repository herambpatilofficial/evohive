"""Capability token tests: signatures, scopes, expiry, revocation, replay, forgery."""

from __future__ import annotations

import time

import pytest
from evohive.common.storage import Storage
from evohive.identity.tokens import AuthError, TokenManager, worker_scopes


@pytest.fixture
def manager(tmp_path):
    return TokenManager(Storage(tmp_path / "home"))


def test_issue_and_verify_worker_token(manager):
    issued = manager.issue("r-aaaa", "w-1", "mutator", worker_scopes("mutator"), ttl_s=60)
    claims = manager.verify(issued["token"], required_scope="board:state", run_id="r-aaaa")
    assert claims["worker_id"] == "w-1"
    assert claims["run_id"] == "r-aaaa"
    assert claims["jti"] == issued["token_id"]
    assert "model:call:mutator" in claims["scopes"]
    assert "admin" not in claims["scopes"]
    assert claims["exp"] - claims["iat"] == pytest.approx(60.0)


def test_missing_and_malformed_tokens(manager):
    with pytest.raises(AuthError) as e:
        manager.verify("")
    assert e.value.status_code == 401
    with pytest.raises(AuthError) as e:
        manager.verify("not.a.token")
    assert e.value.status_code == 401


def test_forged_signature_rejected(manager):
    token = manager.issue("r-aaaa", "w-1", "mutator", ["board:state"], ttl_s=60)["token"]
    forged = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
    with pytest.raises(AuthError) as e:
        manager.verify(forged)
    assert e.value.status_code == 401
    assert e.value.reason in ("bad_signature", "malformed_token")


def test_expired_token_rejected(manager):
    token = manager.issue("r-aaaa", "w-1", "mutator", ["board:state"], ttl_s=0.05)["token"]
    time.sleep(0.1)
    with pytest.raises(AuthError) as e:
        manager.verify(token)
    assert e.value.status_code == 401 and e.value.reason == "token_expired"
    # A token explicitly issued in the past is rejected with an injected clock as well.
    old = manager.issue("r-aaaa", "w-1", "mutator", ["board:state"], ttl_s=10, now=time.time() - 100)["token"]
    with pytest.raises(AuthError) as e2:
        manager.verify(old)
    assert e2.value.reason == "token_expired"


def test_revoked_token_replay_rejected(manager):
    issued = manager.issue("r-aaaa", "w-1", "mutator", ["board:state"], ttl_s=60)
    manager.revoke(issued["token_id"], issued["expires_at"])
    for _ in range(2):
        with pytest.raises(AuthError) as e:
            manager.verify(issued["token"])
        assert e.value.status_code == 401 and e.value.reason == "token_revoked"


def test_scope_and_run_boundaries(manager):
    token = manager.issue("r-aaaa", "w-1", "mutator", worker_scopes("mutator"), ttl_s=60)["token"]
    with pytest.raises(AuthError) as e:
        manager.verify(token, required_scope="admin")
    assert e.value.status_code == 403 and e.value.reason == "insufficient_scope"
    with pytest.raises(AuthError) as e:
        manager.verify(token, required_scope="board:state", run_id="r-bbbb")
    assert e.value.status_code == 403 and e.value.reason == "run_scope_mismatch"
    with pytest.raises(AuthError) as e:
        manager.verify(token, required_scope="model:call:recombiner")
    assert e.value.status_code == 403


def test_admin_token_is_persistent_and_not_worker_scope(manager, tmp_path):
    token = manager.ensure_admin_token()
    claims = manager.verify(token, required_scope="admin")
    assert claims["role"] == "admin" and claims["scopes"] == ["admin"]
    # Admin token can pass any specific scope, but worker tokens cannot pass admin.
    assert manager.verify(token, required_scope="board:state", run_id="r-any")["run_id"] == "*"
    assert manager.ensure_admin_token() == token
    path = tmp_path / "home" / "admin.token"
    assert path.is_file()
    # A fresh manager on the same home loads the same signing key.
    assert (
        TokenManager(Storage(tmp_path / "home")).verify(token, required_scope="admin")["token_id"] == claims["token_id"]
    )


def test_unknown_scope_rejected(manager):
    with pytest.raises(ValueError):
        manager.issue("r-aaaa", "w-1", "mutator", ["root:everything"], ttl_s=60)
