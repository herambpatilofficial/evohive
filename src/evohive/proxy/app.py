"""FastAPI OpenAI-compatible model proxy."""

from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI, Header
from fastapi.responses import JSONResponse

from evohive.common.http_auth import require_auth
from evohive.common.storage import Storage
from evohive.identity.tokens import TokenManager

from .service import ProxyError, ProxyService


def _error(status: int, error_type: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"error": {"message": message, "type": error_type, "code": error_type}}
    )


def create_app(storage: Storage, tasks_dir: str | None = None, **_: Any) -> FastAPI:
    app = FastAPI(title="EvoHive Proxy", version="0.1.0")
    service = ProxyService(storage)
    manager = TokenManager(storage)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "proxy"}

    @app.get("/v1/models")
    def models(authorization: str | None = Header(default=None)) -> Any:
        claims, denied = require_auth(storage, manager, authorization, None, action="proxy.models")
        if denied:
            return denied
        try:
            return service.models(claims)
        except ProxyError as exc:
            return _error(exc.status_code, exc.error_type, exc.message)

    @app.post("/v1/chat/completions")
    def chat_completions(req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)) -> Any:
        claims, denied = require_auth(storage, manager, authorization, None, action="model.call")
        if denied:
            return denied
        try:
            return service.chat(claims, req)
        except ProxyError as exc:
            return _error(exc.status_code, exc.error_type, exc.message)

    return app
