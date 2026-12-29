"""FastAPI identity service."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Header
from pydantic import BaseModel, Field

from evohive.common.http_auth import require_auth
from evohive.common.storage import Storage

from .tokens import AuthError, TokenManager


class IssueRequest(BaseModel):
    run_id: str
    worker_id: str | None = None
    role: str = "worker"
    scopes: list[str] = Field(default_factory=list)
    ttl_s: float = 900


class VerifyRequest(BaseModel):
    token: str
    required_scope: str | None = None
    run_id: str | None = None


class RevokeRequest(BaseModel):
    token_id: str | None = None
    token: str | None = None


def create_app(storage: Storage, tasks_dir: str | None = None, **_: Any) -> FastAPI:
    app = FastAPI(title="EvoHive Identity", version="0.1.0")
    manager = TokenManager(storage)
    # Generate (or reuse) the persistent admin token at init; compose binds this home directory to the host.
    manager.ensure_admin_token()

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "identity", "key_loaded": True}

    @app.post("/tokens")
    def tokens(req: IssueRequest, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = require_auth(storage, manager, authorization, "admin", action="identity.issue")
        if denied:
            return denied
        try:
            issued = manager.issue(
                run_id=req.run_id,
                worker_id=req.worker_id,
                role=req.role,
                scopes=req.scopes,
                ttl_s=req.ttl_s,
            )
        except ValueError as exc:
            return {"error": str(exc)}
        return {"token": issued["token"], "token_id": issued["token_id"], "expires_at": issued["expires_at"]}

    @app.post("/verify")
    def verify(req: VerifyRequest) -> dict[str, Any]:
        try:
            claims = manager.verify(req.token, required_scope=req.required_scope, run_id=req.run_id)
            return {"ok": True, "claims": claims}
        except AuthError as exc:
            return {"ok": False, "status": exc.status_code, "reason": exc.reason, "claims": exc.claims}

    @app.post("/revoke")
    def revoke(req: RevokeRequest, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = require_auth(storage, manager, authorization, "admin", action="identity.revoke")
        if denied:
            return denied
        token_id = req.token_id
        exp = None
        if req.token:
            try:
                decoded = manager.verify(req.token)
                token_id = decoded["jti"]
                exp = decoded["exp"]
            except AuthError as exc:
                token_id = token_id or exc.claims.get("jti")
                exp = exc.claims.get("exp")
        if not token_id:
            return {"revoked": False, "error": "token_id or token required"}
        manager.revoke(token_id, exp)
        storage.ledger.append(
            "_system",
            "token.revoked",
            {"token_id": token_id, "by_token_id": claims.get("token_id")},
            actor={"worker_id": "admin", "token_id": claims.get("token_id"), "role": "admin"},
        )
        return {"revoked": True, "token_id": token_id}

    return app
