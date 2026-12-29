"""FastAPI workspace service exposing the CAS (optional git mirror lives in workspace/git_mirror.py)."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from evohive.common.http_auth import require_auth
from evohive.common.storage import Storage
from evohive.identity.tokens import TokenManager

from .cas import BlobStore


class BlobRequest(BaseModel):
    content: str
    encoding: str = "utf-8"


def create_app(storage: Storage, tasks_dir: str | None = None, **_: Any) -> FastAPI:
    app = FastAPI(title="EvoHive Workspace", version="0.1.0")
    blobs = BlobStore(storage)
    manager = TokenManager(storage)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "workspace"}

    @app.post("/blobs")
    def put_blob(req: BlobRequest, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = require_auth(
            storage, manager, authorization, "workspace:blob:write", action="workspace.blob.write"
        )
        if denied:
            return denied
        try:
            data = req.content.encode("utf-8") if req.encoding == "utf-8" else bytes.fromhex(req.content)
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "invalid encoding"})
        sha = blobs.put(data)
        run_id = claims.get("run_id") or "_system"
        if run_id == "*":
            run_id = "_system"
        try:
            storage.ledger.append(
                run_id,
                "tool.call",
                {
                    "tool": "workspace.blob.write",
                    "sha256": sha,
                    "size": len(data),
                    "actor_token_id": claims.get("token_id"),
                },
                actor={
                    "worker_id": claims.get("worker_id"),
                    "token_id": claims.get("token_id"),
                    "role": claims.get("role"),
                },
                task_id="workspace",
            )
        except Exception:
            pass
        return {"sha256": sha, "size": len(data)}

    @app.get("/blobs/{sha256}")
    def get_blob(sha256: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = require_auth(
            storage, manager, authorization, "workspace:blob:read", action="workspace.blob.read"
        )
        if denied:
            return denied
        try:
            data = blobs.get(sha256)
        except (ValueError, FileNotFoundError):
            return JSONResponse(status_code=404, content={"error": "blob not found"})
        return Response(content=data, media_type="text/plain; charset=utf-8")

    return app
