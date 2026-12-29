"""FastAPI evaluator service. Workers never receive evaluator source or hidden tests."""

from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI, Header
from fastapi.responses import JSONResponse

from evohive.common.http_auth import require_auth
from evohive.common.storage import Storage
from evohive.identity.tokens import TokenManager

from .service import EvaluatorError, EvaluatorService


def create_app(storage: Storage, tasks_dir: str | None = None, sandbox_mode: str | None = None, **_: Any) -> FastAPI:
    app = FastAPI(title="EvoHive Evaluator", version="0.1.0")
    service = EvaluatorService(storage, tasks_dir, sandbox_mode)
    manager = TokenManager(storage)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "evaluator", "sandbox_mode": service.mode_label}

    @app.post("/eval")
    def evaluate(req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)) -> Any:
        run_id = str(req.get("run_id") or "")
        claims, denied = require_auth(storage, manager, authorization, "eval:run", run_id=run_id, action="eval.run")
        if denied:
            return denied
        try:
            actor = {
                "worker_id": claims.get("worker_id"),
                "token_id": claims.get("token_id"),
                "role": claims.get("role"),
            }
            return service.evaluate(
                run_id=run_id,
                task_name=str(req.get("task") or ""),
                candidate_sha256=str(req.get("candidate_sha256") or ""),
                nonce=str(req.get("nonce") or ""),
                purpose=str(req.get("purpose") or "evaluate"),
                actor=actor,
            )
        except EvaluatorError as exc:
            return JSONResponse(
                status_code=exc.status_code, content={"error": {"type": exc.reason, "message": exc.detail}}
            )
        except (FileNotFoundError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"error": {"type": "evaluator_error", "message": str(exc)}})
        except Exception as exc:
            return JSONResponse(status_code=500, content={"error": {"type": "evaluator_error", "message": str(exc)}})

    @app.get("/eval/cache/{eval_key}")
    def cache(eval_key: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = require_auth(storage, manager, authorization, "eval:run", action="eval.cache.read")
        if denied:
            return denied
        entry = service.cache_entry(eval_key)
        if not entry:
            return JSONResponse(status_code=404, content={"error": {"type": "cache_miss"}})
        return entry

    return app
