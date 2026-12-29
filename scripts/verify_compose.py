#!/usr/bin/env python3
"""End-to-end verification of a running EvoHive Compose stack (F-01/F-02/F-04 regression check).

Prerequisites: `evohive up --home <home>` has completed and all services are healthy.
Exercises: service health, `evohive run --engine docker` (Docker sandbox evaluations), audit/reconcile,
viewer admin login/pages/form POST and HTMX ledger verification.

Usage: python scripts/verify_compose.py --home <absolute home directory>
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

BOARD = "http://127.0.0.1:8081"
VIEWER = "http://127.0.0.1:8080"
HEALTH_URLS = {
    "viewer": VIEWER,
    "board": "http://127.0.0.1:8081",
    "identity": "http://127.0.0.1:8082",
    "proxy": "http://127.0.0.1:8083",
    "evaluator": "http://127.0.0.1:8084",
    "workspace": "http://127.0.0.1:8085",
}


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout[-3000:]}\nSTDERR:\n{proc.stderr[-3000:]}")
    return proc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", required=True)
    parser.add_argument("--team", type=int, default=2)
    parser.add_argument("--skip-run", action="store_true", help="Only check health/viewer against an existing run")
    args = parser.parse_args()
    home = Path(args.home).expanduser().resolve()
    repo = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["EVOHIVE_HOME"] = str(home)
    for name, url in HEALTH_URLS.items():
        resp = httpx.get(url + "/health", timeout=5.0)
        assert resp.status_code == 200, (name, resp.status_code, resp.text[:200])
        print(f"health {name}: OK")

    if not args.skip_run:
        proc = _run(
            [sys.executable, "-m", "evohive.cli.main", "run", "--engine", "docker", "--task", "tiny", "--mock", "--team", str(args.team), "--home", str(home), "--json"],
            repo,
        )
        summary = json.loads(proc.stdout)
        assert summary["status"] == "completed", summary.get("status")
        assert summary["audit_ok"] is True, summary.get("audit")
        assert summary["archive_size"] >= 1, summary
        assert summary["sandbox_mode"] == "docker", summary.get("sandbox_mode")
        assert summary["evals_used"] <= summary["evals_budget"] and summary["tokens_used"] <= summary["tokens_budget"]
        run_id = summary["run_id"]
        print(f"docker run {run_id}: status={summary['status']} stop={summary['stop_reason']} best={summary['best_fitness']} archive={summary['archive_size']} evals={summary['evals_used']}/{summary['evals_budget']} tokens={summary['tokens_used']} sandbox={summary['sandbox_mode']} audit={summary['audit_ok']}")
        audit = _run([sys.executable, "-m", "evohive.cli.main", "audit", "verify", "--run", run_id, "--reconcile", "--home", str(home)], repo)
        assert "PASS" in audit.stdout and "reconcile: PASS" in audit.stdout, audit.stdout + audit.stderr
        print("audit verify --reconcile: PASS")
    else:
        conn = sqlite3.connect(str(home / "evohive.db"))
        row = conn.execute("SELECT run_id, sandbox_mode FROM runs ORDER BY created_at DESC LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        run_id, mode = row
        assert mode == "docker", mode

    # Viewer: cookie jar, login via admin token, required pages, form POST, HTMX ledger verify.
    token = (home / "admin.token").read_text(encoding="utf-8").strip()
    conn = sqlite3.connect(str(home / "evohive.db"))
    conn.row_factory = sqlite3.Row
    archive = conn.execute("SELECT candidate_id FROM archive WHERE run_id=? ORDER BY rank LIMIT 1", (run_id,)).fetchone()
    conn.close()
    assert archive is not None, "archive is empty"
    cand = archive["candidate_id"]
    with httpx.Client(timeout=30.0) as client:
        # Without a session the viewer redirects to /login.
        resp = client.get(VIEWER + "/", follow_redirects=False)
        assert resp.status_code == 303 and resp.headers.get("location") == "/login", resp.status_code
        resp = client.get(VIEWER + "/login", params={"token": token}, follow_redirects=False)
        assert resp.status_code == 303 and dict(client.cookies).get("evohive_session"), (resp.status_code, resp.text[:200])
        pages = {
            f"/runs/{run_id}": "Best fitness vs generation",
            f"/runs/{run_id}/candidates": "Candidates",
            f"/runs/{run_id}/candidates/{cand}": "Independent verification",
            f"/runs/{run_id}/lineage": "Ancestry tree",
            f"/runs/{run_id}/knowledge": "Knowledge entries",
            f"/runs/{run_id}/ledger": "Verify chain",
            f"/runs/{run_id}/approvals": "Approvals",
            "/benchmarks": "Benchmarks",
        }
        for path, needle in pages.items():
            resp = client.get(VIEWER + path)
            assert resp.status_code == 200 and needle in resp.text, (path, resp.status_code, needle)
        partial = client.get(VIEWER + f"/runs/{run_id}/ledger/verify", params={"reconcile": "true"}, headers={"HX-Request": "true"})
        assert partial.status_code == 200 and "PASS" in partial.text and "FAIL" not in partial.text, partial.text[:400]
        # FastAPI Form route (requires python-multipart in the viewer image).
        posted = client.post(
            VIEWER + f"/runs/{run_id}/knowledge",
            data={"title": "Compose verification note", "body": "Posted through the compose viewer form.", "kind": "viewer-note"},
            follow_redirects=False,
        )
        assert posted.status_code == 303, (posted.status_code, posted.text[:300])
        page = client.get(VIEWER + f"/runs/{run_id}/knowledge")
        assert "Compose verification note" in page.text and "trusted" in page.text
        after = client.get(VIEWER + f"/runs/{run_id}/ledger/verify", params={"reconcile": "true"}, headers={"HX-Request": "true"})
        assert after.status_code == 200 and "PASS" in after.text and "FAIL" not in after.text, after.text[:400]
    print(f"viewer pages + admin login + form POST + HTMX ledger verify: PASS (run {run_id})")
    print("COMPOSE VERIFICATION PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # pragma: no cover - CLI-style failure
        print(f"COMPOSE VERIFICATION FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
