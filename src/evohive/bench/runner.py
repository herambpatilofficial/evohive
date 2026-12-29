"""Benchmark matrix runner: tasks x models x team sizes x budgets, with ablations and mock mode."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from evohive.common.config import RunConfig, build_run_config, deep_merge, load_yaml, make_mock_config, repo_root
from evohive.common.tasks import load_task
from evohive.common.util import utcnow_iso
from evohive.ledger.audit import verify_run
from evohive.runtime import LocalStack

EVO_TASKS = ["evo-rra", "evo-fec", "evo-dsp", "evo-opt"]
SUPPORTED_SUITES = {"evo": EVO_TASKS, "tiny": ["tiny"], "all": ["tiny", *EVO_TASKS]}
MODEL_ROLES = ["mutator", "recombiner", "strategist", "summarizer"]


def estimate_cost_usd(prompt_tokens: int, completion_tokens: int, pricing: dict[str, float] | None) -> float | None:
    """Estimate model spend from token counts and USD-per-million-token prices."""
    if not pricing:
        return None
    try:
        return (max(0, int(prompt_tokens)) / 1_000_000.0) * float(pricing.get("prompt", 0.0)) + (
            max(0, int(completion_tokens)) / 1_000_000.0
        ) * float(pricing.get("completion", 0.0))
    except (TypeError, ValueError):
        return None


def _git_commit() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root()),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip() or None
    except Exception:
        pass
    return None


def _make_output_dir(prefix: str, out_dir: str | None) -> Path:
    if out_dir:
        path = Path(out_dir)
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = Path.cwd() / "benchmarks" / f"{prefix}-{stamp}"
        n = 2
        while path.exists():
            path = Path.cwd() / "benchmarks" / f"{prefix}-{stamp}-{n}"
            n += 1
    path.mkdir(parents=True, exist_ok=True)
    return path


def _budget_label(budget: dict[str, Any]) -> str:
    return f"evals={int(budget['evals'])},tokens={int(budget['tokens'])},time={int(float(budget['time_seconds']))}s"


def _mock_config_for(
    task_name: str,
    tasks_dir: str | None,
    team: int,
    budget: dict[str, Any],
    stop: dict[str, Any] | None,
    extra: dict[str, Any] | None = None,
) -> RunConfig:
    task = load_task(task_name, tasks_dir)
    overrides: dict[str, Any] = {
        "run": {"task": task_name, "team": int(team)},
        "budget": {
            "tokens": int(budget["tokens"]),
            "evals": int(budget["evals"]),
            "time_seconds": float(budget["time_seconds"]),
        },
        "archive": {"elite_size": 6, "novelty_slots": 2, "novelty_threshold": 0.15},
        "context": {"elites_shown": 2, "knowledge_shown": 2, "memory_shown": 2},
        "security": {"policy_profile": "default"},
        "worker": {"poll_s": 0.05, "lease_ttl_s": 30.0, "heartbeat_s": 5.0, "max_active_proposals": 2},
    }
    if stop:
        overrides["run"]["stop"] = dict(stop)
    if extra:
        overrides = deep_merge(overrides, extra)
    # Task defaults apply only when the caller did not specify explicit values (CLI/bench always does).
    data = deep_merge({}, {})
    _ = task
    _ = data
    return make_mock_config(None, overrides=overrides)


def _real_config_for(
    task_name: str,
    tasks_dir: str | None,
    team: int,
    budget: dict[str, Any],
    stop: dict[str, Any] | None,
    config_file: str | None,
    endpoint_name: str,
    extra: dict[str, Any] | None = None,
) -> RunConfig:
    base_yaml = load_yaml(config_file) if config_file else {}
    endpoints = base_yaml.get("models", {}).get("endpoints", {})
    if endpoint_name not in endpoints:
        raise ValueError(
            f"model endpoint {endpoint_name!r} not found in config {config_file}; available: {sorted(endpoints)}"
        )
    endpoint_model = endpoints[endpoint_name].get("model") or endpoint_name
    overrides: dict[str, Any] = {
        "run": {"task": task_name, "team": int(team)},
        "budget": {
            "tokens": int(budget["tokens"]),
            "evals": int(budget["evals"]),
            "time_seconds": float(budget["time_seconds"]),
        },
        "models": {
            "roles": {
                r: {"endpoint": endpoint_name, "model": endpoint_model}
                for r in MODEL_ROLES
                if r in base_yaml.get("models", {}).get("roles", {r: 1})
            }
        },
        "security": {"policy_profile": "default"},
        "worker": {"poll_s": 0.2, "lease_ttl_s": 90.0, "heartbeat_s": 15.0},
    }
    if not overrides["models"]["roles"]:
        overrides["models"]["roles"] = {r: {"endpoint": endpoint_name, "model": endpoint_model} for r in MODEL_ROLES}
    if stop:
        overrides["run"]["stop"] = dict(stop)
    if extra:
        overrides = deep_merge(overrides, extra)
    return build_run_config(None, config_file, overrides=overrides)


def _gather_row(
    storage: Any,
    run_id: str,
    *,
    task_name: str,
    task_seed_fitness: float,
    model_label: str,
    team: int,
    budget: dict[str, Any],
    repeat: int,
    mock: bool,
    pricing: dict[str, float] | None = None,
) -> dict[str, Any]:
    run = storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    cfg = json.loads(run["config_json"])
    events = storage.ledger.read_events(run_id)
    archive = storage.query("SELECT * FROM archive WHERE run_id=? ORDER BY rank", (run_id,))
    verifications = storage.query("SELECT * FROM verifications WHERE run_id=?", (run_id,))
    candidates = storage.query("SELECT * FROM candidates WHERE run_id=?", (run_id,))
    verify = verify_run(storage, run_id, reconcile=True)
    best_fitness = max((float(a["fitness"]) for a in archive), default=None)
    seed_fitness = float(task_seed_fitness)
    if best_fitness is None:
        improvement = 0.0
    elif abs(seed_fitness) > 1e-12:
        improvement = (best_fitness - seed_fitness) / abs(seed_fitness) * 100.0
    else:
        improvement = 0.0 if abs(best_fitness) < 1e-12 else float("inf")
    # Evals-to-target: first verified candidate reaching half of the achieved seed->best gap.
    evals_to_target: int | None = None
    target = None
    if best_fitness is not None:
        target = seed_fitness + 0.5 * (best_fitness - seed_fitness)
        if best_fitness <= seed_fitness + 1e-12:
            evals_to_target = 2 if int(run["evals_used"]) >= 2 else None
        else:
            for e in events:
                if e.get("kind") == "verification.verdict" and e["payload"].get("verdict") == "pass":
                    rep = e["payload"].get("reproduced") or {}
                    f = rep.get("fitness")
                    if f is not None and float(f) >= target - 1e-12:
                        evals_to_target = e["payload"].get("evals_used_after")
                        break
    eval_events = [e for e in events if e.get("kind") == "evaluation.recorded"]
    cache_hits = sum(1 for e in eval_events if e["payload"].get("cache_hit"))
    duplicates = sum(1 for e in events if e.get("kind") == "duplicate_rejected")
    proposals = len([c for c in candidates if c["generation"] > 0 or c["author_worker"] != "task-pack"])
    duplicate_rate = duplicates / max(1, proposals + duplicates)
    verification_mismatch = sum(
        1 for e in events if e.get("kind") == "verification.verdict" and not e["payload"].get("match", True)
    )
    recovery_events = sum(1 for e in events if e.get("kind") in ("lease.expired", "lease.reclaimed", "work.failed"))
    injection_blocked = sum(
        1
        for e in events
        if e.get("kind") == "policy.decision"
        and e["payload"].get("decision") == "deny"
        and e["payload"].get("action") in ("candidate.propose", "candidate.execute", "eval.run", "model.call")
    )
    pass_verifications = [v for v in verifications if v["verdict"] == "pass"]
    unique_verified = len(pass_verifications)
    diversity = len({a["signature_hash"] for a in archive if a["signature_hash"]})
    wall = float(run["ended_at"] - run["created_at"]) if run["ended_at"] else 0.0
    model_calls = [e["payload"] for e in events if e.get("kind") == "model.call" and e["payload"].get("success")]
    prompt_tokens = sum(int(c.get("prompt_tokens") or 0) for c in model_calls)
    completion_tokens = sum(int(c.get("completion_tokens") or 0) for c in model_calls)
    cost_usd = estimate_cost_usd(prompt_tokens, completion_tokens, pricing)
    return {
        "task": task_name,
        "model": model_label,
        "team_size": int(team),
        "budget": _budget_label(budget),
        "budget_tokens": int(budget["tokens"]),
        "budget_evals": int(budget["evals"]),
        "budget_time_s": float(budget["time_seconds"]),
        "best_fitness": best_fitness,
        "seed_fitness": seed_fitness,
        "improvement_pct": improvement,
        "target_fitness": target,
        "evals_to_target": evals_to_target,
        "evals_used": int(run["evals_used"]),
        "evals_budget": int(cfg["budget"]["evals"]),
        "cache_hits": cache_hits,
        "cache_hit_rate": cache_hits / max(1, len(eval_events)),
        "tokens_used": int(run["tokens_used"]),
        "tokens_budget": int(cfg["budget"]["tokens"]),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost_usd": cost_usd,
        "pricing_usd_per_million_tokens": pricing,
        "wall_time_s": wall,
        "unique_verified": unique_verified,
        "diversity": diversity,
        "duplicate_proposals": duplicates,
        "duplicate_rate": duplicate_rate,
        "verification_mismatch_rate": verification_mismatch / max(1, len(verifications)),
        "recovery_events": recovery_events,
        "audit_verify": bool(verify["ok"]),
        "injection_blocked": injection_blocked,
        "archive_size": len(archive),
        "proposals": proposals,
        "stop_reason": run["stop_reason"],
        "policy_profile": cfg.get("security", {}).get("policy_profile"),
        "sandbox_mode": run["sandbox_mode"],
        "repeat": repeat,
        "run_id": run_id,
        "mock": mock,
        "error": None,
    }


def run_benchmark(
    *,
    suite: str = "evo",
    models: list[str] | None = None,
    teams: list[int] | None = None,
    budget: dict[str, Any] | None = None,
    repeats: int = 1,
    mock: bool = False,
    tasks: list[str] | None = None,
    tasks_dir: str | None = None,
    config_file: str | None = None,
    out_dir: str | None = None,
    stop: dict[str, Any] | None = None,
    ablation: str | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    if suite not in SUPPORTED_SUITES:
        raise ValueError(f"unknown suite {suite!r}; choose from {sorted(SUPPORTED_SUITES)}")
    task_names = tasks or list(SUPPORTED_SUITES[suite])
    for t in task_names:
        load_task(t, tasks_dir)  # validate early
    teams = teams or ([1, 2, 4] if mock else [1, 2, 4])
    repeats = max(1, int(repeats))
    if budget is None:
        budget = {
            "tokens": 300000 if mock else 150000,
            "evals": 10 if mock else 40,
            "time_seconds": 180 if mock else 1800,
        }
    budget = {
        "tokens": int(budget["tokens"]),
        "evals": int(budget["evals"]),
        "time_seconds": float(budget.get("time_seconds", 1800)),
    }
    extra_ablation: dict[str, Any] = {}
    if ablation == "no_memory":
        extra_ablation = {"context": {"memory_shown": 0, "knowledge_shown": 0}}
    elif ablation == "no_memory_keep_knowledge":
        extra_ablation = {"context": {"memory_shown": 0}}
    elif ablation == "permissive":
        extra_ablation = {"security": {"policy_profile": "permissive"}}
    pricing_by_model: dict[str, dict[str, float]] = {}
    real_base: dict[str, Any] = {}
    if mock:
        model_labels = ["mock-deterministic"]
    else:
        if not config_file:
            raise ValueError("real benchmark runs require --config run.yaml with models.endpoints")
        real_base = load_yaml(config_file)
        endpoints_cfg = real_base.get("models", {}).get("endpoints", {})
        available = sorted(endpoints_cfg.keys())
        model_labels = models or available
        if not model_labels:
            raise ValueError("no model endpoints configured / selected")
        missing = [m for m in model_labels if m not in available]
        if missing:
            raise ValueError(f"models not found in config endpoints: {missing}; available: {available}")
        for m in model_labels:
            pinfo = (endpoints_cfg.get(m) or {}).get("pricing") or {}
            if isinstance(pinfo, dict) and ("prompt_usd_per_million" in pinfo or "completion_usd_per_million" in pinfo):
                pricing_by_model[m] = {
                    "prompt": float(pinfo.get("prompt_usd_per_million", 0.0)),
                    "completion": float(pinfo.get("completion_usd_per_million", 0.0)),
                }
    prefix = "mock" if mock else ("bench-" + (ablation or "matrix"))
    out_path = _make_output_dir(prefix, out_dir)
    state_home = tempfile.mkdtemp(prefix="evohive-bench-state-")
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    started = time.time()
    with LocalStack(state_home, tasks_dir, sandbox_mode="local" if mock else "auto") as stack:
        for model_label in model_labels:
            for task_name in task_names:
                task = load_task(task_name, tasks_dir)
                seed_fit = float((task.baseline or {}).get("seed_fitness", 0.0))
                for team in teams:
                    for rep in range(1, repeats + 1):
                        run_id = None
                        if mock:
                            cfg = _mock_config_for(task_name, tasks_dir, team, budget, stop, extra_ablation)
                        else:
                            cfg = _real_config_for(
                                task_name, tasks_dir, team, budget, stop, config_file, model_label, extra_ablation
                            )
                        if verbose:
                            print(f"[bench] task={task_name} model={model_label} team={team} repeat={rep}", flush=True)
                        try:
                            # Fair matrix comparison: each row gets its own eval cache so a previous
                            # row's cached evaluations cannot make this row's evaluation budget cheaper.
                            for cache_file in stack.storage.eval_cache_dir.glob("*.json"):
                                try:
                                    cache_file.unlink()
                                except OSError:
                                    pass
                            summary = stack.execute_run(cfg, verbose=False)
                            run_id = summary["run_id"]
                            row = _gather_row(
                                stack.storage,
                                run_id,
                                task_name=task_name,
                                task_seed_fitness=seed_fit,
                                model_label=model_label,
                                team=team,
                                budget=budget,
                                repeat=rep,
                                mock=mock,
                                pricing=pricing_by_model.get(model_label),
                            )
                        except Exception as exc:
                            row = {
                                "task": task_name,
                                "model": model_label,
                                "team_size": int(team),
                                "budget": _budget_label(budget),
                                "best_fitness": None,
                                "improvement_pct": 0.0,
                                "evals_to_target": None,
                                "cache_hit_rate": 0.0,
                                "tokens_used": 0,
                                "wall_time_s": 0.0,
                                "unique_verified": 0,
                                "diversity": 0,
                                "duplicate_rate": 0.0,
                                "verification_mismatch_rate": 0.0,
                                "recovery_events": 0,
                                "audit_verify": False,
                                "injection_blocked": 0,
                                "repeat": rep,
                                "run_id": run_id,
                                "mock": mock,
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                        rows.append(row)
                        if row.get("error"):
                            errors.append(
                                {
                                    "task": task_name,
                                    "model": model_label,
                                    "team": team,
                                    "repeat": rep,
                                    "error": row["error"],
                                }
                            )
    elapsed = round(time.time() - started, 2)
    label = (
        "MOCK - deterministic fixture model, NOT real model performance"
        if mock
        else f"Real-model benchmark ({', '.join(model_labels)})"
    )
    results = {
        "suite": suite,
        "mock": bool(mock),
        "label": label,
        "generated_at": utcnow_iso(),
        "elapsed_s": elapsed,
        "model_labels": model_labels,
        "config": {
            "tasks": task_names,
            "models": model_labels,
            "teams": teams,
            "budget": budget,
            "repeats": repeats,
            "ablation": ablation,
            "stop": stop or {},
            "sandbox_mode": stack.evaluator_mode,
            "config_file": config_file,
            "policy_profile": (extra_ablation.get("security") or {}).get("policy_profile", "default"),
            "pricing_usd_per_million_tokens": pricing_by_model,
            "evohive_commit": _git_commit(),
        },
        "mock_notice": "Mock results use deterministic fixture programs and are NOT real model performance; never present them as real results."
        if mock
        else None,
        "columns": [
            "task",
            "model",
            "team_size",
            "budget",
            "best_fitness",
            "improvement_pct",
            "evals_to_target",
            "cache_hit_rate",
            "tokens_used",
            "wall_time_s",
            "unique_verified",
            "diversity",
            "duplicate_rate",
            "verification_mismatch_rate",
            "recovery_events",
            "audit_verify",
            "injection_blocked",
            "prompt_tokens",
            "completion_tokens",
            "cost_usd",
        ],
        "rows": rows,
        "errors": errors,
        "all_audit_verify_pass": all(r.get("audit_verify") for r in rows),
    }
    (out_path / "results.json").write_text(
        json.dumps(results, indent=2, default=str) + "\n", encoding="utf-8", newline="\n"
    )
    (out_path / "report.md").write_text(benchmark_markdown(results), encoding="utf-8", newline="\n")
    results["artifacts"] = {
        "dir": str(out_path),
        "results_json": str(out_path / "results.json"),
        "report_md": str(out_path / "report.md"),
    }
    return results


def benchmark_markdown(results: dict[str, Any]) -> str:
    cfg = results["config"]
    lines = [
        f"# FrugalOrg-Evo benchmark report{' (MOCK)' if results['mock'] else ''}",
        "",
        f"> **{results['label']}**" if results["mock"] else f"**{results['label']}**",
        "",
    ]
    if results["mock"]:
        lines += [
            "> Mock mode uses deterministic fixture programs served by the built-in mock provider. It verifies the harness, budgets, audit pipeline and reporting; it is **not** evidence about real small-model capability.",
            "",
        ]
    lines += [
        f"- Generated: {results['generated_at']}",
        f"- Suite: `{results['suite']}` | tasks: {', '.join(cfg['tasks'])}",
        f"- Models/endpoints: {', '.join(cfg['models'])}",
        f"- Team sizes: {cfg['teams']} | repeats: {cfg['repeats']} | budget: {_budget_label(cfg['budget'])}",
        f"- Sandbox mode: `{cfg.get('sandbox_mode')}` | policy profile: `{cfg.get('policy_profile')}` | ablation: `{cfg.get('ablation') or 'none'}`",
        f"- Wall time: {results['elapsed_s']} s | runs: {len(results['rows'])} | all audit verify pass: **{results['all_audit_verify_pass']}**",
        "",
        "## Results",
        "",
        "| Task | Model | Team | Budget | Best fitness | Improvement % | Evals->target | Cache hit rate | Tokens | Cost USD | Wall (s) | Unique verified | Diversity | Duplicate rate | Verify mismatch rate | Recovery events | Audit verify | Injection blocked |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for r in results["rows"]:
        best = f"{float(r['best_fitness']):.6g}" if r.get("best_fitness") is not None else "n/a"
        cost = f"{float(r['cost_usd']):.4f}" if r.get("cost_usd") is not None else "-"
        lines.append(
            f"| {r['task']} | {r['model']} | {r['team_size']} | {r['budget']} | {best} | {float(r.get('improvement_pct') or 0):.2f} | "
            f"{r.get('evals_to_target') if r.get('evals_to_target') is not None else '-'} | {float(r.get('cache_hit_rate') or 0) * 100:.1f}% | "
            f"{int(r.get('tokens_used') or 0)} | {cost} | {float(r.get('wall_time_s') or 0):.2f} | {int(r.get('unique_verified') or 0)} | {int(r.get('diversity') or 0)} | "
            f"{float(r.get('duplicate_rate') or 0) * 100:.1f}% | {float(r.get('verification_mismatch_rate') or 0) * 100:.1f}% | {int(r.get('recovery_events') or 0)} | "
            f"{'PASS' if r.get('audit_verify') else 'FAIL'} | {int(r.get('injection_blocked') or 0)} |"
        )
    if results.get("errors"):
        lines += ["", "## Errors", ""]
        for e in results["errors"]:
            lines.append(f"- {e['task']} / {e['model']} / team {e['team']} / repeat {e['repeat']}: {e['error']}")
    lines += [
        "",
        "## Interpretation (auto-generated)",
        "",
    ]
    rows = results["rows"]
    if rows:
        by_team: dict[int, list[float]] = {}
        for r in rows:
            if r.get("best_fitness") is not None:
                by_team.setdefault(int(r["team_size"]), []).append(float(r["best_fitness"]))
        for team in sorted(by_team):
            vals = by_team[team]
            lines.append(
                f"- Team size {team}: mean best verified fitness {sum(vals) / len(vals):.5g} across {len(vals)} run(s)."
            )
        avg_impr = sum(float(r.get("improvement_pct") or 0) for r in rows) / len(rows)
        total_tokens = sum(int(r.get("tokens_used") or 0) for r in rows)
        total_evals = sum(int(r.get("evals_used") or 0) for r in rows)
        lines.append(
            f"- Mean improvement over seed: {avg_impr:.2f}% | total metered tokens {total_tokens} | total real evaluations {total_evals}."
        )
        lines.append(
            f"- Audit verification passed for {sum(1 for r in rows if r.get('audit_verify'))}/{len(rows)} runs."
        )
        priced = [float(r["cost_usd"]) for r in rows if r.get("cost_usd") is not None]
        if priced:
            lines.append(
                f"- Estimated model spend (configured USD/1M prices): ${sum(priced):.6f} across {len(priced)} priced run(s)."
            )
    lines += [
        "",
        "## Protocol and limitations",
        "",
        "- Each row is an independent run with a fresh run ID on a shared local stack. The bound is enforced by the proxy (tokens) and board/evaluator (evaluations and wall time).",
        "- `evals_to_target` is the number of budgeted evaluations consumed when the first verified candidate reached seed + 50% of the achieved seed->best gap (2 for a seed-only run).",
        "- `diversity` counts distinct behaviour signatures in the elite archive; `duplicate_rate` counts duplicate proposals rejected without a new evaluation.",
        "- Verification mismatch rate is the fraction of verification verdicts whose independent reproduction did not match (zero in normal mock runs; covered by fault-injection tests).",
        "- Team size 1 runs self-verify and are flagged `self_verified` in the ledger; they are not directly comparable to team > 1 on independence.",
    ]
    if results["mock"]:
        lines += [
            "- **Mock limitations:** fixture programs are hand-written to be valid and improving; fitness values, improvements and team-size effects are artefacts of the fixture order/concurrency and say nothing about model quality. Use `--mock` only for reproducibility/CI.",
        ]
    else:
        lines += [
            "- Real-model runs depend on the configured endpoint, quantisation, hardware and sampling temperature. Record those alongside this report; single repeats are indicative only.",
        ]
    return "\n".join(lines) + "\n"
