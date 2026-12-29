"""End-to-end acceptance tests: tiny mock run, archive, lineage, audit verify, CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from evohive.ledger.audit import export_report, report_markdown, verify_all, verify_run
from evohive.ledger.ledger import Ledger
from evohive.ledger.lineage import build_lineage, lineage_mermaid, lineage_tree


def test_mock_run_completes_with_archive_and_verified_audit(e2e_run, tasks_dir: Path):
    stack = e2e_run["stack"]
    run_id = e2e_run["run_id"]
    storage = stack.storage
    run = storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    assert run["status"] == "completed"
    assert run["stop_reason"] in ("evals_budget", "patience", "no_new_candidates", "tokens_budget")
    assert run["evals_used"] == 10 and run["evals_used"] <= 10
    assert run["tokens_used"] <= 250000 and run["tokens_used"] > 0
    assert run["generation"] >= 1
    # Archive has at least one verified elite and the best fitness beats the seed baseline.
    archive = storage.query(
        "SELECT a.candidate_id, a.fitness, a.kind FROM archive a WHERE a.run_id=? ORDER BY a.rank", (run_id,)
    )
    assert len(archive) >= 1
    assert archive[0]["fitness"] > 24.875
    assert run["best_fitness"] == archive[0]["fitness"]
    # Both workers registered and retired cleanly.
    workers = storage.query("SELECT worker_id, role, status FROM workers WHERE run_id=? ORDER BY worker_id", (run_id,))
    assert len(workers) == 2
    assert {w["role"] for w in workers} == {"mutator", "verifier"}
    assert all(w["status"] == "retired" for w in workers)
    # Verification was independent for team=2 and reproduced in fresh sandboxes.
    verifications = storage.query("SELECT * FROM verifications WHERE run_id=? ORDER BY created_at", (run_id,))
    assert verifications and all(v["verdict"] == "pass" for v in verifications)
    assert all(v["self_verified"] == 0 for v in verifications)
    assert all(v["verifier_worker_id"] != v["eval_worker_id"] for v in verifications)
    assert all(v["nonce"] for v in verifications)
    # Ledger verify + reconciliation.
    result = verify_run(storage, run_id, reconcile=True)
    assert result["ok"] is True, result
    assert result["runs"][0]["ledger"]["checkpoints"] >= 1
    ledger = Ledger(storage)
    checkpoints = ledger.read_checkpoints(run_id)
    assert ledger.checkpoint_root(run_id) == checkpoints[-1]["merkle_root"]
    assert len(result["runs"][0]["ledger"]["final_merkle_root"]) == 64
    # Required event kinds are all present in this cooperative run.
    kinds = {e["kind"] for e in storage.ledger.read_events(run_id)}
    required = {
        "run.created",
        "config.snapshot",
        "run.ended",
        "worker.started",
        "worker.retired",
        "work.claimed",
        "work.completed",
        "candidate.proposed",
        "evaluation.recorded",
        "evaluation.cache_hit",
        "verification.verdict",
        "selection.made",
        "knowledge.posted",
        "memory.posted",
        "model.call",
        "policy.decision",
        "budget.updated",
        "duplicate_rejected",
    }
    assert required <= kinds, required - kinds
    # Each model call is recorded once successfully; budget reconciliation matched (verify passed).
    calls = [e for e in storage.ledger.read_events(run_id) if e["kind"] == "model.call" and e["payload"].get("success")]
    assert len(calls) >= run["generation"]
    assert all(c["payload"]["role"] == "mutator" and c["payload"]["mock"] is True for c in calls)
    # Archive candidates carry full provenance and selections.
    for row in archive:
        lin = build_lineage(storage, row["candidate_id"])
        assert lin["lineage_complete"] is True
        assert lin["evaluation"]["correct"] is True
        assert lin["verification"]["verdict"] == "pass"
        assert lin["selections"] and lin["selections"][-1]["payload"]["policy_hash"]
        assert lin["seed_ancestors"], lin["candidate_id"]
        assert lin["prompt_sha256"] and len(lin["prompt_sha256"]) == 64
        if lin["generation"] > 0:
            assert lin["model_calls"], "non-seed candidates must link to model.call events"
            assert lin["context"]["knowledge"], "proposal must record knowledge used as context"
            assert lin["context"]["elites"], "proposal must record elite code shown as context"
        assert "graph TD" in lineage_mermaid(lin)
        assert "lineage_complete=True" in lineage_tree(lin)
    # Best candidate has all ancestor generations reachable (seed at the root, DAG edges consistent).
    best = build_lineage(storage, archive[0]["candidate_id"])
    node_ids = {n["id"] for n in best["graph"]["nodes"]}
    assert len(node_ids) >= 2
    assert all(e["from"] in node_ids and e["to"] in node_ids for e in best["graph"]["edges"])
    assert set(best["seed_ancestors"]) <= node_ids


def test_all_runs_verify_and_export_report(e2e_run, tasks_dir: Path, tmp_path: Path):
    stack = e2e_run["stack"]
    storage = stack.storage
    run_id = e2e_run["run_id"]
    allres = verify_all(storage, reconcile=True)
    assert allres["ok"] is True, allres
    rep = export_report(storage, run_id, reconcile=True)
    assert rep["audit_ok"] is True
    assert rep["run"]["status"] == "completed"
    assert rep["task_hashes"]["evaluator_sha256"] == rep["task_hashes"]["evaluator_sha256_recomputed"]
    assert rep["budget_spend"]["evals_used"] == 10
    assert rep["best_candidate"]["candidate_id"] == rep["archive"][0]["candidate_id"]
    assert rep["verifications"] and all(v["verdict"] == "pass" for v in rep["verifications"])
    assert any(p.get("decision") == "allow" and p.get("action") == "candidate.propose" for p in rep["policy_decisions"])
    md = report_markdown(rep)
    assert "EvoHive audit report" in md and "Audit verify: **PASS**" in md and "Best candidate lineage" in md
    # The lineage JSON for an elite contains everything required by the acceptance test.
    elite = rep["archive"][0]["candidate_id"]
    lin = build_lineage(storage, elite)
    lin_json = json.dumps(lin)
    for needle in (
        "prompt_sha256",
        "model_calls",
        "evaluation",
        "verification",
        "selections",
        "knowledge",
        "seed_ancestors",
        "parents",
    ):
        assert needle in lin_json
    (tmp_path / "export.json").write_text(json.dumps(rep), encoding="utf-8")
    assert json.loads((tmp_path / "export.json").read_text(encoding="utf-8"))["audit_ok"] is True


def test_cli_mock_run_audit_and_lineage_commands(tmp_path: Path, tasks_dir: Path):
    home = tmp_path / "cli-home"
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [
        sys.executable,
        "-m",
        "evohive.cli.main",
        "dev",
        "mock-run",
        "--task",
        "tiny",
        "--team",
        "2",
        "--home",
        str(home),
        "--tasks-dir",
        str(tasks_dir),
        "--json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    data = json.loads(proc.stdout)
    run_id = data["run_id"]
    assert data["status"] == "completed" and data["archive_size"] >= 1 and data["audit_ok"] is True
    assert data["mock"] is True
    assert data["evals_used"] <= data["evals_budget"] == 10
    assert data["tokens_used"] <= data["tokens_budget"]
    assert data["best_candidate_id"] and data["ledger"]["checkpoint_root"]
    # CLI audit verify --reconcile exits 0.
    audit = subprocess.run(
        [
            sys.executable,
            "-m",
            "evohive.cli.main",
            "audit",
            "verify",
            "--run",
            run_id,
            "--reconcile",
            "--home",
            str(home),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert audit.returncode == 0, audit.stdout + audit.stderr
    assert "PASS" in audit.stdout and "reconcile: PASS" in audit.stdout
    # CLI lineage JSON contains full provenance.
    lin = subprocess.run(
        [
            sys.executable,
            "-m",
            "evohive.cli.main",
            "lineage",
            data["best_candidate_id"],
            "--format",
            "json",
            "--home",
            str(home),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert lin.returncode == 0, lin.stderr
    lineage = json.loads(lin.stdout)
    assert lineage["candidate_id"] == data["best_candidate_id"]
    assert lineage["evaluation"]["correct"] is True and lineage["verification"]["verdict"] == "pass"
    assert lineage["model_calls"] and lineage["context"]["knowledge"] and lineage["selections"]
    assert lineage["lineage_complete"] is True
    # CLI candidates list and audit export work.
    cands = subprocess.run(
        [
            sys.executable,
            "-m",
            "evohive.cli.main",
            "candidates",
            "list",
            run_id,
            "--format",
            "json",
            "--home",
            str(home),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert cands.returncode == 0 and len(json.loads(cands.stdout)["candidates"]) >= 2
    exp = subprocess.run(
        [
            sys.executable,
            "-m",
            "evohive.cli.main",
            "audit",
            "export",
            "--run",
            run_id,
            "--format",
            "md",
            "--home",
            str(home),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert exp.returncode == 0 and "Audit verify: **PASS**" in exp.stdout
    # Tamper with a ledger byte: audit verify must now fail and report first divergence.
    ledger_file = home / "ledger" / f"{run_id}.jsonl"
    original = ledger_file.read_bytes()
    marker = b'"fitness":'
    idx = original.find(marker)
    assert idx > 0
    # Change a digit in the first fitness value without changing file length.
    pos = idx + len(marker)
    while pos < len(original) and original[pos : pos + 1] not in b"0123456789":
        pos += 1
    replacement = b"9" if original[pos : pos + 1] != b"9" else b"8"
    ledger_file.write_bytes(original[:pos] + replacement + original[pos + 1 :])
    bad = subprocess.run(
        [sys.executable, "-m", "evohive.cli.main", "audit", "verify", "--run", run_id, "--home", str(home)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert bad.returncode != 0
    assert "first divergence at seq" in bad.stdout
    ledger_file.write_bytes(original)
    good = subprocess.run(
        [
            sys.executable,
            "-m",
            "evohive.cli.main",
            "audit",
            "verify",
            "--run",
            run_id,
            "--reconcile",
            "--home",
            str(home),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert good.returncode == 0
