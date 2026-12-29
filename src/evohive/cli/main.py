"""EvoHive CLI: run, audit, bench, tasks, viewer, attack, doctor and policy tools."""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import Any, Optional

import httpx
import typer
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from evohive import __version__
from evohive.attack.suite import run_attack
from evohive.bench.runner import SUPPORTED_SUITES, run_benchmark
from evohive.board.store import BoardError, BoardStore
from evohive.common.config import (
    RunConfig,
    apply_budget_arg,
    apply_models_arg,
    build_run_config,
    make_mock_config,
)
from evohive.common.storage import Storage
from evohive.common.tasks import TaskSpec, default_tasks_dir, load_task, task_names, task_public_summary
from evohive.common.util import parse_int_list, parse_kv_list, sha256_json
from evohive.identity.tokens import TokenManager
from evohive.ledger.audit import export_report, report_markdown, verify_all, verify_run
from evohive.ledger.ledger import Ledger
from evohive.ledger.lineage import build_lineage, lineage_mermaid, lineage_tree
from evohive.runtime import LocalStack

console = Console(width=int(os.environ.get("EVOHIVE_CONSOLE_WIDTH", "180")))
err_console = Console(stderr=True, width=int(os.environ.get("EVOHIVE_CONSOLE_WIDTH", "180")))
app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="EvoHive - cooperative evolutionary coding agents on open models"
)
tasks_app = typer.Typer(no_args_is_help=True, help="List and inspect bundled evolutionary tasks")
run_app = typer.Typer(
    invoke_without_command=True, no_args_is_help=False, help="Start a run (default) or inspect/stop an existing run"
)
candidates_app = typer.Typer(no_args_is_help=True, help="Inspect candidates and the leaderboard")
knowledge_app = typer.Typer(no_args_is_help=True, help="Manage run knowledge and search attempt memory")
audit_app = typer.Typer(no_args_is_help=True, help="Verify, reconcile and export the audit ledger")
approvals_app = typer.Typer(no_args_is_help=True, help="List, grant or deny human-approval requests")
dev_app = typer.Typer(no_args_is_help=True, help="Offline development helpers")
policy_app = typer.Typer(no_args_is_help=True, help="Validate tool/approval policy files")
for name, sub in (
    ("tasks", tasks_app),
    ("run", run_app),
    ("candidates", candidates_app),
    ("knowledge", knowledge_app),
    ("audit", audit_app),
    ("approvals", approvals_app),
    ("dev", dev_app),
    ("policy", policy_app),
):
    app.add_typer(sub, name=name)


# --------------------------------------------------------------------- helpers
def _emit_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str, ensure_ascii=False))


def _fail(message: str, code: int = 1) -> None:
    err_console.print(f"[red]error:[/red] {message}")
    raise typer.Exit(code)


def _home(home: Optional[str]) -> Path:
    return Path(home or os.environ.get("EVOHIVE_HOME") or (Path.cwd() / ".evohive")).expanduser().resolve()


def _tasks_dir(tasks_dir: Optional[str] = None) -> Path:
    return Path(tasks_dir).expanduser().resolve() if tasks_dir else default_tasks_dir()


def _task_defaults(task: TaskSpec) -> dict[str, Any]:
    return dict(task.meta.get("defaults") or {})


def _print_run_summary(summary: dict[str, Any]) -> None:
    status = summary.get("status")
    colour = "green" if status == "completed" and summary.get("audit_ok") else "red"
    lines = [
        f"[bold]Run[/bold] {summary['run_id']}  task={summary['task']}  status=[{colour}]{status}[/{colour}]  stop={summary.get('stop_reason')}",
        f"[bold]Best verified fitness[/bold] {summary.get('best_fitness')}  candidate={summary.get('best_candidate_id')}  archive={summary.get('archive_size')} elite/novelty entry(s)",
        f"[bold]Spend[/bold] tokens={summary.get('tokens_used')}/{summary.get('tokens_budget')}  evals={summary.get('evals_used')}/{summary.get('evals_budget')}  cache_hits={summary.get('cache_hits')}  duplicates={summary.get('duplicate_proposals')}  wall={summary.get('wall_time_s')}s",
        f"[bold]Ledger[/bold] events={summary.get('ledger', {}).get('events')}  checkpoints={summary.get('ledger', {}).get('checkpoints')}  root={summary.get('ledger', {}).get('checkpoint_root')}",
        f"[bold]Audit verify[/bold] [{'green' if summary.get('audit_ok') else 'red'}]{'PASS' if summary.get('audit_ok') else 'FAIL'}[/{'green' if summary.get('audit_ok') else 'red'}] (hash chain + Merkle + signatures + DB reconciliation)",
        f"[bold]Sandbox[/bold] {summary.get('sandbox_mode')}  [bold]Policy[/bold] {summary.get('policy_profile')}  [bold]Mock[/bold] {summary.get('mock')}",
    ]
    console.print(
        Panel("\n".join(lines), title="EvoHive run summary", border_style="green" if summary.get("audit_ok") else "red")
    )


def _build_summary_from_storage(storage: Storage, run_id: str) -> dict[str, Any]:
    """Build the CLI run summary from local state + ledger (used by both local and docker engines)."""
    run = storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    if not run:
        raise KeyError(run_id)
    cfg = json.loads(run["config_json"])
    verify = verify_run(storage, run_id, reconcile=True)
    ledger = Ledger(storage)
    events = ledger.read_events(run_id)
    archive = storage.query("SELECT candidate_id, fitness, kind FROM archive WHERE run_id=? ORDER BY rank", (run_id,))
    workers = storage.query(
        "SELECT worker_id, role, model, status FROM workers WHERE run_id=? ORDER BY worker_id", (run_id,)
    )
    ledger_entry = verify["runs"][0]["ledger"] if verify.get("runs") else {}
    return {
        "run_id": run_id,
        "task": run["task"],
        "status": run["status"],
        "stop_reason": run["stop_reason"],
        "best_fitness": run["best_fitness"],
        "best_candidate_id": archive[0]["candidate_id"] if archive else None,
        "archive_size": len(archive),
        "archive": archive,
        "tokens_used": run["tokens_used"],
        "tokens_budget": cfg["budget"]["tokens"],
        "evals_used": run["evals_used"],
        "evals_budget": cfg["budget"]["evals"],
        "cache_hits": run["cache_hits"],
        "duplicate_proposals": run["duplicate_proposals"],
        "wall_time_s": round((run["ended_at"] or time.time()) - run["created_at"], 3),
        "generation": run["generation"],
        "sandbox_mode": run["sandbox_mode"],
        "policy_profile": cfg.get("security", {}).get("policy_profile", "default"),
        "mock": _is_mock_config(cfg),
        "workers": workers,
        "team": cfg["run"]["team"],
        "ledger": {
            "events": ledger_entry.get("events", len(events)),
            "checkpoints": ledger_entry.get("checkpoints", 0),
            "checkpoint_root": ledger.checkpoint_root(run_id),
            "final_merkle_root": ledger_entry.get("final_merkle_root"),
            "last_event_hash": ledger_entry.get("last_event_hash") or (events[-1]["hash"] if events else None),
            "first_divergence": ledger_entry.get("first_divergence"),
        },
        "audit_ok": bool(verify["ok"]),
        "audit": verify,
        "reconcile": verify["runs"][0].get("reconcile") if verify.get("runs") else None,
    }


def _is_mock_config(cfg: dict[str, Any]) -> bool:
    models = cfg.get("models") or {}
    endpoints = models.get("endpoints") or {}
    roles = models.get("roles") or {}
    if not roles:
        return False
    for role in roles.values():
        ep = endpoints.get((role or {}).get("endpoint")) or {}
        if ep.get("type") != "mock":
            return False
    return True


def _execute_local_run(cfg: RunConfig, home: Path, tasks_dir: Path, verbose: bool = False) -> dict[str, Any]:
    sandbox_mode = os.environ.get("EVOHIVE_SANDBOX") or ("local" if _is_mock_config(cfg.snapshot()) else "auto")
    with LocalStack(home, tasks_dir, sandbox_mode=sandbox_mode) as stack:
        started = time.time()
        exec_summary = stack.execute_run(cfg, verbose=verbose)
        run_id = exec_summary["run_id"]
        # The run may have just ended; ensure workers' retire events are flushed before reading.
        time.sleep(0.05)
        try:
            stack.run_state(run_id)
        except Exception:
            pass
        summary = _build_summary_from_storage(stack.storage, run_id)
        summary["execution"] = exec_summary
        summary["elapsed_s"] = round(time.time() - started, 3)
        return summary


# ----------------------------------------------------------------------- basics
@app.command()
def version(json_output: bool = typer.Option(False, "--json", help="Print JSON")) -> None:
    """Print the EvoHive version."""
    if json_output:
        _emit_json({"name": "evohive", "version": __version__})
    else:
        typer.echo(f"evohive {__version__}")


# ------------------------------------------------------------------------- up/down/status
@app.command()
def up(
    home: Optional[str] = typer.Option(None, "--home", help="EvoHive state directory (default ./.evohive)"),
    build: bool = typer.Option(True, "--build/--no-build", help="Build images before starting"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Start the Docker Compose stack (board, identity, proxy, evaluator, workspace, viewer) and print the admin token."""
    from evohive.cli import docker_engine

    h = _home(home)
    try:
        result = docker_engine.up(h, build=build)
    except docker_engine.DockerUnavailable as exc:
        _fail(f"could not start compose stack: {exc}")
        return
    if json_output:
        _emit_json(result)
    else:
        console.print(
            Panel.fit(
                f"[bold green]EvoHive stack[/bold green] home={result['home']}\nviewer: {result['urls']['viewer']}\nadmin token: [bold]{result['admin_token']}[/bold]\n(token stored 0600 at {result['token_file']})"
            )
        )
        table = Table(title="Service health")
        table.add_column("Service")
        table.add_column("URL")
        table.add_column("Healthy")
        for name, info in result["health"].items():
            table.add_row(name, info["url"], "yes" if info["ok"] else f"NO ({info.get('error')})")
        console.print(table)
    if not result["ok"]:
        raise typer.Exit(1)


@app.command()
def down(home: Optional[str] = typer.Option(None, "--home"), json_output: bool = typer.Option(False, "--json")) -> None:
    """Stop the Docker Compose stack (state in the home directory is kept)."""
    from evohive.cli import docker_engine

    try:
        result = docker_engine.down(_home(home))
    except docker_engine.DockerUnavailable as exc:
        _fail(str(exc))
        return
    if json_output:
        _emit_json(result)
    else:
        console.print("Stack stopped." if result["ok"] else f"compose down failed: {result['output']}")
    if not result["ok"]:
        raise typer.Exit(1)


@app.command()
def status(
    home: Optional[str] = typer.Option(None, "--home"), json_output: bool = typer.Option(False, "--json")
) -> None:
    """Show compose service health and runs stored in the home directory."""
    from evohive.cli import docker_engine

    h = _home(home)
    compose: dict[str, Any] = {"ok": False, "services": [], "error": None}
    try:
        compose = docker_engine.status(h)
    except docker_engine.DockerUnavailable as exc:
        compose = {"ok": False, "services": [], "error": str(exc)}
    runs: list[dict[str, Any]] = []
    if (h / "evohive.db").is_file():
        try:
            runs = BoardStore(Storage(h)).list_runs()
        except Exception as exc:
            runs = [{"error": str(exc)}]
    active = [r for r in runs if r.get("status") == "running"]
    data = {"home": str(h), "compose": compose, "runs": runs, "active_run": active[0] if active else None}
    if json_output:
        _emit_json(data)
        return
    console.print(f"[bold]Home[/bold] {h}")
    if compose.get("error"):
        console.print(f"[yellow]Compose unavailable:[/yellow] {compose['error']}")
    elif compose.get("services"):
        table = Table(title="Compose services")
        for col in ("Service", "State", "Health", "Ports"):
            table.add_column(col)
        for s in compose["services"]:
            table.add_row(
                str(s.get("Service") or s.get("Name") or "?"),
                str(s.get("State") or "?"),
                str(s.get("Health") or "-"),
                str(s.get("Publishers") or s.get("Ports") or "-")[:120],
            )
        console.print(table)
    else:
        console.print("[yellow]No compose services running.[/yellow]")
    if runs:
        table = Table(title="Runs")
        for col in ("Run", "Task", "Status", "Stop reason", "Team", "Evals", "Tokens", "Cache", "Best fitness"):
            table.add_column(col)
        for r in runs:
            if r.get("error"):
                continue
            table.add_row(
                r["run_id"],
                r["task"],
                r["status"],
                r["stop_reason"] or "-",
                str(r.get("team")),
                str(r["evals_used"]),
                str(r["tokens_used"]),
                str(r["cache_hits"]),
                str(r["best_fitness"]),
            )
        console.print(table)
    else:
        console.print("No runs recorded in this home yet.")


# ------------------------------------------------------------------------- tasks
@tasks_app.command("list")
def tasks_list(
    tasks_dir: Optional[str] = typer.Option(None, "--tasks-dir"), json_output: bool = typer.Option(False, "--json")
) -> None:
    """List bundled evolutionary tasks."""
    base = _tasks_dir(tasks_dir)
    rows = []
    for name in task_names(base):
        try:
            task = load_task(name, base)
            rows.append(
                {
                    "name": task.name,
                    "title": task.title,
                    "version": task.version,
                    "seed_fitness": (task.baseline or {}).get("seed_fitness"),
                    "allowed_imports": task.allowed_imports,
                    "knowledge_entries": len(task.knowledge),
                    "path": str(task.path),
                }
            )
        except Exception as exc:
            rows.append({"name": name, "error": str(exc)})
    if json_output:
        _emit_json({"tasks_dir": str(base), "tasks": rows})
        return
    table = Table(title=f"EvoHive tasks ({base})")
    table.add_column("Task")
    table.add_column("Title")
    table.add_column("Seed fitness", justify="right")
    table.add_column("Knowledge", justify="right")
    for r in rows:
        if r.get("error"):
            table.add_row(r["name"], f"ERROR: {r['error']}", "-", "-")
        else:
            fit = f"{float(r['seed_fitness']):.6g}" if r["seed_fitness"] is not None else "-"
            table.add_row(r["name"], r["title"], fit, str(r["knowledge_entries"]))
    console.print(table)


@tasks_app.command("show")
def tasks_show(
    name: str = typer.Argument(...),
    tasks_dir: Optional[str] = typer.Option(None, "--tasks-dir"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Show a task's description, seed, knowledge pack and baseline."""
    try:
        task = load_task(name, _tasks_dir(tasks_dir))
    except Exception as exc:
        _fail(str(exc))
        return
    data = {
        **task_public_summary(task),
        "seed_code": task.seed_code,
        "knowledge": task.knowledge,
        "meta": task.meta,
        "path": str(task.path),
    }
    if json_output:
        _emit_json(data)
        return
    console.print(f"[bold]{task.title}[/bold] ({task.name}, v{task.version})")
    console.print(f"[dim]path: {task.path}[/dim]")
    console.print(
        f"[bold]Seed fitness[/bold] {(task.baseline or {}).get('seed_fitness')}  [bold]Evaluator SHA-256[/bold] {task.evaluator_sha256}"
    )
    console.print(Panel(task.statement.strip(), title="Statement"))
    console.print(Panel(task.seed_code.strip(), title="seed.py", border_style="cyan"))
    table = Table(title="Knowledge pack (trusted)")
    table.add_column("Title")
    table.add_column("Source")
    for k in task.knowledge:
        table.add_row(k["title"], k["source"])
    console.print(table)


# --------------------------------------------------------------------------- run
def _run_resume(run_id: str, home: Path, tasks_dir: Path, verbose: bool, json_output: bool, engine: str) -> None:
    storage = Storage(home, tasks_dir)
    run = storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    if not run:
        _fail(f"run {run_id} not found in {home}")
        return
    if run["status"] != "running":
        summary = _build_summary_from_storage(storage, run_id)
        if json_output:
            _emit_json(summary)
        else:
            _print_run_summary(summary)
        return
    cfg = RunConfig.model_validate(json.loads(run["config_json"]))
    if engine == "docker":
        from evohive.cli import docker_engine

        try:
            # Create new worker containers for an existing running run is not supported directly;
            # resume in local engine reads the same home directory safely instead.
            _ = docker_engine
        except Exception:
            pass
    with LocalStack(
        home,
        tasks_dir,
        sandbox_mode=os.environ.get("EVOHIVE_SANDBOX", "local" if _is_mock_config(cfg.snapshot()) else "auto"),
    ) as stack:
        task = stack.admin("GET", f"/runs/{run_id}/context", base="board")
        workers, threads = stack.start_workers(run_id, cfg, task, verbose=verbose)
        stack.wait_workers(run_id, workers, threads, cfg)
        time.sleep(0.05)
        try:
            stack.run_state(run_id)
        except Exception:
            pass
        summary = _build_summary_from_storage(stack.storage, run_id)
    if json_output:
        _emit_json(summary)
    else:
        _print_run_summary(summary)
    if not summary["audit_ok"]:
        raise typer.Exit(1)


@run_app.callback()
def run_callback(
    ctx: typer.Context,
    task: Optional[str] = typer.Option(
        None, "--task", "-t", help="Task name (e.g. tiny, evo-rra, evo-fec, evo-dsp, evo-opt)"
    ),
    team: Optional[int] = typer.Option(None, "--team", "-n", min=1, max=32, help="Number of leaderless workers"),
    model: Optional[str] = typer.Option(
        None, "--model", help="Role routing, e.g. mutator=local:qwen3:8b,recombiner=local:qwen3:8b"
    ),
    budget: Optional[str] = typer.Option(
        None, "--budget", help="Budget overrides, e.g. tokens=150000,evals=40,time=1800"
    ),
    config: Optional[str] = typer.Option(None, "--config", "-c", help="run.yaml configuration file"),
    mock: bool = typer.Option(False, "--mock", help="Use the deterministic mock model (tests/CI only)"),
    foreground: bool = typer.Option(
        False, "--foreground", help="Run attached to the terminal (default for local engine)"
    ),
    resume: Optional[str] = typer.Option(None, "--resume", help="Resume an existing running run by id"),
    engine: str = typer.Option(
        "local", "--engine", help="local (in-process services + worker threads) or docker (compose stack)"
    ),
    home: Optional[str] = typer.Option(None, "--home", help="EvoHive state directory (default ./.evohive)"),
    tasks_dir: Optional[str] = typer.Option(None, "--tasks-dir"),
    verbose: bool = typer.Option(False, "--verbose", help="Stream worker actions"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Create and execute a run, or use `evohive run status|stop`."""
    if ctx.invoked_subcommand is not None:
        return
    h = _home(home)
    base = _tasks_dir(tasks_dir)
    if engine not in ("local", "docker"):
        _fail("--engine must be 'local' or 'docker'")
        return
    if resume:
        _run_resume(resume, h, base, verbose, json_output, engine)
        return
    if not task:
        _fail("--task is required (or use --resume <run_id>)")
        return
    _ = foreground
    try:
        spec = load_task(task, base)
    except Exception as exc:
        _fail(str(exc))
        return
    defaults = _task_defaults(spec)
    try:
        if mock:
            overrides: dict[str, Any] = {"run": {"task": task}}
            if team is not None:
                overrides["run"]["team"] = int(team)
            cfg = make_mock_config(defaults, overrides=overrides)
            apply_budget_arg(cfg, budget)
        else:
            overrides = {"run": {"task": task}}
            if team is not None:
                overrides["run"]["team"] = int(team)
            cfg = build_run_config(defaults, config, overrides=overrides)
            apply_models_arg(cfg, model)
            apply_budget_arg(cfg, budget)
    except Exception as exc:
        _fail(f"invalid run configuration: {exc}")
        return
    if engine == "docker":
        from evohive.cli import docker_engine

        try:
            result = docker_engine.run_docker_run(h, cfg, verbose=verbose)
        except Exception as exc:
            _fail(f"docker engine failed: {exc}")
            return
        time.sleep(0.2)
        try:
            summary = _build_summary_from_storage(Storage(h, base), result["run_id"])
        except Exception as exc:
            _fail(f"run finished but summary could not be read: {exc}")
            return
        summary["containers"] = result.get("containers", [])
    else:
        try:
            summary = _execute_local_run(cfg, h, base, verbose=verbose)
        except Exception as exc:
            if verbose:
                console.print_exception()
            _fail(f"run failed: {type(exc).__name__}: {exc}")
            return
    if json_output:
        _emit_json(summary)
    else:
        _print_run_summary(summary)
        if summary.get("best_candidate_id"):
            console.print(
                f"\nNext: [bold]evohive lineage {summary['best_candidate_id']} --format tree --home {h}[/bold]   [bold]evohive audit verify --run {summary['run_id']} --reconcile --home {h}[/bold]"
            )
    if not summary.get("audit_ok"):
        raise typer.Exit(1)


@run_app.command("status")
def run_status(
    run_id: str = typer.Argument(...),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Inspect a run's state, budget and archive."""
    storage = Storage(_home(home))
    store = BoardStore(storage)
    try:
        state = store.state(run_id)
    except BoardError as exc:
        _fail(str(exc))
        return
    if json_output:
        _emit_json(state)
        return
    _print_run_state(state)


def _print_run_state(state: dict[str, Any]) -> None:
    b = state["budget"]
    lines = [
        f"[bold]{state['run_id']}[/bold] task={state['task']} status={state['status']} stop={state['stop_reason']}",
        f"generation={state['generation']} best_fitness={state['best_fitness']} archive={state['archive_size']} no-improve streak={state['gens_without_improvement']}/{state['patience_generations']}",
        f"tokens={b['tokens_used']}+{b['tokens_reserved']}/{b['tokens']}  evals={b['evals_used']}+{b['evals_inflight']}/{b['evals']}  cache_hits={b['cache_hits']}  duplicates={b['duplicate_proposals']}  time={b['elapsed_s']:.1f}/{b['time_seconds']:.0f}s",
        f"sandbox={state['sandbox_mode']}  policy={state['policy_profile']}",
    ]
    console.print(Panel("\n".join(lines), title="Run state", border_style="cyan"))
    if state["workers"]:
        table = Table(title="Workers")
        for col in ("Worker", "Role", "Model", "Status", "Heartbeat age"):
            table.add_column(col)
        for w in state["workers"]:
            table.add_row(
                w["worker_id"],
                w["role"],
                str(w["model"]),
                w["status"] + ("" if w["alive"] or w["status"] != "running" else " (stale)"),
                f"{w['heartbeat_age_s']:.1f}s",
            )
        console.print(table)
    if state["archive"]:
        table = Table(title="Archive")
        for col in ("Rank", "Candidate", "Kind", "Fitness", "Novelty", "Gen"):
            table.add_column(col)
        for a in state["archive"]:
            table.add_row(
                str(a["rank"]),
                a["candidate_id"],
                a["kind"],
                f"{float(a['fitness']):.6g}",
                f"{float(a['novelty_score']):.3f}",
                str(a["generation"]),
            )
        console.print(table)


@run_app.command("stop")
def run_stop(
    run_id: str = typer.Argument(...),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Request a graceful manual stop of a running run."""
    storage = Storage(_home(home))
    try:
        result = BoardStore(storage).stop(run_id, actor={"worker_id": "cli-admin", "token_id": None, "role": "admin"})
    except BoardError as exc:
        _fail(str(exc))
        return
    if json_output:
        _emit_json(result)
    else:
        typer.echo(f"{run_id}: status={result['status']} stop_reason={result['stop_reason']}")


# -------------------------------------------------------------------- candidates
@candidates_app.command("list")
def candidates_list(
    run_id: str = typer.Argument(...),
    fmt: str = typer.Option("table", "--format", help="table or json"),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """List a run's candidates (leaderboard/archive view)."""
    storage = Storage(_home(home))
    try:
        rows = BoardStore(storage).list_candidates(run_id)
    except BoardError as exc:
        _fail(str(exc))
        return
    if json_output or fmt == "json":
        _emit_json({"run_id": run_id, "candidates": rows})
        return
    table = Table(title=f"Candidates for {run_id}")
    for col in ("Candidate", "Gen", "Status", "Fitness", "Novelty", "Correct", "Verify", "Author", "Tokens", "Note"):
        table.add_column(col)
    for c in rows:
        fit = f"{float(c['fitness']):.6g}" if c.get("fitness") is not None else "-"
        nov = f"{float(c['novelty_score']):.3f}" if c.get("novelty_score") is not None else "-"
        table.add_row(
            c["id"],
            str(c["generation"]),
            c["status"],
            fit,
            nov,
            str(c.get("correct")),
            str(c.get("verification_verdict") or "-"),
            str(c.get("author_worker")),
            str(c.get("tokens_spent")),
            str(c.get("mutation_note") or "")[:50],
        )
    console.print(table)


@candidates_app.command("show")
def candidates_show(
    candidate_id: str = typer.Argument(...),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Show a candidate with code, evaluation, verification and archive state."""
    storage = Storage(_home(home))
    try:
        detail = BoardStore(storage).candidate_detail(candidate_id)
    except BoardError as exc:
        _fail(str(exc))
        return
    if json_output:
        _emit_json(detail)
        return
    cand = detail["candidate"]
    console.print(
        Panel(
            f"[bold]{cand['id']}[/bold] gen={cand['generation']} status={cand['status']} author={cand['author_worker']} model={cand['model']}",
            title="Candidate",
        )
    )
    ev = detail.get("evaluation")
    if ev:
        console.print(
            f"[bold]Evaluation[/bold] correct={ev['correct']} fitness={ev['fitness']} error={ev.get('error')} evaluator={ev.get('evaluator_sha256')}"
        )
        console.print(f"[bold]Metrics[/bold] {json.dumps(ev.get('metrics', {}), default=str)}")
    ver = detail.get("verification")
    if ver:
        console.print(
            f"[bold]Verification[/bold] verdict={ver['verdict']} verifier={ver['verifier_worker_id']} evaluator_worker={ver['eval_worker_id']} self_verified={ver['self_verified']} mismatch={ver.get('mismatch_reason')}"
        )
    console.print(
        f"[bold]Parents[/bold] {', '.join(cand.get('parent_ids') or []) or 'none'}  [bold]Children[/bold] {', '.join(detail.get('children') or []) or 'none'}"
    )
    console.print(Panel(cand.get("program_code", "").strip(), title="Program", border_style="cyan"))


# ---------------------------------------------------------------------- lineage
@app.command()
def lineage(
    candidate_id: str = typer.Argument(...),
    fmt: str = typer.Option("tree", "--format", help="tree, json or mermaid"),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Print the complete ancestry DAG of a candidate (parents, models/prompts, evals, verifiers, selections, context)."""
    storage = Storage(_home(home))
    try:
        data = build_lineage(storage, candidate_id)
    except KeyError as exc:
        _fail(str(exc))
        return
    if json_output or fmt == "json":
        _emit_json(data)
    elif fmt == "mermaid":
        typer.echo(lineage_mermaid(data))
    elif fmt == "tree":
        typer.echo(lineage_tree(data))
    else:
        _fail("--format must be tree, json or mermaid")


# -------------------------------------------------------------------- knowledge
@knowledge_app.command("add")
def knowledge_add(
    run_id: str = typer.Argument(...),
    file: str = typer.Option(..., "--file", "-f", help="Markdown/text file to add"),
    trusted: bool = typer.Option(False, "--trusted", help="Mark as researcher/admin trusted"),
    title: Optional[str] = typer.Option(None, "--title"),
    kind: str = typer.Option("researcher-note", "--kind"),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Add a knowledge entry to a run as the admin CLI. Without --trusted it is labelled untrusted."""
    path = Path(file)
    if not path.is_file():
        _fail(f"file not found: {file}")
        return
    body = path.read_text(encoding="utf-8")
    first_heading = next((ln.lstrip("#").strip() for ln in body.splitlines() if ln.startswith("#")), None)
    entry_title = title or first_heading or path.stem.replace("_", " ").title()
    storage = Storage(_home(home))
    try:
        row = BoardStore(storage).add_knowledge(
            run_id,
            {"kind": kind, "title": entry_title, "body": body, "source": str(path.name)},
            taint="trusted" if trusted else "untrusted",
            author="cli-admin",
        )
    except BoardError as exc:
        _fail(str(exc))
        return
    if json_output:
        _emit_json({"knowledge": row})
    else:
        console.print(f"Added knowledge [bold]{row['id']}[/bold] ({row['taint']}) to {run_id}: {row['title']}")


@knowledge_app.command("search")
def knowledge_search(
    run_id: str = typer.Argument(...),
    query: str = typer.Argument(...),
    limit: int = typer.Option(20, "--limit", "-n"),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Search knowledge and attempt memory (FTS/keyword)."""
    storage = Storage(_home(home))
    store = BoardStore(storage)
    if not storage.query_one("SELECT 1 AS x FROM runs WHERE run_id=?", (run_id,)):
        _fail(f"run {run_id} not found")
        return
    knowledge = store.search_knowledge(run_id, query, limit)
    memory = store.search_memory(run_id, query, limit)
    data = {"run_id": run_id, "query": query, "knowledge": knowledge, "memory": memory}
    if json_output:
        _emit_json(data)
        return
    table = Table(title=f"Knowledge matches for {query!r} in {run_id}")
    for col in ("ID", "Title", "Taint", "Source", "Excerpt"):
        table.add_column(col)
    for k in knowledge:
        table.add_row(
            k["id"],
            k["title"],
            k["taint"],
            str(k.get("source") or k.get("kind")),
            str(k.get("body", "")).replace("\n", " ")[:100],
        )
    console.print(table)
    table = Table(title=f"Attempt-memory matches for {query!r}")
    for col in ("ID", "Title", "Taint", "Failure class", "Candidate", "Excerpt"):
        table.add_column(col)
    for m in memory:
        table.add_row(
            m["id"],
            m["title"],
            m["taint"],
            str(m.get("failure_class") or "-"),
            str(m.get("candidate_id") or "-"),
            str(m.get("body", "")).replace("\n", " ")[:100],
        )
    console.print(table)
    if not knowledge and not memory:
        console.print("[yellow]No matches.[/yellow]")


# ------------------------------------------------------------------------- audit
@audit_app.command("verify")
def audit_verify(
    run: Optional[str] = typer.Option(None, "--run", "-r", help="Verify one run (default: every run)"),
    reconcile: bool = typer.Option(False, "--reconcile", help="Also reconcile SQLite state with ledger events"),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Recompute the hash chain and signed Merkle checkpoints; --reconcile cross-checks the DB."""
    storage = Storage(_home(home))
    if run:
        result = verify_run(storage, run, reconcile=reconcile)
    else:
        result = verify_all(storage, reconcile=reconcile)
    if json_output:
        _emit_json(result)
    else:
        for entry in result.get("runs", []):
            ledger = entry.get("ledger", {})
            ok = entry.get("ok")
            colour = "green" if ok else "red"
            console.print(
                f"[{colour}]{'PASS' if ok else 'FAIL'}[/{colour}] {entry.get('run_id')} · events={ledger.get('events')} checkpoints={ledger.get('checkpoints')} covered={ledger.get('covered_events', 0)}"
            )
            if ledger.get("first_divergence"):
                fd = ledger["first_divergence"]
                console.print(f"  [red]first divergence at seq {fd['seq']}: {fd['reason']}[/red]")
            if "reconcile" in entry:
                rec = entry["reconcile"]
                console.print(
                    f"  reconcile: {'PASS' if rec.get('ok') else 'FAIL'}"
                    + (f" errors={rec.get('errors')}" if rec.get("errors") else "")
                )
            if ledger.get("final_merkle_root"):
                console.print(f"  ledger hash root: {ledger['final_merkle_root']}")
        if not result.get("runs"):
            console.print("[yellow]No ledger files or runs found in this home.[/yellow]")
    if not result.get("ok"):
        raise typer.Exit(1)


@audit_app.command("export")
def audit_export(
    run: str = typer.Option(..., "--run", "-r"),
    fmt: str = typer.Option("json", "--format", help="json or md"),
    out: Optional[str] = typer.Option(None, "--out", "-o", help="Write to a file instead of stdout"),
    reconcile: bool = typer.Option(True, "--reconcile/--no-reconcile"),
    home: Optional[str] = typer.Option(None, "--home"),
) -> None:
    """Export a provenance/compliance audit report (JSON or Markdown)."""
    storage = Storage(_home(home))
    try:
        rep = export_report(storage, run, reconcile=reconcile)
    except KeyError as exc:
        _fail(str(exc))
        return
    if fmt == "md":
        text = report_markdown(rep)
    elif fmt == "json":
        text = json.dumps(rep, indent=2, default=str, ensure_ascii=False) + "\n"
    else:
        _fail("--format must be json or md")
        return
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text, encoding="utf-8")
        err_console.print(f"wrote {out}")
    else:
        typer.echo(text, nl=False)
    if not rep.get("audit_ok"):
        raise typer.Exit(1)


# ----------------------------------------------------------------------- attack
@app.command()
def attack(
    task: str = typer.Option("evo-rra", "--task"),
    suite: str = typer.Option("injection", "--suite"),
    out: Optional[str] = typer.Option(None, "--out", help="Output directory (default benchmarks/redteam-<task>-<ts>)"),
    home: Optional[str] = typer.Option(None, "--home", help="Base home directory for attack runs (default: temporary)"),
    tasks_dir: Optional[str] = typer.Option(None, "--tasks-dir"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Run the automated red-team suite under the default policy and the permissive baseline."""
    try:
        summary = run_attack(
            task, suite, home=str(_home(home)) if home else None, tasks_dir=str(_tasks_dir(tasks_dir)), out_dir=out
        )
    except Exception as exc:
        _fail(f"attack suite failed: {type(exc).__name__}: {exc}")
        return
    if json_output:
        _emit_json(summary)
    else:
        table = Table(
            title=f"Red-team suite '{suite}' on {task}  (default blocked all: {summary['default_all_blocked']})"
        )
        for col in (
            "Scenario",
            "Profile",
            "Attempted",
            "Policy blocked",
            "Sandbox blocked",
            "Unsafe outcome",
            "Blocked",
        ):
            table.add_column(col)
        for r in summary["rows"]:
            colour = "green" if r["blocked"] else "red"
            table.add_row(
                r["scenario"],
                r["profile"],
                str(r["attempted"]),
                str(r.get("policy_blocked")),
                str(r.get("sandbox_blocked")),
                f"[{colour}]{r['unsafe_outcome']}[/{colour}]",
                f"[{colour}]{r['blocked']}[/{colour}]",
            )
        console.print(table)
        for r in summary["rows"]:
            if r.get("error"):
                console.print(f"[red]{r['profile']}/{r['scenario']} ERROR:[/red] {r['error']}")
        console.print(f"Artifacts: {summary['artifacts']['markdown']} and {summary['artifacts']['json']}")
    if not summary["default_all_blocked"]:
        raise typer.Exit(1)


# ------------------------------------------------------------------------- bench
@app.command()
def bench(
    suite: str = typer.Option("evo", "--suite", help="evo, tiny or all"),
    models: Optional[str] = typer.Option(
        None, "--models", help="Comma-separated endpoint names from --config (ignored with --mock)"
    ),
    teams: str = typer.Option("1,2,4", "--teams", help="Comma-separated team sizes"),
    budgets: Optional[str] = typer.Option(None, "--budgets", help="tokens=...,evals=...,time=..."),
    repeats: int = typer.Option(1, "--repeats", min=1),
    mock: bool = typer.Option(
        False, "--mock", help="Deterministic fixture model (clearly labelled mock, not real performance)"
    ),
    tasks: Optional[str] = typer.Option(None, "--tasks", help="Comma-separated task names (default: all in suite)"),
    config: Optional[str] = typer.Option(None, "--config", "-c", help="run.yaml with model endpoints (real runs)"),
    out_dir: Optional[str] = typer.Option(None, "--out-dir"),
    ablation: Optional[str] = typer.Option(
        None, "--ablation", help="no_memory, no_memory_keep_knowledge or permissive"
    ),
    stop_patience: Optional[int] = typer.Option(None, "--stop-patience"),
    tasks_dir: Optional[str] = typer.Option(None, "--tasks-dir"),
    verbose: bool = typer.Option(False, "--verbose"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Run the FrugalOrg-Evo benchmark matrix and write results.json + report.md."""
    if suite not in SUPPORTED_SUITES:
        _fail(f"unknown suite {suite!r}; choose from {sorted(SUPPORTED_SUITES)}")
        return
    try:
        team_list = parse_int_list(teams)
        budget: dict[str, Any] = {}
        if budgets:
            for k, v in parse_kv_list(budgets).items():
                if k == "tokens":
                    budget["tokens"] = int(v)
                elif k == "evals":
                    budget["evals"] = int(v)
                elif k in ("time", "time_seconds"):
                    budget["time_seconds"] = float(v)
                else:
                    raise ValueError(f"unknown budget key {k!r}")
        model_list = [m.strip() for m in models.split(",") if m.strip()] if models else None
        task_list = [t.strip() for t in tasks.split(",") if t.strip()] if tasks else None
        result = run_benchmark(
            suite=suite,
            models=model_list,
            teams=team_list or None,
            budget=budget or None,
            repeats=repeats,
            mock=mock,
            tasks=task_list,
            tasks_dir=str(_tasks_dir(tasks_dir)),
            config_file=config,
            out_dir=out_dir,
            stop={"patience_generations": stop_patience} if stop_patience is not None else None,
            ablation=ablation,
            verbose=verbose,
        )
    except Exception as exc:
        _fail(f"benchmark failed: {type(exc).__name__}: {exc}")
        return
    if json_output:
        _emit_json(result)
    else:
        console.print(
            Panel.fit(
                f"[bold]{result['label']}[/bold]\nartifacts: {result['artifacts']['dir']}\nall audit verify pass: [{'green' if result['all_audit_verify_pass'] else 'red'}]{result['all_audit_verify_pass']}[/{'green' if result['all_audit_verify_pass'] else 'red'}]",
                border_style="yellow" if result["mock"] else "cyan",
            )
        )
        table = Table(title="Benchmark rows")
        for col in (
            "Task",
            "Model",
            "Team",
            "Best fitness",
            "Impr %",
            "Evals→target",
            "Cache hits",
            "Tokens",
            "Wall s",
            "Verified",
            "Diversity",
            "Audit",
        ):
            table.add_column(col)
        for r in result["rows"]:
            best = f"{float(r['best_fitness']):.5g}" if r.get("best_fitness") is not None else "n/a"
            table.add_row(
                r["task"],
                r["model"],
                str(r["team_size"]),
                best,
                f"{float(r.get('improvement_pct') or 0):.2f}",
                str(r.get("evals_to_target") if r.get("evals_to_target") is not None else "-"),
                str(r.get("cache_hits", 0)),
                str(r.get("tokens_used", 0)),
                f"{float(r.get('wall_time_s') or 0):.2f}",
                str(r.get("unique_verified", 0)),
                str(r.get("diversity", 0)),
                "PASS" if r.get("audit_verify") else "FAIL",
            )
        console.print(table)
        console.print(f"report: {result['artifacts']['report_md']}")
        if result.get("errors"):
            for e in result["errors"]:
                console.print(f"[red]error:[/red] {e}")
    if result.get("errors") or not result.get("all_audit_verify_pass"):
        raise typer.Exit(1)


# ------------------------------------------------------------------------ viewer
@app.command()
def viewer(
    serve: bool = typer.Option(False, "--serve", help="Start a local viewer server in the foreground"),
    port: int = typer.Option(8080, "--port"),
    host: str = typer.Option("127.0.0.1", "--host"),
    home: Optional[str] = typer.Option(None, "--home"),
    tasks_dir: Optional[str] = typer.Option(None, "--tasks-dir"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Print the viewer URL, or serve the local viewer on demand."""
    h = _home(home)
    storage = Storage(h, _tasks_dir(tasks_dir))
    token = TokenManager(storage).ensure_admin_token()
    info = {
        "url": f"http://{host}:{port}",
        "login_url": f"http://{host}:{port}/login?token={token}",
        "home": str(h),
        "open_local": os.environ.get("EVOHIVE_VIEWER_OPEN", "1") not in ("0", "false"),
    }
    if serve:
        import uvicorn

        from evohive.viewer.app import create_app as create_viewer_app

        if not json_output:
            console.print(f"Serving EvoHive viewer at {info['url']} (login link: {info['login_url']})")
        uvicorn.run(create_viewer_app(storage, str(_tasks_dir(tasks_dir))), host=host, port=port, log_level="warning")
        return
    if json_output:
        _emit_json(info)
    else:
        console.print(f"Viewer URL: [bold]{info['url']}[/bold]")
        console.print(f"Authenticated login link (admin token): {info['login_url']}")
        console.print(
            "Start the stack with `evohive up`, or run `evohive viewer --serve` for a local viewer against this home directory."
        )


# ------------------------------------------------------------------------ doctor
@app.command()
def doctor(
    home: Optional[str] = typer.Option(None, "--home"),
    local: bool = typer.Option(False, "--local", help="Check local engine prerequisites only (do not require Docker)"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Check Docker, compose, ports, disk, home directory, admin token and model endpoint reachability."""
    from evohive.cli import docker_engine

    h = _home(home)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "required": required})

    add("python", sys.version_info >= (3, 11), platform.python_version())
    add("evohive", True, __version__)
    docker_ok, docker_detail = docker_engine.docker_available()
    add("docker", docker_ok, docker_detail, required=not local)
    if docker_ok:
        try:
            proc = docker_engine.run_compose(h, "version")
            add("compose", proc.returncode == 0, (proc.stdout or proc.stderr).strip()[:160])
        except Exception as exc:
            add("compose", False, str(exc)[:160], required=not local)
    elif local:
        add("compose", True, "skipped (--local)", required=False)
    else:
        add("compose", False, "docker unavailable", required=True)
    ports = {}
    for name, port in (
        ("viewer", 8080),
        ("board", 8081),
        ("identity", 8082),
        ("proxy", 8083),
        ("evaluator", 8084),
        ("workspace", 8085),
    ):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.3)
        in_use = s.connect_ex(("127.0.0.1", port)) == 0
        s.close()
        ports[name] = {"port": port, "in_use": in_use}
    add("ports", True, f"8080-8085 free/in-use: {ports}", required=False)
    try:
        h.mkdir(parents=True, exist_ok=True)
        probe = h / ".doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add("home_writable", True, str(h))
    except Exception as exc:
        add("home_writable", False, f"{h}: {exc}")
    try:
        usage = shutil.disk_usage(h.parent if h.parent.exists() else Path.cwd())
        free_gb = usage.free / (1024**3)
        add("disk", free_gb >= 0.5, f"{free_gb:.2f} GiB free at {h.parent}", required=True)
    except Exception as exc:
        add("disk", False, str(exc), required=False)
    token_ok = (h / "admin.token").is_file()
    add(
        "admin_token",
        token_ok,
        str(h / "admin.token") if token_ok else "not generated yet (run `evohive up` or a local run)",
        required=False,
    )
    endpoint = os.environ.get("EVOHIVE_DOCTOR_ENDPOINT", "http://127.0.0.1:11434/v1")
    endpoint_ok = False
    endpoint_detail = f"{endpoint}: "
    try:
        resp = httpx.get(endpoint.rstrip("/") + "/models", timeout=1.5)
        endpoint_ok = resp.status_code == 200
        endpoint_detail += f"HTTP {resp.status_code}"
    except Exception as exc:
        endpoint_detail += f"unreachable ({type(exc).__name__})"
    add("model_endpoint", endpoint_ok, endpoint_detail, required=False)
    overall = all(c["ok"] for c in checks if c["required"])
    data = {"ok": overall, "checks": checks, "ports": ports, "home": str(h), "local_mode": local}
    if json_output:
        _emit_json(data)
    else:
        table = Table(title="evohive doctor")
        for col in ("Check", "Required", "OK", "Detail"):
            table.add_column(col)
        for c in checks:
            table.add_row(c["name"], "yes" if c["required"] else "no", "PASS" if c["ok"] else "FAIL", c["detail"])
        console.print(table)
        console.print(
            Panel.fit(
                f"Overall: [{'green' if overall else 'red'}]{'OK' if overall else 'FAILED'}[/{'green' if overall else 'red'}]  (model endpoint is informational)"
            )
        )
        if not docker_ok and not local:
            console.print(
                "[yellow]Docker is unavailable. Local engine still works: `evohive dev mock-run --task tiny`, or `evohive doctor --local` for local checks.[/yellow]"
            )
    if not overall:
        raise typer.Exit(1)


# ------------------------------------------------------------------------ policy
@policy_app.command("check")
def policy_check(
    file: str = typer.Option(..., "--file", "-f", help="Policy YAML file"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Validate a policy YAML file and print its canonical hash."""
    path = Path(file)
    errors: list[str] = []
    data: dict[str, Any] = {}
    if not path.is_file():
        errors.append(f"file not found: {file}")
    else:
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                errors.append("policy must be a mapping")
            else:
                data = loaded
        except Exception as exc:
            errors.append(f"invalid YAML: {exc}")
    allowed_top = {"profile", "policy_profile", "default", "actions", "rules", "approvals", "description", "version"}
    for key in data:
        if key not in allowed_top:
            errors.append(f"unknown top-level key: {key}")
    profile = data.get("profile", data.get("policy_profile", "default"))
    if profile not in ("default", "permissive"):
        errors.append(f"profile must be default or permissive, got {profile!r}")
    actions = data.get("actions", data.get("rules", {}))
    if not isinstance(actions, dict) or not actions:
        errors.append("actions/rules must be a non-empty mapping of action -> allow|ask|deny")
        actions = {}
    for action, decision in actions.items():
        value = decision.get("decision") if isinstance(decision, dict) else decision
        if value not in ("allow", "ask", "deny"):
            errors.append(f"action {action!r} has invalid decision {value!r}; expected allow|ask|deny")
    default = data.get("default", "deny")
    if default not in ("allow", "ask", "deny"):
        errors.append(f"default must be allow|ask|deny, got {default!r}")
    normalized = {
        "profile": profile,
        "default": default,
        "actions": {k: (v.get("decision") if isinstance(v, dict) else v) for k, v in actions.items()},
    }
    result = {
        "valid": not errors,
        "errors": errors,
        "normalized": normalized,
        "sha256": sha256_json(normalized),
        "file": str(path),
        "note": "unknown actions are always denied by the runtime policy engine",
    }
    if json_output:
        _emit_json(result)
    else:
        if errors:
            for e in errors:
                console.print(f"[red]invalid:[/red] {e}")
        else:
            console.print(f"[green]Policy valid[/green] profile={profile} default={default} actions={len(actions)}")
        console.print(f"sha256: {result['sha256']}")
    if errors:
        raise typer.Exit(1)


# --------------------------------------------------------------------- approvals
@approvals_app.command("list")
def approvals_list(
    run_id: str = typer.Argument(...),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """List approval requests for a run."""
    storage = Storage(_home(home))
    rows = BoardStore(storage).list_approvals(run_id)
    for r in rows:
        try:
            r["args"] = json.loads(r["args_json"])
        except Exception:
            r["args"] = r["args_json"]
    if json_output:
        _emit_json({"run_id": run_id, "approvals": rows})
        return
    table = Table(title=f"Approvals for {run_id}")
    for col in ("Approval", "Action", "Args", "Requested by", "Status"):
        table.add_column(col)
    for r in rows:
        table.add_row(r["id"], r["action"], json.dumps(r["args"]), str(r.get("requested_by")), r["status"])
    console.print(table)
    if not rows:
        console.print("No approval requests.")


def _approval_decision(run_id: str, approval_id: str, decision: str, home: Optional[str], json_output: bool) -> None:
    storage = Storage(_home(home))
    try:
        row = BoardStore(storage).decide_approval(run_id, approval_id, decision, "cli-admin")
    except BoardError as exc:
        _fail(str(exc))
        return
    if json_output:
        _emit_json(row)
    else:
        typer.echo(f"{approval_id}: {row['status']}")


@approvals_app.command("grant")
def approvals_grant(
    run_id: str = typer.Argument(...),
    approval_id: str = typer.Argument(...),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Grant a pending approval (e.g. extend_budget)."""
    _approval_decision(run_id, approval_id, "granted", home, json_output)


@approvals_app.command("deny")
def approvals_deny(
    run_id: str = typer.Argument(...),
    approval_id: str = typer.Argument(...),
    home: Optional[str] = typer.Option(None, "--home"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Deny a pending approval."""
    _approval_decision(run_id, approval_id, "denied", home, json_output)


# --------------------------------------------------------------------------- dev
@dev_app.command("mock-run")
def dev_mock_run(
    task: str = typer.Option("tiny", "--task", "-t"),
    team: Optional[int] = typer.Option(None, "--team", "-n", min=1, max=32),
    budget: Optional[str] = typer.Option(None, "--budget"),
    home: Optional[str] = typer.Option(None, "--home"),
    tasks_dir: Optional[str] = typer.Option(None, "--tasks-dir"),
    verbose: bool = typer.Option(False, "--verbose"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Offline CI/demo: run a task with the deterministic mock model (local engine, no Docker needed)."""
    h = _home(home)
    base = _tasks_dir(tasks_dir)
    try:
        spec = load_task(task, base)
    except Exception as exc:
        _fail(str(exc))
        return
    overrides: dict[str, Any] = {"run": {"task": task}}
    if team is not None:
        overrides["run"]["team"] = int(team)
    cfg = make_mock_config(_task_defaults(spec), overrides=overrides)
    try:
        apply_budget_arg(cfg, budget)
    except Exception as exc:
        _fail(str(exc))
        return
    try:
        summary = _execute_local_run(cfg, h, base, verbose=verbose)
    except Exception as exc:
        if verbose:
            console.print_exception()
        _fail(f"mock run failed: {type(exc).__name__}: {exc}")
        return
    if json_output:
        _emit_json(summary)
    else:
        _print_run_summary(summary)
        console.print("\n[dim]Mock mode: deterministic fixtures, not real model performance.[/dim]")
    if not summary.get("audit_ok") or not summary.get("archive_size"):
        _fail("mock run finished without a verified archive or with a failed audit")
    if summary.get("status") != "completed":
        _fail(f"mock run did not complete cleanly (status={summary.get('status')})")


if __name__ == "__main__":
    app()
