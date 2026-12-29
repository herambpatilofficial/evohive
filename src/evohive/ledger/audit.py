"""Ledger verification, DB/ledger reconciliation and compliance export."""

from __future__ import annotations

import json
from typing import Any

from evohive.common.storage import Storage
from evohive.common.tasks import compute_evaluator_sha256, default_tasks_dir, load_task
from evohive.common.util import utcnow_iso

from .ledger import Ledger
from .lineage import build_lineage


def _events_of(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if e.get("kind") == kind]


def reconcile_run(storage: Storage, run_id: str) -> dict[str, Any]:
    """Cross-check SQLite state against ledger events. Returns {ok, errors, checks}."""
    errors: list[str] = []
    checks: dict[str, Any] = {}
    try:
        if storage.pending_outbox():
            storage.flush_outbox()
    except Exception as exc:
        errors.append(f"outbox flush failed: {exc}")
    if storage.pending_outbox():
        errors.append(f"{storage.pending_outbox()} outbox events are not yet in the ledger")
    run = storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    if not run:
        return {"ok": False, "run_id": run_id, "errors": [f"run {run_id} not found in DB"], "checks": checks}
    events = Ledger(storage).read_events(run_id)
    if not events:
        return {"ok": False, "run_id": run_id, "errors": ["ledger has no events"], "checks": checks}

    # Candidates
    db_cands = {r["id"]: r for r in storage.query("SELECT * FROM candidates WHERE run_id=?", (run_id,))}
    ev_props = {
        e["payload"]["candidate_id"]: e
        for e in _events_of(events, "candidate.proposed")
        if e.get("payload", {}).get("candidate_id")
    }
    if set(db_cands) != set(ev_props):
        errors.append(
            f"candidate set mismatch: db_only={sorted(set(db_cands) - set(ev_props))[:5]} ledger_only={sorted(set(ev_props) - set(db_cands))[:5]}"
        )
    for cid, row in db_cands.items():
        ev = ev_props.get(cid)
        if ev and ev["payload"].get("program_sha256") != row["program_sha256"]:
            errors.append(f"candidate {cid} program_sha256 differs from ledger")
    checks["candidates"] = len(db_cands)

    # Evaluations
    db_evals = {r["candidate_id"]: r for r in storage.query("SELECT * FROM evaluations WHERE run_id=?", (run_id,))}
    led_evals = {
        e["payload"]["candidate_id"]: e
        for e in _events_of(events, "evaluation.recorded")
        if e.get("payload", {}).get("candidate_id")
    }
    if set(db_evals) != set(led_evals):
        errors.append(f"evaluation set mismatch: db={len(db_evals)} ledger={len(led_evals)}")
    for cid, row in db_evals.items():
        ev = led_evals.get(cid)
        if ev and abs(float(ev["payload"].get("fitness", 0.0)) - float(row["fitness"])) > 1e-12:
            errors.append(f"evaluation {cid} fitness differs from ledger")
    checks["evaluations"] = len(db_evals)

    # Evals budget accounting
    evals_after: list[int] = []
    for e in events:
        p = e.get("payload") or {}
        if isinstance(p.get("evals_used_after"), int):
            evals_after.append(p["evals_used_after"])
        if e["kind"] == "run.ended" and isinstance(p.get("evals_used"), int):
            evals_after.append(p["evals_used"])
    expected_evals = max(evals_after) if evals_after else 0
    checks["evals_used"] = {"db": run["evals_used"], "ledger": expected_evals}
    if int(run["evals_used"]) != expected_evals:
        errors.append(f"evals_used mismatch: db={run['evals_used']} ledger_accounting={expected_evals}")

    # Verifications
    db_vers = {r["candidate_id"]: r for r in storage.query("SELECT * FROM verifications WHERE run_id=?", (run_id,))}
    led_vers = {
        e["payload"]["candidate_id"]: e
        for e in _events_of(events, "verification.verdict")
        if e.get("payload", {}).get("candidate_id")
    }
    if set(db_vers) != set(led_vers):
        errors.append(f"verification set mismatch: db={len(db_vers)} ledger={len(led_vers)}")
    for cid, row in db_vers.items():
        ev = led_vers.get(cid)
        if ev and ev["payload"].get("verdict") != row["verdict"]:
            errors.append(f"verification {cid} verdict differs from ledger")
    checks["verifications"] = len(db_vers)

    # Selections / archive
    selections = _events_of(events, "selection.made")
    db_archive = {
        r["candidate_id"] for r in storage.query("SELECT candidate_id FROM archive WHERE run_id=?", (run_id,))
    }
    if selections:
        last = selections[-1]["payload"]
        led_archive = {e["candidate_id"] for e in last.get("elite_after", [])}
        if led_archive != db_archive:
            errors.append(f"archive mismatch: db={sorted(db_archive)} ledger_last_selection={sorted(led_archive)}")
    elif db_archive:
        errors.append("DB archive is non-empty but no selection.made event exists")
    checks["selections"] = len(selections)
    checks["archive"] = len(db_archive)

    # Token accounting
    expected_tokens = sum(
        int((e.get("payload") or {}).get("total_tokens") or 0)
        for e in _events_of(events, "model.call")
        if (e.get("payload") or {}).get("success") is True
    )
    checks["tokens_used"] = {"db": run["tokens_used"], "ledger": expected_tokens}
    if int(run["tokens_used"]) != expected_tokens:
        errors.append(f"tokens_used mismatch: db={run['tokens_used']} ledger_sum_model_calls={expected_tokens}")

    # Cache hits / duplicates
    # Duplicate-program shortcuts emit evaluation.cache_hit with source=normalized_program_duplicate,
    # but they are counted in duplicate_proposals, not in the evaluation cache-hit counter.
    expected_cache = sum(
        1
        for e in _events_of(events, "evaluation.cache_hit")
        if (e.get("payload") or {}).get("source") != "normalized_program_duplicate"
    )
    checks["cache_hits"] = {"db": run["cache_hits"], "ledger": expected_cache}
    if int(run["cache_hits"]) != expected_cache:
        errors.append(f"cache_hits mismatch: db={run['cache_hits']} ledger={expected_cache}")
    expected_dups = len(_events_of(events, "duplicate_rejected"))
    checks["duplicate_proposals"] = {"db": run["duplicate_proposals"], "ledger": expected_dups}
    if int(run["duplicate_proposals"]) != expected_dups:
        errors.append(f"duplicate_proposals mismatch: db={run['duplicate_proposals']} ledger={expected_dups}")

    # Run lifecycle
    ended = _events_of(events, "run.ended")
    if run["status"] == "completed":
        if not ended:
            errors.append("run is completed in DB but ledger has no run.ended event")
        else:
            if ended[-1]["payload"].get("stop_reason") != run["stop_reason"]:
                errors.append(
                    f"stop_reason mismatch: db={run['stop_reason']} ledger={ended[-1]['payload'].get('stop_reason')}"
                )
    elif ended:
        errors.append("ledger has run.ended but DB run is still running")
    checks["run_status"] = run["status"]

    # Workers
    db_workers = {r["worker_id"] for r in storage.query("SELECT worker_id FROM workers WHERE run_id=?", (run_id,))}
    led_workers = {(e.get("payload") or {}).get("worker_id") for e in _events_of(events, "worker.started")}
    if db_workers != led_workers:
        errors.append(f"worker roster mismatch: db={sorted(db_workers)} ledger={sorted(led_workers)}")
    checks["workers"] = len(db_workers)

    # Knowledge / memory
    db_knowledge = {r["id"] for r in storage.query("SELECT id FROM knowledge WHERE run_id=?", (run_id,))}
    led_knowledge = {(e.get("payload") or {}).get("id") for e in _events_of(events, "knowledge.posted")}
    if db_knowledge != led_knowledge:
        errors.append(
            f"knowledge mismatch: db_only={sorted(db_knowledge - led_knowledge)[:5]} ledger_only={sorted(led_knowledge - db_knowledge)[:5]}"
        )
    db_mem = {r["id"] for r in storage.query("SELECT id FROM memory WHERE run_id=?", (run_id,))}
    led_mem = {(e.get("payload") or {}).get("id") for e in _events_of(events, "memory.posted")}
    if not db_mem.issubset(led_mem):
        errors.append(f"memory entries missing from ledger: {sorted(db_mem - led_mem)[:5]}")
    checks["knowledge"] = len(db_knowledge)
    checks["memory"] = len(db_mem)

    return {"ok": not errors, "run_id": run_id, "errors": errors, "checks": checks}


def verify_run(storage: Storage, run_id: str, reconcile: bool = False) -> dict[str, Any]:
    ledger_result = Ledger(storage).verify(run_id)
    result: dict[str, Any] = {"ok": ledger_result["ok"], "runs": []}
    entry: dict[str, Any] = {"run_id": run_id, "ledger": ledger_result}
    ok = ledger_result["ok"]
    if reconcile and storage.query_one("SELECT 1 AS x FROM runs WHERE run_id=?", (run_id,)):
        rec = reconcile_run(storage, run_id)
        entry["reconcile"] = rec
        ok = ok and rec["ok"]
    elif reconcile:
        entry["reconcile"] = {"ok": False, "errors": ["run not found in DB"], "checks": {}}
        ok = False
    entry["ok"] = ok
    result["runs"].append(entry)
    result["ok"] = ok
    if not ok:
        result["first_divergence"] = ledger_result.get("first_divergence")
        result["errors"] = ledger_result.get("errors", []) + (
            entry.get("reconcile", {}).get("errors", []) if reconcile else []
        )
    return result


def verify_all(storage: Storage, reconcile: bool = False) -> dict[str, Any]:
    db_runs = [r["run_id"] for r in storage.query("SELECT run_id FROM runs ORDER BY created_at")]
    files = sorted(p.stem for p in storage.ledger_dir.glob("*.jsonl") if p.name != "checkpoints.jsonl")
    run_ids = list(dict.fromkeys(db_runs + files))
    runs = []
    overall = True
    for rid in run_ids:
        res = verify_run(storage, rid, reconcile=reconcile and rid in db_runs)
        entry = res["runs"][0]
        if reconcile and rid not in db_runs:
            entry["reconcile"] = {"ok": True, "skipped": "non-run ledger", "errors": [], "checks": {}}
        runs.append(entry)
        overall = overall and entry["ok"]
    return {"ok": overall, "runs": runs, "mode": "reconcile" if reconcile else "chain", "verified_at": utcnow_iso()}


def _task_hashes(storage: Storage, task_name: str) -> dict[str, Any]:
    try:
        task = load_task(task_name, storage.tasks_dir or default_tasks_dir())
        return {
            "task": task_name,
            "seed_sha256": task.seed_sha256,
            "statement_sha256": task.statement_sha256,
            "evaluator_sha256": task.evaluator_sha256,
            "evaluator_sha256_recomputed": compute_evaluator_sha256(task.path / "evaluator"),
            "allowed_imports": task.allowed_imports,
            "baseline": task.baseline,
        }
    except Exception as exc:
        return {"task": task_name, "error": str(exc)}


def export_report(storage: Storage, run_id: str, reconcile: bool = True) -> dict[str, Any]:
    run = storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    if not run:
        raise KeyError(f"run {run_id} not found")
    ledger = Ledger(storage)
    events = ledger.read_events(run_id)
    archive = storage.query(
        "SELECT a.*, c.program_sha256, c.generation, c.author_worker, c.model FROM archive a JOIN candidates c ON c.id=a.candidate_id "
        "WHERE a.run_id=? ORDER BY a.rank",
        (run_id,),
    )
    best = None
    if archive:
        try:
            best = build_lineage(storage, archive[0]["candidate_id"])
        except Exception as exc:
            best = {"candidate_id": archive[0]["candidate_id"], "error": str(exc)}
    verifications = storage.query(
        "SELECT candidate_id, verdict, verifier_worker_id, eval_worker_id, self_verified, mismatch_reason, nonce, eval_key, created_at "
        "FROM verifications WHERE run_id=? ORDER BY created_at",
        (run_id,),
    )
    for v in verifications:
        v["self_verified"] = bool(v["self_verified"])
    policy_decisions = [
        {"seq": e["seq"], "ts": e["ts"], "actor": e["actor"], **(e.get("payload") or {})}
        for e in events
        if e.get("kind") == "policy.decision"
    ]
    approvals = storage.query("SELECT * FROM approvals WHERE run_id=? ORDER BY created_at", (run_id,))
    workers = storage.query(
        "SELECT worker_id, role, model, status, started_at, retired_at, last_heartbeat FROM workers WHERE run_id=? ORDER BY worker_id",
        (run_id,),
    )
    kind_counts: dict[str, int] = {}
    for e in events:
        kind_counts[e["kind"]] = kind_counts.get(e["kind"], 0) + 1
    from .audit import verify_run as _verify_run  # local alias for clarity

    verify = _verify_run(storage, run_id, reconcile=reconcile)
    cfg = json.loads(run["config_json"])
    return {
        "generated_at": utcnow_iso(),
        "run": {
            "run_id": run_id,
            "task": run["task"],
            "status": run["status"],
            "stop_reason": run["stop_reason"],
            "created_at": run["created_at"],
            "ended_at": run["ended_at"],
            "config_sha256": run["config_sha256"],
            "config": cfg,
            "generation": run["generation"],
            "best_fitness": run["best_fitness"],
            "sandbox_mode": run["sandbox_mode"],
            "policy_profile": cfg.get("security", {}).get("policy_profile"),
        },
        "task_hashes": _task_hashes(storage, run["task"]),
        "budget_spend": {
            "tokens_used": run["tokens_used"],
            "tokens_limit": cfg["budget"]["tokens"],
            "evals_used": run["evals_used"],
            "evals_limit": cfg["budget"]["evals"],
            "cache_hits": run["cache_hits"],
            "duplicate_proposals": run["duplicate_proposals"],
            "wall_time_s": round((run["ended_at"] or 0) - run["created_at"], 3) if run["ended_at"] else None,
        },
        "workers": workers,
        "archive": archive,
        "best_candidate": best,
        "verifications": verifications,
        "policy_decisions": policy_decisions,
        "approvals": approvals,
        "ledger": {
            "event_count": len(events),
            "kinds": kind_counts,
            "checkpoint_root": ledger.checkpoint_root(run_id),
            "last_event_hash": events[-1]["hash"] if events else None,
        },
        "audit_verify": verify,
        "audit_ok": verify["ok"],
    }


def report_markdown(report: dict[str, Any]) -> str:
    run = report["run"]
    spend = report["budget_spend"]
    lines = [
        f"# EvoHive audit report - {run['run_id']}",
        "",
        f"- Generated: {report['generated_at']}",
        f"- Task: `{run['task']}`",
        f"- Status: **{run['status']}** (stop reason: {run['stop_reason']})",
        f"- Config SHA-256: `{run['config_sha256']}`",
        f"- Sandbox mode: `{run['sandbox_mode']}`",
        f"- Policy profile: `{run['policy_profile']}`",
        f"- Audit verify: **{'PASS' if report['audit_ok'] else 'FAIL'}**",
        "",
        "## Budget spend",
        "",
        "| Resource | Used | Limit |",
        "|---|---:|---:|",
        f"| Tokens | {spend['tokens_used']} | {spend['tokens_limit']} |",
        f"| Evals | {spend['evals_used']} | {spend['evals_limit']} |",
        f"| Cache hits | {spend['cache_hits']} | - |",
        f"| Duplicate proposals | {spend['duplicate_proposals']} | - |",
        f"| Wall time (s) | {spend['wall_time_s']} | {run['config']['budget']['time_seconds']} |",
        "",
        "## Task hashes",
        "",
    ]
    for k, v in report["task_hashes"].items():
        lines.append(f"- **{k}**: `{v}`")
    lines += ["", "## Workers", "", "| Worker | Role | Model | Status |", "|---|---|---|---|"]
    for w in report["workers"]:
        lines.append(f"| {w['worker_id']} | {w['role']} | {w['model']} | {w['status']} |")
    lines += [
        "",
        "## Archive",
        "",
        "| Rank | Candidate | Kind | Fitness | Novelty | Generation | Author |",
        "|---:|---|---|---:|---:|---:|---|",
    ]
    for a in report["archive"]:
        lines.append(
            f"| {a['rank']} | `{a['candidate_id']}` | {a['kind']} | {a['fitness']:.6g} | {a['novelty_score']:.4f} | {a['generation']} | {a['author_worker']} |"
        )
    lines += [
        "",
        "## Verifications",
        "",
        "| Candidate | Verdict | Verifier | Evaluator | Self-verified | Mismatch |",
        "|---|---|---|---|---|---|",
    ]
    for v in report["verifications"]:
        lines.append(
            f"| `{v['candidate_id']}` | {v['verdict']} | {v['verifier_worker_id']} | {v['eval_worker_id']} | {v['self_verified']} | {v['mismatch_reason'] or '-'} |"
        )
    best = report.get("best_candidate") or {}
    lines += ["", "## Best candidate lineage", ""]
    if best:
        lines.append(
            f"- Candidate: `{best.get('candidate_id')}` (generation {best.get('generation')}, fitness {(best.get('evaluation') or {}).get('fitness')})"
        )
        lines.append(f"- Program SHA-256: `{best.get('program_sha256')}`")
        lines.append(f"- Prompt SHA-256: `{best.get('prompt_sha256')}`")

        def walk(node: dict[str, Any], depth: int = 1) -> None:
            for p in node.get("parents") or []:
                lines.append(
                    f"{'  ' * depth}- parent `{p.get('candidate_id')}` gen={p.get('generation')} author={p.get('author_worker')} model={p.get('model')} fitness={(p.get('evaluation') or {}).get('fitness')}"
                )
                walk(p, depth + 1)

        walk(best)
    else:
        lines.append("- No verified archive candidate.")
    lines += ["", "## Policy decisions", "", f"Total logged: {len(report['policy_decisions'])}", ""]
    for p in report["policy_decisions"][:30]:
        lines.append(f"- seq {p['seq']}: **{p.get('decision')}** `{p.get('action')}` - {p.get('reason', '')}")
    lines += ["", "## Ledger", ""]
    lines.append(f"- Events: {report['ledger']['event_count']}")
    lines.append(f"- Checkpoint Merkle root: `{report['ledger']['checkpoint_root']}`")
    lines.append(f"- Last event hash: `{report['ledger']['last_event_hash']}`")
    for r in report["audit_verify"].get("runs", []):
        lines.append(
            f"- Chain verify: ok={r['ledger']['ok']}, events={r['ledger']['events']}, checkpoints={r['ledger']['checkpoints']}"
        )
        if "reconcile" in r:
            lines.append(f"- Reconcile: ok={r['reconcile']['ok']} errors={r['reconcile'].get('errors')}")
    return "\n".join(lines) + "\n"
