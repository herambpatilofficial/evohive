"""FastAPI + Jinja2 + vendored HTMX viewer. No external assets or CDNs."""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from evohive.board.store import BoardError, BoardStore
from evohive.common.config import repo_root
from evohive.common.storage import Storage
from evohive.common.util import canonical_json, sha256_text
from evohive.identity.tokens import TokenManager
from evohive.ledger.audit import export_report, report_markdown, verify_run
from evohive.ledger.ledger import Ledger
from evohive.ledger.lineage import build_lineage, lineage_mermaid

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _fmt_ts(value: Any) -> str:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return str(value or "-")


def _fmt_fit(value: Any, digits: int = 5) -> str:
    try:
        f = float(value)
        if not math.isfinite(f):
            return str(value)
        return f"{f:.{digits}g}"
    except Exception:
        return "-"


def _short(value: Any, n: int = 12) -> str:
    text = str(value or "")
    return text if len(text) <= n else text[:n] + "…"


templates.env.filters["ts"] = _fmt_ts
templates.env.filters["fit"] = _fmt_fit
templates.env.filters["short"] = _short


def _fitness_chart(candidates: list[dict[str, Any]], archive_ids: set[str]) -> dict[str, Any]:
    pts = [c for c in candidates if c.get("fitness") is not None and c.get("correct") is not False]
    if not pts:
        return {"has_data": False, "polyline": "", "points": [], "best_polyline": "", "width": 720, "height": 220}
    width, height, pad = 720, 220, 34
    gens = [int(c.get("generation") or 0) for c in pts]
    fits = [float(c["fitness"]) for c in pts]
    gmin, gmax = min(gens), max(gens)
    fmin, fmax = min(fits), max(fits)
    if gmax == gmin:
        gmax = gmin + 1
    if abs(fmax - fmin) < 1e-12:
        fmax = fmin + 1.0
        fmin = fmin - 1.0

    def xy(g: float, f: float) -> tuple[float, float]:
        x = pad + (g - gmin) / (gmax - gmin) * (width - 2 * pad)
        y = height - pad - (f - fmin) / (fmax - fmin) * (height - 2 * pad)
        return round(x, 2), round(y, 2)

    poly = []
    points = []
    best_poly = []
    best = -math.inf
    for c in sorted(pts, key=lambda c: (int(c.get("generation") or 0), float(c.get("created_at") or 0))):
        g, f = int(c.get("generation") or 0), float(c["fitness"])
        x, y = xy(g, f)
        poly.append(f"{x},{y}")
        best = max(best, f)
        bx, by = xy(g, best)
        best_poly.append(f"{bx},{by}")
        points.append(
            {
                "id": c["id"],
                "generation": g,
                "fitness": f,
                "x": x,
                "y": y,
                "elite": c["id"] in archive_ids,
                "status": c.get("status"),
            }
        )
    return {
        "has_data": True,
        "polyline": " ".join(poly),
        "best_polyline": " ".join(best_poly),
        "points": points,
        "width": width,
        "height": height,
        "pad": pad,
        "fmin": fmin,
        "fmax": fmax,
        "gmin": gmin,
        "gmax": gmax,
    }


def create_app(storage: Storage, tasks_dir: str | None = None, **_: Any) -> FastAPI:
    app = FastAPI(title="EvoHive Viewer", version="0.1.0")
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    store = BoardStore(storage, tasks_dir)
    manager = TokenManager(storage)
    admin_token = manager.ensure_admin_token()
    session_value = sha256_text("evohive-viewer-session|" + admin_token)

    def is_open() -> bool:
        return os.environ.get("EVOHIVE_VIEWER_OPEN", "1") not in ("0", "false", "False", "no")

    def authed(request: Request) -> bool:
        return is_open() or request.cookies.get("evohive_session") == session_value

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith("/static") or path in ("/health", "/login") or authed(request):
            return await call_next(request)
        return RedirectResponse(url="/login", status_code=303)

    def ctx(request: Request, run_id: str | None = None, **extra: Any) -> dict[str, Any]:
        runs = store.list_runs()
        active = next((r for r in runs if r["run_id"] == run_id), runs[0] if runs else None)
        return {
            "request": request,
            "runs": runs,
            "active_run": active,
            "run_id": run_id,
            "authed": authed(request),
            "open_mode": is_open(),
            **extra,
        }

    def render(request: Request, name: str, context: dict[str, Any], status_code: int = 200) -> HTMLResponse:
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    # ------------------------------------------------------------------- basics
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "viewer"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, token: str | None = None, next: str = "/") -> Response:
        if token is not None:
            try:
                manager.verify(token, required_scope="admin")
                resp = RedirectResponse(url=next if next.startswith("/") else "/", status_code=303)
                resp.set_cookie("evohive_session", session_value, httponly=True, samesite="lax")
                return resp
            except Exception:
                pass
        return render(
            request,
            "login.html",
            {"request": request, "error": "Invalid admin token" if token else None, "open_mode": is_open()},
        )

    @app.post("/login")
    def login_submit(request: Request, token: str = Form("")) -> Response:
        try:
            manager.verify(token.strip(), required_scope="admin")
        except Exception:
            return render(
                request,
                "login.html",
                {"request": request, "error": "Invalid admin token", "open_mode": is_open()},
                status_code=401,
            )
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie("evohive_session", session_value, httponly=True, samesite="lax")
        return resp

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> Response:
        runs = store.list_runs()
        if runs:
            return RedirectResponse(url=f"/runs/{runs[0]['run_id']}", status_code=303)
        return render(
            request, "overview.html", ctx(request, None, state=None, config={}, chart={"has_data": False}, archive=[])
        )

    # ---------------------------------------------------------------- overview
    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_overview(request: Request, run_id: str) -> Response:
        try:
            state = store.state(run_id)
            run = store.get_run(run_id)
            cfg = json.loads(run["config_json"])
            archive = store.archive(run_id)
            candidates = store.list_candidates(run_id)
        except BoardError:
            return render(
                request, "not_found.html", ctx(request, run_id, message=f"Run {run_id} not found"), status_code=404
            )
        archive_ids = {a["candidate_id"] for a in archive}
        chart = _fitness_chart(candidates, archive_ids)
        ledger = Ledger(storage)
        cps = ledger.read_checkpoints(run_id)
        b = state["budget"]
        bars = {
            "tokens": min(100.0, (b["tokens_used"] + b["tokens_reserved"]) / max(1, b["tokens"]) * 100.0),
            "evals": min(100.0, (b["evals_used"] + b["evals_inflight"]) / max(1, b["evals"]) * 100.0),
            "time": min(100.0, b["elapsed_s"] / max(0.001, b["time_seconds"]) * 100.0),
        }
        return render(
            request,
            "overview.html",
            ctx(
                request,
                run_id,
                state=state,
                config=cfg,
                chart=chart,
                archive=archive,
                bars=bars,
                checkpoints=cps,
                checkpoint_root=cps[-1].get("merkle_root") if cps else None,
                event_count=len(ledger.read_events(run_id)),
            ),
        )

    @app.post("/runs/{run_id}/stop")
    def run_stop(request: Request, run_id: str) -> Response:
        try:
            store.stop(run_id, actor={"worker_id": "viewer-admin", "role": "admin"})
        except BoardError:
            pass
        return RedirectResponse(url=f"/runs/{run_id}", status_code=303)

    # -------------------------------------------------------------- candidates
    @app.get("/runs/{run_id}/candidates", response_class=HTMLResponse)
    def candidates_page(request: Request, run_id: str, sort: str = "fitness", direction: str = "desc") -> Response:
        try:
            candidates = store.list_candidates(run_id)
            run = store.get_run(run_id)
        except BoardError:
            return render(
                request, "not_found.html", ctx(request, run_id, message=f"Run {run_id} not found"), status_code=404
            )
        keymap = {
            "fitness": "fitness",
            "generation": "generation",
            "status": "status",
            "novelty": "novelty_score",
            "created": "created_at",
        }
        key = keymap.get(sort, "fitness")

        def sort_key(c: dict[str, Any]):
            v = c.get(key)
            if v is None:
                return (1, 0.0, "")
            if isinstance(v, (int, float)):
                return (0, -float(v) if direction == "desc" else float(v), "")
            return (0, 0.0, str(v))

        candidates = sorted(candidates, key=sort_key)
        return render(
            request,
            "candidates.html",
            ctx(
                request,
                run_id,
                candidates=candidates,
                sort=sort,
                direction=direction,
                cfg=json.loads(run["config_json"]),
            ),
        )

    @app.get("/runs/{run_id}/candidates/{candidate_id}", response_class=HTMLResponse)
    def candidate_page(request: Request, run_id: str, candidate_id: str) -> Response:
        try:
            detail = store.candidate_detail(candidate_id, run_id)
        except BoardError:
            return render(
                request,
                "not_found.html",
                ctx(request, run_id, message=f"Candidate {candidate_id} not found"),
                status_code=404,
            )
        lineage = None
        try:
            lineage = build_lineage(storage, candidate_id)
        except Exception:
            pass
        return render(
            request,
            "candidate.html",
            ctx(
                request,
                run_id,
                detail=detail,
                cand=detail["candidate"],
                ev=detail["evaluation"],
                ver=detail["verification"],
                archive=detail["archive"],
                lineage=lineage,
                children=detail["children"],
            ),
        )

    @app.get("/candidates/{candidate_id}", response_class=HTMLResponse)
    def candidate_page_global(request: Request, candidate_id: str) -> Response:
        c = storage.query_one("SELECT run_id FROM candidates WHERE id=?", (candidate_id,))
        if not c:
            return render(
                request,
                "not_found.html",
                ctx(request, None, message=f"Candidate {candidate_id} not found"),
                status_code=404,
            )
        return candidate_page(request, c["run_id"], candidate_id)

    # ------------------------------------------------------------------ lineage
    def _lineage_ctx(run_id: str, candidate_id: str | None) -> dict[str, Any] | None:
        archive = store.archive(run_id)
        candidates = store.list_candidates(run_id)
        chosen = candidate_id
        if not chosen:
            if archive:
                chosen = archive[0]["candidate_id"]
            else:
                verified = [c for c in candidates if c.get("verification_verdict") == "pass"]
                chosen = verified[-1]["id"] if verified else (candidates[0]["id"] if candidates else None)
        if not chosen:
            return None
        try:
            lineage = build_lineage(storage, chosen)
        except Exception:
            return None
        return {
            "lineage": lineage,
            "mermaid": lineage_mermaid(lineage),
            "chosen": chosen,
            "archive": archive,
            "candidates": candidates,
        }

    @app.get("/runs/{run_id}/lineage", response_class=HTMLResponse)
    def lineage_page(request: Request, run_id: str, candidate: str | None = None) -> Response:
        try:
            store.get_run(run_id)
        except BoardError:
            return render(
                request, "not_found.html", ctx(request, run_id, message=f"Run {run_id} not found"), status_code=404
            )
        lctx = _lineage_ctx(run_id, candidate)
        return render(
            request,
            "lineage.html",
            ctx(
                request,
                run_id,
                **(lctx or {"lineage": None, "mermaid": "", "chosen": None, "archive": [], "candidates": []}),
            ),
        )

    @app.get("/api/lineage/{candidate_id}")
    def lineage_api(candidate_id: str) -> Response:
        try:
            return JSONResponse(build_lineage(storage, candidate_id))
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})

    # -------------------------------------------------------- knowledge/memory
    @app.get("/runs/{run_id}/knowledge", response_class=HTMLResponse)
    def knowledge_page(request: Request, run_id: str, q: str | None = None) -> Response:
        try:
            store.get_run(run_id)
        except BoardError:
            return render(
                request, "not_found.html", ctx(request, run_id, message=f"Run {run_id} not found"), status_code=404
            )
        knowledge = store.search_knowledge(run_id, q, limit=100)
        memory = store.search_memory(run_id, q, limit=100)
        return render(request, "knowledge.html", ctx(request, run_id, knowledge=knowledge, memory=memory, q=q or ""))

    @app.post("/runs/{run_id}/knowledge")
    def knowledge_add(
        request: Request, run_id: str, title: str = Form(...), body: str = Form(...), kind: str = Form("viewer-note")
    ) -> Response:
        try:
            store.add_knowledge(
                run_id,
                {"title": title, "body": body, "kind": kind, "source": "viewer-admin"},
                taint="trusted",
                author="viewer-admin",
            )
        except BoardError:
            pass
        return RedirectResponse(url=f"/runs/{run_id}/knowledge", status_code=303)

    @app.post("/runs/{run_id}/memory")
    def memory_add(request: Request, run_id: str, title: str = Form(...), body: str = Form(...)) -> Response:
        try:
            store.add_memory(
                run_id, {"title": title, "body": body, "kind": "viewer-note"}, taint="trusted", author="viewer-admin"
            )
        except BoardError:
            pass
        return RedirectResponse(url=f"/runs/{run_id}/knowledge", status_code=303)

    # ------------------------------------------------------------------- ledger
    @app.get("/runs/{run_id}/ledger", response_class=HTMLResponse)
    def ledger_page(request: Request, run_id: str, kind: str | None = None, limit: int = 200) -> Response:
        try:
            store.get_run(run_id)
        except BoardError:
            return render(
                request, "not_found.html", ctx(request, run_id, message=f"Run {run_id} not found"), status_code=404
            )
        ledger = Ledger(storage)
        events = ledger.read_events(run_id)
        kinds = sorted({e.get("kind", "") for e in events})
        if kind:
            events = [e for e in events if e.get("kind") == kind]
        recent = list(reversed(events[-max(1, min(limit, 1000)) :]))
        cps = ledger.read_checkpoints(run_id)
        return render(
            request,
            "ledger.html",
            ctx(
                request,
                run_id,
                events=recent,
                total=len(events),
                kinds=kinds,
                kind=kind or "",
                checkpoints=cps,
                limit=limit,
            ),
        )

    @app.get("/runs/{run_id}/ledger/verify")
    def ledger_verify(request: Request, run_id: str, reconcile: bool = True) -> Response:
        try:
            result = verify_run(storage, run_id, reconcile=reconcile)
        except Exception as exc:
            result = {
                "ok": False,
                "runs": [
                    {
                        "run_id": run_id,
                        "ledger": {
                            "ok": False,
                            "first_divergence": {"seq": 1, "reason": str(exc)},
                            "errors": [str(exc)],
                        },
                    }
                ],
            }
        if "application/json" in request.headers.get("accept", "") and request.headers.get("hx-request") != "true":
            return JSONResponse(result)
        return templates.TemplateResponse(
            request, "_verify_result.html", {"request": request, "result": result, "run_id": run_id}
        )

    @app.get("/runs/{run_id}/ledger/events")
    def ledger_events(run_id: str, after_seq: int = 0, kind: str | None = None) -> JSONResponse:
        events = Ledger(storage).events_after(run_id, after_seq, limit=500)
        if kind:
            events = [e for e in events if e.get("kind") == kind]
        return JSONResponse({"events": events})

    @app.get("/runs/{run_id}/export")
    def export(run_id: str, format: str = "json", reconcile: bool = True) -> Response:
        try:
            rep = export_report(storage, run_id, reconcile=reconcile)
        except KeyError:
            return JSONResponse(status_code=404, content={"error": "run not found"})
        if format == "md":
            return PlainTextResponse(
                report_markdown(rep),
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{run_id}-audit.md"'},
            )
        return Response(
            content=canonical_json(rep),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{run_id}-audit.json"'},
        )

    # ---------------------------------------------------------------- approvals
    @app.get("/runs/{run_id}/approvals", response_class=HTMLResponse)
    def approvals_page(request: Request, run_id: str) -> Response:
        try:
            store.get_run(run_id)
        except BoardError:
            return render(
                request, "not_found.html", ctx(request, run_id, message=f"Run {run_id} not found"), status_code=404
            )
        approvals = store.list_approvals(run_id)
        for a in approvals:
            try:
                a["args"] = json.loads(a["args_json"])
            except Exception:
                a["args"] = a["args_json"]
        return render(request, "approvals.html", ctx(request, run_id, approvals=approvals))

    @app.post("/runs/{run_id}/approvals/{approval_id}/{decision}")
    def approval_decide(request: Request, run_id: str, approval_id: str, decision: str) -> Response:
        if decision in ("grant", "deny"):
            try:
                store.decide_approval(
                    run_id, approval_id, "granted" if decision == "grant" else "denied", "viewer-admin"
                )
            except BoardError:
                pass
        return RedirectResponse(url=f"/runs/{run_id}/approvals", status_code=303)

    # --------------------------------------------------------------- benchmarks
    @app.get("/benchmarks", response_class=HTMLResponse)
    def benchmarks_page(request: Request) -> Response:
        base = Path(os.environ.get("EVOHIVE_BENCHMARKS_DIR") or (repo_root() / "benchmarks"))
        entries = []
        if base.is_dir():
            for child in sorted(base.iterdir(), reverse=True):
                if not child.is_dir():
                    continue
                res = None
                report = None
                if (child / "results.json").is_file():
                    try:
                        res = json.loads((child / "results.json").read_text(encoding="utf-8"))
                    except Exception:
                        res = None
                if (child / "report.md").is_file():
                    report = (child / "report.md").read_text(encoding="utf-8")
                images = [p.name for p in sorted(child.glob("*.png"))]
                entries.append({"name": child.name, "results": res, "report": report, "images": images})
        return render(
            request,
            "benchmarks.html",
            {
                "request": request,
                "runs": store.list_runs(),
                "active_run": None,
                "run_id": None,
                "authed": authed(request),
                "open_mode": is_open(),
                "entries": entries,
                "bench_dir": str(base),
            },
        )

    @app.get("/benchmarks/{name}/{filename}")
    def benchmark_file(name: str, filename: str) -> Response:
        base = Path(os.environ.get("EVOHIVE_BENCHMARKS_DIR") or (repo_root() / "benchmarks")).resolve()
        child = (base / name).resolve()
        target = (child / filename).resolve()
        if base not in child.parents or child not in target.parents or not target.is_file():
            return PlainTextResponse("not found", status_code=404)
        if filename.endswith((".md", ".txt", ".json")):
            return PlainTextResponse(target.read_text(encoding="utf-8"))
        if filename.endswith((".png", ".svg")):
            return FileResponse(target)
        return PlainTextResponse("not found", status_code=404)

    return app
