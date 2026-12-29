"""Bearer-token authentication helpers for service endpoints."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from evohive.common.storage import Storage
from evohive.identity.tokens import AuthError, TokenManager


def _log_denial(
    storage: Storage,
    target_run: str | None,
    claims: dict[str, Any],
    action: str,
    scope: str,
    reason: str,
    status: int,
) -> None:
    run_id = target_run if target_run and target_run != "*" else (claims.get("run_id") or "_system")
    if run_id == "*":
        run_id = "_system"
    actor = {
        "worker_id": claims.get("worker_id"),
        "token_id": claims.get("token_id") or claims.get("jti"),
        "role": claims.get("role"),
    }
    try:
        storage.ledger.append(
            run_id,
            "policy.decision",
            {
                "decision": "deny",
                "action": action,
                "required_scope": scope,
                "reason": reason,
                "status": status,
                "token_run_id": claims.get("run_id"),
            },
            actor=actor,
            task_id="auth",
        )
    except Exception:
        pass


log_denial = _log_denial


def require_auth(
    storage: Storage,
    manager: TokenManager,
    authorization: str | None,
    scope: str,
    run_id: str | None = None,
    action: str = "http.request",
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Verify the bearer token, log every denial and return (claims, error_response)."""
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    try:
        claims = manager.verify(token, required_scope=scope, run_id=run_id)
        return claims, None
    except AuthError as exc:
        claims = exc.claims or TokenManager.decode_unverified(token)
        _log_denial(storage, run_id, claims, action, scope, exc.reason, exc.status_code)
        return None, JSONResponse(
            status_code=exc.status_code,
            content={"error": {"type": "auth_error", "reason": exc.reason, "required_scope": scope}},
        )
