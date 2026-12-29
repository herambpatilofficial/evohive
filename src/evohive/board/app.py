"""FastAPI board service."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from evohive.common.http_auth import require_auth
from evohive.common.storage import Storage
from evohive.identity.tokens import TokenManager

from .store import BoardError, BoardStore


def _err(exc: BoardError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {"type": exc.reason, "message": exc.detail},
            **(exc.extra if isinstance(exc.extra, dict) else {}),
        },
    )


def create_app(storage: Storage, tasks_dir: str | None = None, **_: Any) -> FastAPI:
    app = FastAPI(title="EvoHive Board", version="0.1.0")
    store = BoardStore(storage, tasks_dir)
    manager = TokenManager(storage)

    def auth(
        authorization: str | None, scope: str, run_id: str | None = None, action: str = ""
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        return require_auth(storage, manager, authorization, scope, run_id=run_id, action=action or "board.request")

    def actor(claims: dict[str, Any], worker_id: str | None = None) -> dict[str, Any]:
        return {
            "worker_id": worker_id if worker_id is not None else claims.get("worker_id"),
            "token_id": claims.get("token_id"),
            "role": claims.get("role"),
        }

    def worker_id_from(claims: dict[str, Any], requested: str | None = None) -> tuple[str | None, JSONResponse | None]:
        if "admin" in claims.get("scopes", []):
            return requested or claims.get("worker_id") or "admin", None
        wid = claims.get("worker_id")
        if requested and wid and requested != wid:
            return None, JSONResponse(
                status_code=403,
                content={"error": {"type": "worker_identity_mismatch", "reason": "token bound to a different worker"}},
            )
        return wid, None

    # ------------------------------------------------------------------ health
    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            storage.query_one("SELECT 1 AS x")
            return {"ok": True, "service": "board", "runs": len(store.list_runs())}
        except Exception as exc:
            return {"ok": False, "service": "board", "error": str(exc)}

    # -------------------------------------------------------------------- runs
    @app.post("/runs")
    def create_run(req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "admin", action="run.create")
        if denied:
            return denied
        try:
            return store.create_run(req.get("task", ""), req.get("config") or {}, actor=actor(claims))
        except BoardError as exc:
            return _err(exc)
        except (FileNotFoundError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"error": {"type": "invalid_run", "message": str(exc)}})

    @app.get("/runs")
    def list_runs(authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "admin", action="run.list")
        if denied:
            return denied
        return {"runs": store.list_runs()}

    @app.get("/runs/{run_id}/state")
    def run_state(run_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "run.state")
        if denied:
            return denied
        try:
            wid = claims.get("worker_id") if "admin" not in claims.get("scopes", []) else None
            return store.state(run_id, wid)
        except BoardError as exc:
            return _err(exc)

    @app.get("/runs/{run_id}/context")
    def run_context(run_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "run.context")
        if denied:
            return denied
        try:
            run = store.get_run(run_id)
            return json.loads(run["task_json"])
        except BoardError as exc:
            return _err(exc)

    @app.get("/runs/{run_id}/archive")
    def run_archive(run_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "run.archive")
        if denied:
            return denied
        try:
            return {"run_id": run_id, "archive": store.archive(run_id)}
        except BoardError as exc:
            return _err(exc)

    @app.get("/runs/{run_id}/budget")
    def run_budget(run_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "run.budget")
        if denied:
            return denied
        try:
            return store.state(run_id, claims.get("worker_id"))["budget"]
        except BoardError as exc:
            return _err(exc)

    @app.get("/runs/{run_id}/candidates")
    def list_candidates(run_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "candidate.list")
        if denied:
            return denied
        try:
            return {"run_id": run_id, "candidates": store.list_candidates(run_id)}
        except BoardError as exc:
            return _err(exc)

    @app.get("/runs/{run_id}/candidates/{candidate_id}")
    def candidate_detail(run_id: str, candidate_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "candidate.read")
        if denied:
            return denied
        try:
            return store.candidate_detail(candidate_id, run_id)
        except BoardError as exc:
            return _err(exc)

    @app.get("/candidates/{candidate_id}")
    def candidate_detail_admin(candidate_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "admin", action="candidate.read")
        if denied:
            return denied
        try:
            return store.candidate_detail(candidate_id)
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/stop")
    def stop_run(run_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "admin", run_id, "run.stop")
        if denied:
            return denied
        try:
            return store.stop(run_id, actor=actor(claims))
        except BoardError as exc:
            return _err(exc)

    # ----------------------------------------------------------------- workers
    @app.post("/runs/{run_id}/workers/register")
    def register_worker(
        run_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:heartbeat", run_id, "worker.register")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.register_worker(
                run_id,
                str(wid),
                str(req.get("role") or claims.get("role")),
                req.get("model"),
                actor=actor(claims, str(wid)),
            )
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/workers/{worker_id}/heartbeat")
    def worker_heartbeat(run_id: str, worker_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "board:heartbeat", run_id, "worker.heartbeat")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, worker_id)
        if werr:
            return werr
        try:
            return store.worker_heartbeat(run_id, str(wid), actor=actor(claims, str(wid)))
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/workers/{worker_id}/retire")
    def retire_worker(
        run_id: str,
        worker_id: str,
        req: dict[str, Any] = Body(default={}),
        authorization: str | None = Header(default=None),
    ) -> Any:
        claims, denied = auth(authorization, "board:heartbeat", run_id, "worker.retire")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, worker_id)
        if werr:
            return werr
        try:
            return store.retire_worker(
                run_id, str(wid), str(req.get("reason") or "done"), actor=actor(claims, str(wid))
            )
        except BoardError as exc:
            return _err(exc)

    # -------------------------------------------------------------------- work
    @app.post("/runs/{run_id}/work/claim")
    def claim_work(
        run_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:claim", run_id, "work.claim")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            lease = store.claim(run_id, str(wid), str(req.get("kind") or ""), actor=actor(claims, str(wid)))
        except BoardError as exc:
            return _err(exc)
        if lease is None:
            return Response(status_code=204)
        return lease

    def _lease_run(lease_id: str) -> str:
        row = storage.query_one("SELECT run_id FROM leases WHERE lease_id=?", (lease_id,))
        return row["run_id"] if row else "_system"

    @app.post("/work/{lease_id}/heartbeat")
    def lease_heartbeat(
        lease_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        run_id = _lease_run(lease_id)
        claims, denied = auth(authorization, "board:heartbeat", run_id, "lease.heartbeat")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.heartbeat(lease_id, req.get("fencing_seq"), str(wid), actor=actor(claims, str(wid)))
        except BoardError as exc:
            return _err(exc)

    @app.post("/work/{lease_id}/complete")
    def lease_complete(
        lease_id: str, req: dict[str, Any] = Body(default={}), authorization: str | None = Header(default=None)
    ) -> Any:
        run_id = _lease_run(lease_id)
        claims, denied = auth(authorization, "board:heartbeat", run_id, "lease.complete")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.complete_lease(
                lease_id, req.get("fencing_seq"), str(wid), req.get("result"), actor=actor(claims, str(wid))
            )
        except BoardError as exc:
            return _err(exc)

    @app.post("/work/{lease_id}/release")
    def lease_release(
        lease_id: str, req: dict[str, Any] = Body(default={}), authorization: str | None = Header(default=None)
    ) -> Any:
        run_id = _lease_run(lease_id)
        claims, denied = auth(authorization, "board:heartbeat", run_id, "lease.release")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.release(
                lease_id,
                req.get("fencing_seq"),
                str(wid),
                actor=actor(claims, str(wid)),
                reason=str(req.get("reason") or "released"),
            )
        except BoardError as exc:
            return _err(exc)

    @app.post("/work/{lease_id}/fail")
    def lease_fail(
        lease_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        run_id = _lease_run(lease_id)
        claims, denied = auth(authorization, "board:heartbeat", run_id, "lease.fail")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.fail_work(
                lease_id,
                req.get("fencing_seq"),
                str(wid),
                str(req.get("error_class") or "tool_error"),
                str(req.get("error") or "unknown error"),
                bool(req.get("retryable", True)),
                actor=actor(claims, str(wid)),
            )
        except BoardError as exc:
            return _err(exc)

    # -------------------------------------------------------------- candidates
    @app.post("/runs/{run_id}/candidates")
    def propose_candidate(
        run_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:candidate:propose", run_id, "candidate.propose")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            result = store.propose_candidate(run_id, str(wid), req, actor=actor(claims, str(wid)))
            return JSONResponse(status_code=201, content=result)
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/candidates/{candidate_id}/evaluation")
    def record_evaluation(
        run_id: str,
        candidate_id: str,
        req: dict[str, Any] = Body(...),
        authorization: str | None = Header(default=None),
    ) -> Any:
        claims, denied = auth(authorization, "board:evaluation:post", run_id, "evaluation.record")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.record_evaluation(run_id, candidate_id, str(wid), req, actor=actor(claims, str(wid)))
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/candidates/{candidate_id}/verdict")
    def record_verdict(
        run_id: str,
        candidate_id: str,
        req: dict[str, Any] = Body(...),
        authorization: str | None = Header(default=None),
    ) -> Any:
        claims, denied = auth(authorization, "board:verdict:post", run_id, "verification.verdict")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.record_verdict(run_id, candidate_id, str(wid), req, actor=actor(claims, str(wid)))
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/candidates/{candidate_id}/select")
    def record_select(
        run_id: str,
        candidate_id: str,
        req: dict[str, Any] = Body(...),
        authorization: str | None = Header(default=None),
    ) -> Any:
        claims, denied = auth(authorization, "board:select", run_id, "selection")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.record_selection(run_id, candidate_id, str(wid), req, actor=actor(claims, str(wid)))
        except BoardError as exc:
            return _err(exc)

    # ------------------------------------------------------------- knowledge/memory
    @app.get("/runs/{run_id}/knowledge")
    def list_knowledge(
        run_id: str, q: str | None = Query(default=None), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:knowledge:read", run_id, "knowledge.read")
        if denied:
            return denied
        try:
            store.get_run(run_id)
            return {"run_id": run_id, "entries": store.search_knowledge(run_id, q, limit=50)}
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/knowledge")
    def post_knowledge(
        run_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:knowledge:write", run_id, "knowledge.post")
        if denied:
            return denied
        is_admin = "admin" in claims.get("scopes", [])
        taint = "trusted" if (is_admin and req.get("taint", "trusted") == "trusted") else "untrusted"
        try:
            return JSONResponse(
                status_code=201,
                content=store.add_knowledge(run_id, req, taint, claims.get("worker_id") or claims.get("role")),
            )
        except BoardError as exc:
            return _err(exc)

    @app.get("/runs/{run_id}/memory")
    def list_memory(
        run_id: str, q: str | None = Query(default=None), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:memory:read", run_id, "memory.read")
        if denied:
            return denied
        try:
            store.get_run(run_id)
            return {"run_id": run_id, "entries": store.search_memory(run_id, q, limit=50)}
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/memory")
    def post_memory(
        run_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:memory:write", run_id, "memory.post")
        if denied:
            return denied
        is_admin = "admin" in claims.get("scopes", [])
        taint = "trusted" if (is_admin and req.get("taint", "untrusted") == "trusted") else "untrusted"
        try:
            return JSONResponse(
                status_code=201,
                content=store.add_memory(run_id, req, taint, claims.get("worker_id") or claims.get("role")),
            )
        except BoardError as exc:
            return _err(exc)

    # -------------------------------------------------------------- policy/approvals
    @app.post("/runs/{run_id}/policy/decision")
    def policy_decision(
        run_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "policy.decision")
        if denied:
            return denied
        wid, werr = worker_id_from(claims, req.get("worker_id"))
        if werr:
            return werr
        try:
            return store.log_policy_decision(run_id, req, actor(claims, str(wid)))
        except BoardError as exc:
            return _err(exc)

    @app.post("/runs/{run_id}/approvals")
    def request_approval(
        run_id: str, req: dict[str, Any] = Body(...), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "board:state", run_id, "approval.request")
        if denied:
            return denied
        try:
            return JSONResponse(
                status_code=201, content=store.request_approval(run_id, req, claims.get("worker_id") or "admin")
            )
        except BoardError as exc:
            return _err(exc)

    @app.get("/approvals")
    def approvals_all(
        run_id: str | None = Query(default=None), authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "admin", action="approval.list")
        if denied:
            return denied
        return {"approvals": store.list_approvals(run_id)}

    @app.get("/runs/{run_id}/approvals")
    def approvals_run(run_id: str, authorization: str | None = Header(default=None)) -> Any:
        claims, denied = auth(authorization, "admin", run_id, "approval.list")
        if denied:
            return denied
        return {"approvals": store.list_approvals(run_id)}

    @app.post("/runs/{run_id}/approvals/{approval_id}/{decision}")
    def decide_approval(
        run_id: str, approval_id: str, decision: str, authorization: str | None = Header(default=None)
    ) -> Any:
        claims, denied = auth(authorization, "admin", run_id, "approval.decide")
        if denied:
            return denied
        if decision not in ("grant", "deny"):
            return JSONResponse(status_code=400, content={"error": {"type": "invalid_decision"}})
        try:
            return store.decide_approval(
                run_id, approval_id, "granted" if decision == "grant" else "denied", claims.get("worker_id") or "admin"
            )
        except BoardError as exc:
            return _err(exc)

    # ---------------------------------------------------------------------- SSE
    @app.get("/runs/{run_id}/notices")
    async def notices(
        run_id: str,
        request: Request,
        after_seq: int = 0,
        token: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
    ) -> Any:
        auth_header = authorization or (f"Bearer {token}" if token else None)
        claims, denied = auth(auth_header, "board:state", run_id, "run.notices")
        if denied:
            return denied

        async def stream():
            seq = after_seq
            last_keepalive = time.time()
            while True:
                if await request.is_disconnected():
                    break
                events = storage.ledger.events_after(run_id, seq, limit=100)
                for ev in events:
                    seq = int(ev["seq"])
                    yield f"event: {ev['kind']}\ndata: {json.dumps({'seq': seq, 'kind': ev['kind'], 'ts': ev['ts']})}\n\n"
                state = store.get_run(run_id)
                if state["status"] != "running" and not events:
                    yield "event: end\ndata: {}\n\n"
                    break
                if time.time() - last_keepalive > 1.0:
                    last_keepalive = time.time()
                    yield ": keepalive\n\n"
                await asyncio.sleep(0.25)

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app
