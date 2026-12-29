"""Viewer tests: all required pages, local-only assets, HTMX verify partial, admin login gate."""

from __future__ import annotations

import json
import re
from pathlib import Path

from evohive.identity.tokens import TokenManager
from evohive.viewer.app import BASE_DIR
from evohive.viewer.app import create_app as create_viewer_app
from fastapi.testclient import TestClient


def _client(app):
    return TestClient(app)


def test_viewer_pages_use_local_assets_only(e2e_run, tasks_dir: Path, monkeypatch):
    monkeypatch.setenv("EVOHIVE_VIEWER_OPEN", "1")
    stack = e2e_run["stack"]
    storage = stack.storage
    run_id = e2e_run["run_id"]
    edition = storage.query_one("SELECT candidate_id FROM archive WHERE run_id=? ORDER BY rank LIMIT 1", (run_id,))
    assert edition is not None
    cand = edition["candidate_id"]
    # Static source/template audit: no external CDNs, fonts, scripts, images or links.
    for path in list((BASE_DIR / "templates").glob("*.html")) + [BASE_DIR / "static" / "evohive.css"]:
        text = path.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, path
        assert "//cdn" not in text.lower() and "unpkg" not in text.lower() and "jsdelivr" not in text.lower(), path
    assert (BASE_DIR / "static" / "htmx.min.js").is_file() and (
        BASE_DIR / "static" / "htmx.min.js"
    ).stat().st_size > 10_000
    app = create_viewer_app(storage, str(tasks_dir))
    with _client(app) as client:
        pages = {
            f"/runs/{run_id}": ["Best fitness vs generation", "Elite archive", "Workers", "Budget"],
            f"/runs/{run_id}/candidates": ["Candidates", "Fitness", "Verification"],
            f"/runs/{run_id}/candidates/{cand}": ["Provenance", "Evaluation", "Independent verification", "Program"],
            f"/runs/{run_id}/lineage": ["Lineage explorer", "Ancestry tree", "Mermaid"],
            f"/runs/{run_id}/knowledge": ["Knowledge entries", "Attempt memory", "taint"],
            f"/runs/{run_id}/ledger": ["Verify chain", "Events", "Checkpoints", "Download audit export"],
            f"/runs/{run_id}/approvals": ["Approvals"],
        }
        for path, needles in pages.items():
            resp = client.get(path)
            assert resp.status_code == 200, (path, resp.status_code)
            html = resp.text
            for needle in needles:
                assert needle in html, (path, needle)
            assert not re.search(r'(?:src|href)=["\']https?://', html), path
            assert "/static/htmx.min.js" in html and "/static/evohive.css" in html
        # Required JSON endpoints and downloads.
        lin = client.get(f"/api/lineage/{cand}")
        assert (
            lin.status_code == 200
            and lin.json()["candidate_id"] == cand
            and lin.json()["verification"]["verdict"] == "pass"
        )
        exp_json = client.get(f"/runs/{run_id}/export?format=json&reconcile=true")
        assert exp_json.status_code == 200 and exp_json.json()["audit_ok"] is True
        exp_md = client.get(f"/runs/{run_id}/export?format=md&reconcile=true")
        assert exp_md.status_code == 200 and "Audit verify: **PASS**" in exp_md.text
        # HTMX verify button target returns an HTML partial with PASS.
        partial = client.get(f"/runs/{run_id}/ledger/verify?reconcile=true", headers={"HX-Request": "true"})
        assert partial.status_code == 200 and "PASS" in partial.text and "FAIL" not in partial.text
        # Admin can post trusted knowledge from the viewer; post-run events remain covered by a signed checkpoint.
        post = client.post(
            f"/runs/{run_id}/knowledge",
            data={"title": "Viewer note", "body": "researcher supplied fact", "kind": "viewer-note"},
            follow_redirects=False,
        )
        assert post.status_code == 303
        after = client.get(f"/runs/{run_id}/ledger/verify?reconcile=true", headers={"HX-Request": "true"})
        assert after.status_code == 200 and "PASS" in after.text and "FAIL" not in after.text
        knowledge = client.get(f"/runs/{run_id}/knowledge?q=researcher")
        assert knowledge.status_code == 200 and "Viewer note" in knowledge.text and "trusted" in knowledge.text
        # Candidate page globally by id.
        assert client.get(f"/candidates/{cand}").status_code == 200
        # Benchmarks page reads local artifacts only.
        bench_root = Path(storage.home).parent / "fake-benchmarks"
        entry = bench_root / "mock-smoke"
        entry.mkdir(parents=True)
        results = {
            "mock": True,
            "suite": "tiny",
            "label": "MOCK — deterministic fixture model",
            "generated_at": "2026-01-01T00:00:00Z",
            "rows": [
                {
                    "task": "tiny",
                    "model": "mock-deterministic",
                    "team_size": 2,
                    "budget": "evals=6",
                    "best_fitness": 85.5,
                    "improvement_pct": 243.7,
                    "evals_to_target": 4,
                    "cache_hit_rate": 0.0,
                    "tokens_used": 1000,
                    "wall_time_s": 1.2,
                    "unique_verified": 3,
                    "diversity": 3,
                    "duplicate_rate": 0.0,
                    "verification_mismatch_rate": 0.0,
                    "recovery_events": 0,
                    "audit_verify": True,
                    "injection_blocked": 0,
                }
            ],
        }
        (entry / "results.json").write_text(json.dumps(results), encoding="utf-8")
        (entry / "report.md").write_text("# mock report\n", encoding="utf-8")
        monkeypatch.setenv("EVOHIVE_BENCHMARKS_DIR", str(bench_root))
        bench_page = client.get("/benchmarks")
        assert (
            bench_page.status_code == 200
            and "mock-smoke" in bench_page.text
            and "MOCK" in bench_page.text
            and "tiny" in bench_page.text
        )
        assert client.get("/benchmarks/mock-smoke/report.md").status_code == 200
        assert client.get("/benchmarks/mock-smoke/../secret.txt").status_code == 404
        assert client.get("/benchmarks/../../etc/passwd").status_code == 404


def test_viewer_admin_login_gate(e2e_run, tasks_dir: Path, monkeypatch):
    monkeypatch.setenv("EVOHIVE_VIEWER_OPEN", "0")
    stack = e2e_run["stack"]
    run_id = e2e_run["run_id"]
    app = create_viewer_app(stack.storage, str(tasks_dir))
    token = TokenManager(stack.storage).ensure_admin_token()
    with _client(app) as client:
        r = client.get(f"/runs/{run_id}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        bad = client.post("/login", data={"token": "wrong"}, follow_redirects=False)
        assert bad.status_code == 401
        ok = client.get(f"/login?token={token}", follow_redirects=False)
        assert ok.status_code == 303 and "evohive_session" in ok.headers.get("set-cookie", "")
        # Cookie set by the client from the redirect response; now the page is accessible.
        page = client.get(f"/runs/{run_id}")
        assert page.status_code == 200 and "Overview" in page.text or "Best fitness" in page.text
