"""Board store: the deterministic, transactional heart of EvoHive.

Every state change happens in one SQLite transaction together with an outbox
insert. ``flush_outbox`` later appends those events to the hash-chained ledger,
so a crash can delay but never silently lose an audit event.
"""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from evohive.common.config import RunConfig
from evohive.common.constraints import normalized_ast_sha
from evohive.common.storage import Storage
from evohive.common.tasks import TaskSpec, default_tasks_dir, load_task, task_public_summary
from evohive.common.util import canonical_json, new_id, sha256_text
from evohive.workspace.cas import BlobStore

from .selection import compute_archive, policy_hash

MAX_WORK_ATTEMPTS = 3  # initial try + 2 retries
TOKEN_RESERVATION_STALE_S = 600.0
LEASE_KINDS = {"evaluate", "verify", "select", "mutate"}


class BoardError(Exception):
    def __init__(self, status_code: int, reason: str, detail: Any = None, extra: dict[str, Any] | None = None):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.status_code = status_code
        self.reason = reason
        self.detail = detail
        self.extra = extra or {}


def _actor(
    worker_id: str | None = None, token_id: str | None = None, role: str | None = None, **extra: Any
) -> dict[str, Any]:
    out = {"worker_id": worker_id, "token_id": token_id, "role": role}
    out.update(extra)
    return out


def failure_class_for_error(error: str | None) -> str | None:
    if not error:
        return None
    e = error.lower()
    if e.startswith("constraint_violation"):
        return "policy_denied"
    if "evaluator_timeout" in e or "timed out" in e or "timeout" in e:
        return "evaluator_timeout"
    if "evaluator_error" in e:
        return "evaluator_error"
    if "syntax" in e or "invalid" in e or "missing" in e:
        return "invalid_program"
    return None


class BoardStore:
    def __init__(self, storage: Storage, tasks_dir: Any = None):
        self.storage = storage
        self.tasks_dir = tasks_dir or storage.tasks_dir or default_tasks_dir()
        self.blobs = BlobStore(storage)

    # ------------------------------------------------------------------ helpers
    def _event(
        self,
        conn,
        run_id: str,
        kind: str,
        payload: dict[str, Any],
        actor: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> None:
        self.storage.enqueue_event(conn, run_id, kind, payload, actor=actor, task_id=task_id)

    def _run_row(self, conn, run_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self.storage.query_one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if not run:
            raise BoardError(404, "run_not_found", run_id)
        return run

    def get_config(self, run: dict[str, Any] | str) -> RunConfig:
        row = self.get_run(run) if isinstance(run, str) else run
        return RunConfig.model_validate(json.loads(row["config_json"]))

    def list_runs(self) -> list[dict[str, Any]]:
        rows = self.storage.query("SELECT * FROM runs ORDER BY created_at DESC")
        out = []
        for r in rows:
            cfg = json.loads(r["config_json"])
            out.append(
                {
                    "run_id": r["run_id"],
                    "task": r["task"],
                    "status": r["status"],
                    "stop_reason": r["stop_reason"],
                    "team": cfg.get("run", {}).get("team"),
                    "created_at": r["created_at"],
                    "ended_at": r["ended_at"],
                    "tokens_used": r["tokens_used"],
                    "evals_used": r["evals_used"],
                    "cache_hits": r["cache_hits"],
                    "generation": r["generation"],
                    "best_fitness": r["best_fitness"],
                    "sandbox_mode": r["sandbox_mode"],
                    "policy_profile": cfg.get("security", {}).get("policy_profile", "default"),
                }
            )
        return out

    def _task(self, name: str) -> TaskSpec:
        return load_task(name, self.tasks_dir)

    # ------------------------------------------------------------------ create
    def create_run(
        self, task_name: str, config: dict[str, Any] | RunConfig, actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        task = self._task(task_name)
        cfg = config if isinstance(config, RunConfig) else RunConfig.model_validate(config)
        cfg.run.task = task.name
        snapshot = cfg.snapshot()
        config_json = canonical_json(snapshot)
        config_sha = sha256_text(config_json)
        now = time.time()
        run_id = new_id("r")
        while self.storage.query_one("SELECT 1 AS x FROM runs WHERE run_id=?", (run_id,)):
            run_id = new_id("r")
        seed_code = task.seed_code
        seed_sha = self.blobs.put(seed_code)
        seed_ast = normalized_ast_sha(seed_code) or sha256_text(seed_code)
        seed_id = new_id("c")
        task_json = json.dumps(task_public_summary(task), sort_keys=True)
        max_bytes = int(task.limits.get("max_program_bytes", 20000))
        if len(seed_code.encode("utf-8")) > max_bytes:
            raise BoardError(400, "seed_too_large")
        with self.storage.tx() as conn:
            conn.execute(
                "INSERT INTO runs(run_id, task, config_json, config_sha256, task_json, status, created_at, generation) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (run_id, task.name, config_json, config_sha, task_json, "running", now, 0),
            )
            self._event(
                conn,
                run_id,
                "run.created",
                {
                    "run_id": run_id,
                    "task": task.name,
                    "title": task.title,
                    "config_sha256": config_sha,
                    "team": cfg.run.team,
                    "seed_candidate_id": seed_id,
                    "baseline": task.baseline,
                },
                actor=actor or _actor(role="admin"),
                task_id=task.name,
            )
            self._event(
                conn,
                run_id,
                "config.snapshot",
                {"config": snapshot, "config_sha256": config_sha, "task_sha256": task.seed_sha256},
                actor=actor or _actor(role="admin"),
                task_id=task.name,
            )
            for k in task.knowledge:
                kid = new_id("k")
                conn.execute(
                    "INSERT INTO knowledge(id, run_id, kind, title, body, source, taint, author, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (kid, run_id, k["kind"], k["title"], k["body"], k["source"], k["taint"], k["author"], now),
                )
                self._fts_insert(conn, "knowledge_fts", kid, run_id, k["title"], k["body"])
                self._event(
                    conn,
                    run_id,
                    "knowledge.posted",
                    {
                        "id": kid,
                        "kind": k["kind"],
                        "title": k["title"],
                        "source": k["source"],
                        "taint": k["taint"],
                        "author": k["author"],
                        "body_sha256": sha256_text(k["body"]),
                    },
                    actor=_actor(worker_id="task-pack", role="task-pack"),
                    task_id=task.name,
                )
            conn.execute(
                "INSERT INTO candidates(id, run_id, program_sha256, normalized_ast_sha, parent_ids, generation, author_worker, role, model, "
                "prompt_sha256, mutation_note, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    seed_id,
                    run_id,
                    seed_sha,
                    seed_ast,
                    "[]",
                    0,
                    "task-pack",
                    "seed",
                    "seed",
                    task.seed_sha256,
                    "Seed program from task pack",
                    "proposed",
                    now,
                ),
            )
            self._event(
                conn,
                run_id,
                "candidate.proposed",
                {
                    "candidate_id": seed_id,
                    "program_sha256": seed_sha,
                    "normalized_ast_sha": seed_ast,
                    "parent_ids": [],
                    "generation": 0,
                    "author_worker": "task-pack",
                    "role": "seed",
                    "model": "seed",
                    "prompt_sha256": task.seed_sha256,
                    "mutation_note": "Seed program from task pack",
                    "model_call_ids": [],
                    "tokens_spent": 0,
                    "context_refs": {},
                    "taint_sources": [],
                    "is_seed": True,
                },
                actor=_actor(worker_id="task-pack", role="seed"),
                task_id=task.name,
            )
            work_id = self._create_work(conn, run_id, "evaluate", seed_id, {"candidate_id": seed_id})
            seed_work_id = work_id
        self.storage.flush_outbox()
        return {
            "run_id": run_id,
            "task": task.name,
            "status": "running",
            "seed_candidate_id": seed_id,
            "evaluate_work_id": seed_work_id,
            "config_sha256": config_sha,
        }

    # ------------------------------------------------------------------- fts
    def _fts_insert(self, conn, table: str, row_id: str, run_id: str, title: str, body: str) -> None:
        try:
            conn.execute(
                f"INSERT INTO {table}(id, run_id, title, body) VALUES (?,?,?,?)", (row_id, run_id, title, body)
            )
        except Exception:
            pass

    def _search(
        self, table: str, fts: str, run_id: str, q: str | None, limit: int = 10, newest_first: bool = False
    ) -> list[dict[str, Any]]:
        q = (q or "").strip()
        if q:
            tokens = re.findall(r"[A-Za-z0-9_]{2,}", q)[:16]
            if tokens:
                match = " OR ".join(f'"{t}"' for t in tokens)
                try:
                    rows = self.storage.query(
                        f"SELECT t.* FROM {fts} f JOIN {table} t ON t.id=f.id WHERE f.run_id=? AND {fts} MATCH ? "
                        f"ORDER BY bm25({fts}) LIMIT ?",
                        (run_id, match, limit),
                    )
                    if rows:
                        return rows
                except Exception:
                    pass
            like = f"%{q[:100]}%"
            return self.storage.query(
                f"SELECT * FROM {table} WHERE run_id=? AND (title LIKE ? OR body LIKE ?) ORDER BY created_at DESC LIMIT ?",
                (run_id, like, like, limit),
            )
        direction = "DESC" if newest_first else "ASC"
        return self.storage.query(
            f"SELECT * FROM {table} WHERE run_id=? ORDER BY created_at {direction} LIMIT ?", (run_id, limit)
        )

    def search_knowledge(self, run_id: str, q: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        return self._search("knowledge", "knowledge_fts", run_id, q, limit)

    def search_memory(self, run_id: str, q: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        return self._search("memory", "memory_fts", run_id, q, limit, newest_first=True)

    # -------------------------------------------------------------- work items
    def _create_work(self, conn, run_id: str, kind: str, target_id: str, payload: dict[str, Any] | None = None) -> str:
        existing = conn.execute(
            "SELECT id FROM work_items WHERE run_id=? AND kind=? AND target_id=?", (run_id, kind, target_id)
        ).fetchone()
        if existing:
            return existing["id"]
        wid = new_id("w")
        now = time.time()
        conn.execute(
            "INSERT INTO work_items(id, run_id, kind, target_id, payload_json, status, attempts, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (wid, run_id, kind, target_id, canonical_json(payload or {}), "open", 0, now, now),
        )
        return wid

    def _open_work_count(self, conn, run_id: str) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM work_items WHERE run_id=? AND status IN ('open','leased')", (run_id,)
        ).fetchone()
        return int(row["n"])

    def _active_leases(self, conn, run_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM leases WHERE run_id=? AND status='active' ORDER BY created_at", (run_id,)
            )
        ]

    # ------------------------------------------------------------ lease reaper
    def _release_stale_reservations(self, conn, run_id: str, now: float) -> None:
        rows = conn.execute(
            "SELECT * FROM model_reservations WHERE run_id=? AND created_at < ?",
            (run_id, now - TOKEN_RESERVATION_STALE_S),
        ).fetchall()
        for r in rows:
            conn.execute("DELETE FROM model_reservations WHERE call_id=?", (r["call_id"],))
            run = self._run_row(conn, run_id)
            if run:
                new_res = max(0, int(run["tokens_reserved"]) - int(r["reserved"]))
                conn.execute("UPDATE runs SET tokens_reserved=? WHERE run_id=?", (new_res, run_id))
                self._event(
                    conn,
                    run_id,
                    "budget.updated",
                    {
                        "resource": "tokens",
                        "tokens_used": run["tokens_used"],
                        "tokens_reserved": new_res,
                        "reason": "stale_reservation_released",
                        "call_id": r["call_id"],
                    },
                    actor=_actor(worker_id="reaper", role="system"),
                )

    def _reap_expired(self, conn, run_id: str, now: float | None = None) -> int:
        now = now if now is not None else time.time()
        self._release_stale_reservations(conn, run_id, now)
        leases = conn.execute(
            "SELECT * FROM leases WHERE run_id=? AND status='active' AND expires_at <= ? ORDER BY created_at",
            (run_id, now),
        ).fetchall()
        count = 0
        for lease in leases:
            count += 1
            conn.execute("UPDATE leases SET status='expired', ended_at=? WHERE lease_id=?", (now, lease["lease_id"]))
            work = conn.execute("SELECT * FROM work_items WHERE id=?", (lease["work_item_id"],)).fetchone()
            used_after: int | None = None
            if lease["kind"] in ("evaluate", "verify"):
                run = self._run_row(conn, run_id)
                if run:
                    inflight = max(0, int(run["evals_inflight"]) - 1)
                    used = min(int(json.loads(run["config_json"])["budget"]["evals"]), int(run["evals_used"]) + 1)
                    conn.execute(
                        "UPDATE runs SET evals_inflight=?, evals_used=? WHERE run_id=?", (inflight, used, run_id)
                    )
                    used_after = used
            self._event(
                conn,
                run_id,
                "lease.expired",
                {
                    "lease_id": lease["lease_id"],
                    "work_item_id": lease["work_item_id"],
                    "worker_id": lease["worker_id"],
                    "kind": lease["kind"],
                    "fencing_seq": lease["fencing_seq"],
                    "failure_class": "lease_expired",
                    "attempts": work["attempts"] if work else None,
                    "evals_used_after": used_after,
                },
                actor=_actor(worker_id="reaper", role="system"),
            )
            if not work:
                continue
            if work["status"] != "leased":
                continue
            attempts = int(work["attempts"])
            if lease["kind"] in ("evaluate", "verify") and attempts >= MAX_WORK_ATTEMPTS:
                self._fail_work_item(
                    conn,
                    run_id,
                    dict(work),
                    "lease_expired",
                    f"lease expired after {attempts} attempts",
                    actor=_actor(worker_id="reaper", role="system"),
                )
            else:
                conn.execute("UPDATE work_items SET status='open', updated_at=? WHERE id=?", (now, work["id"]))
        return count

    def _fail_work_item(
        self,
        conn,
        run_id: str,
        work: dict[str, Any],
        failure_class: str,
        error: str,
        actor: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        conn.execute(
            "UPDATE work_items SET status='failed', updated_at=?, completed_at=?, result_json=? WHERE id=?",
            (now, now, canonical_json({"failure_class": failure_class, "error": error}), work["id"]),
        )
        self._event(
            conn,
            run_id,
            "work.failed",
            {
                "work_item_id": work["id"],
                "kind": work["kind"],
                "target_id": work["target_id"],
                "failure_class": failure_class,
                "error": error,
            },
            actor=actor or _actor(worker_id="board", role="system"),
        )
        if work["kind"] in ("evaluate", "verify"):
            cand = conn.execute("SELECT * FROM candidates WHERE id=?", (work["target_id"],)).fetchone()
            if cand and cand["status"] not in ("elite", "archived"):
                conn.execute("UPDATE candidates SET status='rejected' WHERE id=?", (cand["id"],))
                self._event(
                    conn,
                    run_id,
                    "candidate.rejected",
                    {
                        "candidate_id": cand["id"],
                        "failure_class": failure_class,
                        "reason": error,
                        "stage": work["kind"],
                    },
                    actor=actor or _actor(worker_id="board", role="system"),
                )
                self._post_memory(
                    conn,
                    run_id,
                    candidate_id=cand["id"],
                    kind="failure",
                    title=f"Failure for candidate {cand['id']}",
                    body=f"Candidate rejected during {work['kind']}: {failure_class}: {error}. Avoid this approach.",
                    failure_class=failure_class,
                    taint="untrusted",
                    author="board",
                    actor=actor or _actor(worker_id="board", role="system"),
                )

    # --------------------------------------------------------------- run finish
    def _expire_active_for_finish(self, conn, run_id: str, now: float, reason: str) -> None:
        for lease in self._active_leases(conn, run_id):
            conn.execute("UPDATE leases SET status='expired', ended_at=? WHERE lease_id=?", (now, lease["lease_id"]))
            conn.execute(
                "UPDATE work_items SET status='cancelled', updated_at=?, completed_at=? WHERE id=? AND status='leased'",
                (now, now, lease["work_item_id"]),
            )
            self._event(
                conn,
                run_id,
                "lease.expired",
                {
                    "lease_id": lease["lease_id"],
                    "work_item_id": lease["work_item_id"],
                    "worker_id": lease["worker_id"],
                    "kind": lease["kind"],
                    "fencing_seq": lease["fencing_seq"],
                    "failure_class": "lease_expired",
                    "reason": f"run_finished:{reason}",
                    "attempts": None,
                },
                actor=_actor(worker_id="reaper", role="system"),
            )
        conn.execute("UPDATE runs SET evals_inflight=0 WHERE run_id=?", (run_id,))

    def _finish_if_needed(self, conn, run_id: str, force_reason: str | None = None) -> str | None:
        run = self._run_row(conn, run_id)
        if not run or run["status"] != "running":
            return None
        cfg = json.loads(run["config_json"])
        budget = cfg["budget"]
        now = time.time()
        active = self._active_leases(conn, run_id)
        open_work = self._open_work_count(conn, run_id)
        open_select = conn.execute(
            "SELECT COUNT(*) AS n FROM work_items WHERE run_id=? AND kind='select' AND status='open'", (run_id,)
        ).fetchone()["n"]
        reason: str | None = None
        if force_reason:
            reason = force_reason
        elif run["stop_requested"]:
            reason = "manual"
        elif now - float(run["created_at"]) >= float(budget["time_seconds"]):
            reason = "time_budget"
        elif int(run["evals_used"]) >= int(budget["evals"]) and not active and int(open_select) == 0:
            reason = "evals_budget"
        elif int(run["tokens_exhausted"]) and not active and int(open_select) == 0:
            reason = "tokens_budget"
        elif (
            int(run["tokens_used"]) >= int(budget["tokens"])
            and not active
            and int(run["tokens_reserved"]) == 0
            and int(open_select) == 0
        ):
            reason = "tokens_budget"
        elif open_work == 0 and not active and int(run["evals_inflight"]) == 0:
            remaining = int(budget["evals"]) - int(run["evals_used"])
            patience = int(cfg.get("run", {}).get("stop", {}).get("patience_generations", 8))
            if remaining < 2:
                reason = "evals_budget"
            elif int(run["gens_without_improvement"]) >= patience:
                reason = "patience"
            elif int(run["duplicate_streak"]) >= max(4, patience):
                reason = "no_new_candidates"
        if not reason:
            return None
        if reason in ("time_budget", "manual"):
            self._expire_active_for_finish(conn, run_id, now, reason)
        # Cancel work that can never be claimed now that the run is ending.
        conn.execute(
            "UPDATE work_items SET status='cancelled', updated_at=?, completed_at=? WHERE run_id=? AND status='open'",
            (now, now, run_id),
        )
        if reason in ("evals_budget", "tokens_budget", "time_budget"):
            resource = {"evals_budget": "evals", "tokens_budget": "tokens", "time_budget": "time"}[reason]
            self._event(
                conn,
                run_id,
                "budget.exhausted",
                {
                    "resource": resource,
                    "limit": budget.get(
                        "evals" if resource == "evals" else "tokens" if resource == "tokens" else "time_seconds"
                    ),
                    "evals_used": run["evals_used"],
                    "tokens_used": run["tokens_used"],
                    "reason": reason,
                },
                actor=_actor(worker_id="board", role="system"),
            )
        if reason == "manual":
            self._event(
                conn,
                run_id,
                "run.stopped",
                {"run_id": run_id, "requested_by": "admin", "status": "stopping"},
                actor=_actor(worker_id="admin", role="admin"),
            )
        best = conn.execute("SELECT MAX(fitness) AS f FROM archive WHERE run_id=?", (run_id,)).fetchone()["f"]
        best_fitness = best if best is not None else run["best_fitness"]
        wall = max(0.0, now - float(run["created_at"]))
        conn.execute(
            "UPDATE runs SET status='completed', stop_reason=?, ended_at=?, best_fitness=? WHERE run_id=?",
            (reason, now, best_fitness, run_id),
        )
        self._event(
            conn,
            run_id,
            "run.ended",
            {
                "run_id": run_id,
                "status": "completed",
                "stop_reason": reason,
                "best_fitness": best_fitness,
                "tokens_used": run["tokens_used"],
                "evals_used": run["evals_used"],
                "cache_hits": run["cache_hits"],
                "duplicate_proposals": run["duplicate_proposals"],
                "generation": run["generation"],
                "wall_time_s": round(wall, 3),
            },
            actor=_actor(worker_id="board", role="system"),
        )
        return reason

    def tick(self, run_id: str) -> dict[str, Any] | None:
        self.get_run(run_id)
        finished: str | None = None
        with self.storage.tx() as conn:
            self._reap_expired(conn, run_id)
            finished = self._finish_if_needed(conn, run_id)
        self.storage.flush_outbox()
        return {"finished": finished}

    def finalize(self, run_id: str) -> None:
        self.tick(run_id)

    def stop(self, run_id: str, actor: dict[str, Any] | None = None) -> dict[str, Any]:
        run = self.get_run(run_id)
        if run["status"] == "completed":
            return {"run_id": run_id, "status": "completed", "stop_reason": run["stop_reason"]}
        with self.storage.tx() as conn:
            conn.execute("UPDATE runs SET stop_requested=1 WHERE run_id=?", (run_id,))
            self._reap_expired(conn, run_id)
            self._finish_if_needed(conn, run_id, force_reason="manual")
        self.storage.flush_outbox()
        run = self.get_run(run_id)
        return {"run_id": run_id, "status": run["status"], "stop_reason": run["stop_reason"]}

    # ------------------------------------------------------------------- state
    def _budget_view(self, run: dict[str, Any]) -> dict[str, Any]:
        cfg = json.loads(run["config_json"])
        b = cfg["budget"]
        now = time.time()
        elapsed = now - float(run["created_at"])
        return {
            "tokens": int(b["tokens"]),
            "evals": int(b["evals"]),
            "time_seconds": float(b["time_seconds"]),
            "tokens_used": int(run["tokens_used"]),
            "tokens_reserved": int(run["tokens_reserved"]),
            "tokens_remaining": max(0, int(b["tokens"]) - int(run["tokens_used"]) - int(run["tokens_reserved"])),
            "evals_used": int(run["evals_used"]),
            "evals_inflight": int(run["evals_inflight"]),
            "evals_remaining": max(0, int(b["evals"]) - int(run["evals_used"]) - int(run["evals_inflight"])),
            "time_remaining": max(0.0, float(b["time_seconds"]) - elapsed),
            "elapsed_s": round(elapsed, 3),
            "cache_hits": int(run["cache_hits"]),
            "duplicate_proposals": int(run["duplicate_proposals"]),
            "tokens_exhausted": bool(run["tokens_exhausted"]),
        }

    def _archive_rows(self, conn, run_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT a.*, c.fitness AS cfitness, c.status AS cstatus FROM archive a JOIN candidates c ON c.id=a.candidate_id "
            "WHERE a.run_id=? ORDER BY a.rank",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def state(self, run_id: str, worker_id: str | None = None) -> dict[str, Any]:
        self.tick(run_id)
        run = self.get_run(run_id)
        cfg = json.loads(run["config_json"])
        now = time.time()
        archive = self.storage.query(
            "SELECT a.candidate_id, a.rank, a.kind, a.fitness, a.novelty_score, a.signature_hash, c.generation "
            "FROM archive a JOIN candidates c ON c.id=a.candidate_id WHERE a.run_id=? ORDER BY a.rank",
            (run_id,),
        )
        work_rows = self.storage.query(
            "SELECT kind, status, COUNT(*) AS n FROM work_items WHERE run_id=? GROUP BY kind, status", (run_id,)
        )
        work: dict[str, dict[str, int]] = {}
        for w in work_rows:
            work.setdefault(w["kind"], {})[w["status"]] = int(w["n"])
        my_leases = self.storage.query(
            "SELECT lease_id, work_item_id, kind, fencing_seq, expires_at FROM leases WHERE run_id=? AND worker_id=? AND status='active'",
            (run_id, worker_id or ""),
        )
        workers_rows = self.storage.query("SELECT * FROM workers WHERE run_id=? ORDER BY worker_id", (run_id,))
        hb = float(cfg.get("worker", {}).get("heartbeat_s", 15.0))
        workers = []
        for w in workers_rows:
            age = now - float(w["last_heartbeat"])
            workers.append(
                {
                    "worker_id": w["worker_id"],
                    "role": w["role"],
                    "model": w["model"],
                    "status": w["status"],
                    "last_heartbeat": w["last_heartbeat"],
                    "heartbeat_age_s": round(age, 3),
                    "alive": w["status"] == "running" and age < max(30.0, hb * 4),
                }
            )
        patience = int(cfg.get("run", {}).get("stop", {}).get("patience_generations", 8))
        my_active = 0
        if worker_id:
            row = self.storage.query_one(
                "SELECT COUNT(*) AS n FROM candidates WHERE run_id=? AND author_worker=? AND status IN ('proposed','evaluated','verified')",
                (run_id, worker_id),
            )
            my_active = int(row["n"]) if row else 0
        seed_row = self.storage.query_one(
            "SELECT id FROM candidates WHERE run_id=? AND generation=0 ORDER BY created_at LIMIT 1", (run_id,)
        )
        return {
            "run_id": run_id,
            "task": run["task"],
            "seed_candidate_id": seed_row["id"] if seed_row else None,
            "status": run["status"],
            "stop_reason": run["stop_reason"],
            "created_at": run["created_at"],
            "ended_at": run["ended_at"],
            "generation": int(run["generation"]),
            "gens_without_improvement": int(run["gens_without_improvement"]),
            "patience_generations": patience,
            "best_fitness": run["best_fitness"],
            "budget": self._budget_view(run),
            "archive_size": len(archive),
            "archive": archive,
            "open_work": work,
            "my_leases": my_leases,
            "my_active_proposals": my_active,
            "workers": workers,
            "team": int(cfg["run"]["team"]),
            "policy_profile": cfg.get("security", {}).get("policy_profile", "default"),
            "sandbox_mode": run.get("sandbox_mode"),
            "max_active_proposals": int(cfg.get("worker", {}).get("max_active_proposals", 2)),
            "config_sha256": run["config_sha256"],
        }

    def archive(self, run_id: str) -> list[dict[str, Any]]:
        self.get_run(run_id)
        rows = self.storage.query(
            "SELECT a.*, a.fitness AS fitness, c.normalized_ast_sha, c.generation, c.program_sha256, c.parent_ids, c.author_worker, "
            "c.model, c.role, c.mutation_note, c.status AS candidate_status FROM archive a JOIN candidates c ON c.id=a.candidate_id "
            "WHERE a.run_id=? ORDER BY a.rank",
            (run_id,),
        )
        for row in rows:
            try:
                row["program_code"] = self.blobs.get_text(row["program_sha256"])
            except Exception:
                row["program_code"] = ""
            ev = self.storage.query_one(
                "SELECT metrics_json, fitness, correct, eval_key FROM evaluations WHERE candidate_id=?",
                (row["candidate_id"],),
            )
            row["metrics"] = json.loads(ev["metrics_json"]) if ev else {}
            row["evaluation_fitness"] = ev["fitness"] if ev else None
            row["eval_key"] = ev["eval_key"] if ev else None
            try:
                row["parent_ids"] = json.loads(row["parent_ids"])
            except Exception:
                row["parent_ids"] = []
        return rows

    # ----------------------------------------------------------------- workers
    def register_worker(
        self, run_id: str, worker_id: str, role: str, model: str | None = None, actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.get_run(run_id)
        now = time.time()
        with self.storage.tx() as conn:
            existing = conn.execute(
                "SELECT * FROM workers WHERE run_id=? AND worker_id=?", (run_id, worker_id)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE workers SET role=?, model=?, status='running', last_heartbeat=? WHERE run_id=? AND worker_id=?",
                    (role, model, now, run_id, worker_id),
                )
            else:
                conn.execute(
                    "INSERT INTO workers(run_id, worker_id, role, model, status, started_at, last_heartbeat, last_heartbeat_event) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (run_id, worker_id, role, model, "running", now, now, now),
                )
                self._event(
                    conn,
                    run_id,
                    "worker.started",
                    {"worker_id": worker_id, "role": role, "model": model},
                    actor=actor or _actor(worker_id=worker_id, role=role),
                )
        self.storage.flush_outbox()
        return {"worker_id": worker_id, "role": role, "status": "running"}

    def worker_heartbeat(self, run_id: str, worker_id: str, actor: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = self.get_config(run_id)
        now = time.time()
        sampled = False
        with self.storage.tx() as conn:
            row = conn.execute("SELECT * FROM workers WHERE run_id=? AND worker_id=?", (run_id, worker_id)).fetchone()
            if not row:
                raise BoardError(404, "worker_not_found", worker_id)
            interval = max(1.0, float(cfg.worker.heartbeat_s))
            if now - float(row["last_heartbeat_event"]) >= interval:
                sampled = True
                conn.execute(
                    "UPDATE workers SET last_heartbeat=?, last_heartbeat_event=? WHERE run_id=? AND worker_id=?",
                    (now, now, run_id, worker_id),
                )
                self._event(
                    conn,
                    run_id,
                    "worker.heartbeat",
                    {"worker_id": worker_id, "status": row["status"]},
                    actor=actor or _actor(worker_id=worker_id, role=row["role"]),
                )
            else:
                conn.execute(
                    "UPDATE workers SET last_heartbeat=? WHERE run_id=? AND worker_id=?", (now, run_id, worker_id)
                )
        if sampled:
            self.storage.flush_outbox()
        return {"ok": True, "sampled": sampled}

    def retire_worker(
        self, run_id: str, worker_id: str, reason: str = "done", actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now = time.time()
        with self.storage.tx() as conn:
            row = conn.execute("SELECT * FROM workers WHERE run_id=? AND worker_id=?", (run_id, worker_id)).fetchone()
            if not row:
                raise BoardError(404, "worker_not_found", worker_id)
            status = "failed" if reason in ("failed", "crashed") else "retired"
            conn.execute(
                "UPDATE workers SET status=?, retired_at=? WHERE run_id=? AND worker_id=?",
                (status, now, run_id, worker_id),
            )
            self._event(
                conn,
                run_id,
                "worker.failed" if status == "failed" else "worker.retired",
                {
                    "worker_id": worker_id,
                    "role": row["role"],
                    "reason": reason,
                    "failure_class": "worker_crash" if status == "failed" else None,
                },
                actor=actor or _actor(worker_id=worker_id, role=row["role"]),
            )
        self.storage.flush_outbox()
        return {"worker_id": worker_id, "status": status}

    # ------------------------------------------------------------------ claims
    def claim(
        self, run_id: str, worker_id: str, kind: str, actor: dict[str, Any] | None = None, token_id: str | None = None
    ) -> dict[str, Any] | None:
        if kind not in LEASE_KINDS or kind == "mutate":
            raise BoardError(400, "unsupported_work_kind", kind)
        cfg = self.get_config(run_id)
        now = time.time()
        actor = actor or _actor(worker_id=worker_id, token_id=token_id)
        result: dict[str, Any] | None = None
        with self.storage.tx() as conn:
            run = self._run_row(conn, run_id)
            if not run:
                raise BoardError(404, "run_not_found", run_id)
            self._reap_expired(conn, run_id, now)
            self._finish_if_needed(conn, run_id)
            run = self._run_row(conn, run_id)
            if run["status"] != "running":
                result = None
            else:
                if kind in ("evaluate", "verify"):
                    budget = cfg.budget
                    if int(run["evals_used"]) + int(run["evals_inflight"]) >= int(budget.evals):
                        result = None
                        # finish check may complete the run once inflight drains
                    else:
                        result = self._claim_locked(conn, dict(run), cfg, worker_id, kind, now, actor)
                else:
                    result = self._claim_locked(conn, dict(run), cfg, worker_id, kind, now, actor)
            self._finish_if_needed(conn, run_id)
        self.storage.flush_outbox()
        return result

    def _claim_locked(
        self, conn, run: dict[str, Any], cfg: RunConfig, worker_id: str, kind: str, now: float, actor: dict[str, Any]
    ) -> dict[str, Any] | None:
        run_id = run["run_id"]
        if kind == "verify":
            team = int(cfg.run.team)
            if team <= 1:
                row = conn.execute(
                    "SELECT w.* FROM work_items w WHERE w.run_id=? AND w.kind='verify' AND w.status='open' ORDER BY w.created_at, w.id LIMIT 1",
                    (run_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT w.* FROM work_items w JOIN evaluations e ON e.candidate_id=w.target_id "
                    "WHERE w.run_id=? AND w.kind='verify' AND w.status='open' AND e.eval_worker_id != ? "
                    "ORDER BY w.created_at, w.id LIMIT 1",
                    (run_id, worker_id),
                ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM work_items WHERE run_id=? AND kind=? AND status='open' ORDER BY created_at, id LIMIT 1",
                (run_id, kind),
            ).fetchone()
        if not row:
            return None
        work = dict(row)
        prev_attempts = int(work["attempts"])
        attempts = prev_attempts + 1
        fencing = int(conn.execute("SELECT COALESCE(MAX(fencing_seq), 0) AS m FROM leases").fetchone()["m"]) + 1
        lease_id = new_id("l", 12)
        ttl = float(cfg.worker.lease_ttl_s)
        expires = now + ttl
        conn.execute(
            "INSERT INTO leases(lease_id, run_id, work_item_id, worker_id, kind, fencing_seq, status, expires_at, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (lease_id, run_id, work["id"], worker_id, kind, fencing, "active", expires, now),
        )
        conn.execute(
            "UPDATE work_items SET status='leased', attempts=?, updated_at=? WHERE id=?",
            (attempts, now, work["id"]),
        )
        if kind in ("evaluate", "verify"):
            conn.execute("UPDATE runs SET evals_inflight=evals_inflight+1 WHERE run_id=?", (run_id,))
        self._event(
            conn,
            run_id,
            "work.claimed",
            {
                "lease_id": lease_id,
                "work_item_id": work["id"],
                "kind": kind,
                "target_id": work["target_id"],
                "worker_id": worker_id,
                "fencing_seq": fencing,
                "attempt": attempts,
                "expires_at": expires,
            },
            actor=actor,
        )
        if prev_attempts > 0:
            self._event(
                conn,
                run_id,
                "lease.reclaimed",
                {
                    "lease_id": lease_id,
                    "work_item_id": work["id"],
                    "kind": kind,
                    "target_id": work["target_id"],
                    "worker_id": worker_id,
                    "attempt": attempts,
                    "fencing_seq": fencing,
                },
                actor=actor,
            )
        return {
            "lease_id": lease_id,
            "fencing_seq": fencing,
            "kind": kind,
            "work_item_id": work["id"],
            "target_id": work["target_id"],
            "payload": json.loads(work["payload_json"] or "{}"),
            "expires_at": expires,
            "attempt": attempts,
            "worker_id": worker_id,
        }

    def _lease_conflict(
        self,
        conn,
        run_id: str,
        lease_id: str,
        presented: Any,
        worker_id: str,
        reason: str,
        action: str,
        actor: dict[str, Any],
    ) -> BoardError:
        lease = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
        self._event(
            conn,
            run_id,
            "lease.rejected",
            {
                "lease_id": lease_id,
                "presented_fencing_seq": presented,
                "lease_fencing_seq": lease["fencing_seq"] if lease else None,
                "lease_status": lease["status"] if lease else None,
                "worker_id": worker_id,
                "action": action,
                "reason": reason,
                "failure_class": "lease_expired",
            },
            actor=actor,
        )
        return BoardError(409, "lease_rejected", reason, {"lease_id": lease_id})

    def _validate_lease(
        self,
        conn,
        run_id: str,
        lease_id: str,
        fencing_seq: Any,
        worker_id: str,
        kind: str | None,
        target_id: str | None,
        now: float,
    ) -> tuple[dict[str, Any] | None, str | None]:
        lease = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
        if not lease:
            return None, "lease_not_found"
        lease = dict(lease)
        if lease["run_id"] != run_id:
            return lease, "lease_run_mismatch"
        if lease["status"] != "active":
            return lease, f"lease_not_active:{lease['status']}"
        if fencing_seq is None or int(fencing_seq) != int(lease["fencing_seq"]):
            return lease, "stale_fencing_token"
        if lease["worker_id"] != worker_id:
            return lease, "lease_worker_mismatch"
        if float(lease["expires_at"]) <= now:
            return lease, "lease_expired"
        if kind is not None and lease["kind"] != kind:
            return lease, "lease_kind_mismatch"
        work = conn.execute("SELECT * FROM work_items WHERE id=?", (lease["work_item_id"],)).fetchone()
        if not work or work["status"] != "leased":
            return lease, "work_item_not_leased"
        if target_id is not None and work["target_id"] != target_id:
            return lease, "lease_target_mismatch"
        return lease, None

    def heartbeat(
        self, lease_id: str, fencing_seq: Any, worker_id: str, actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now = time.time()
        error: BoardError | None = None
        expires = 0.0
        with self.storage.tx() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
            if not lease:
                self._event(
                    conn,
                    "_system",
                    "lease.rejected",
                    {"lease_id": lease_id, "reason": "lease_not_found", "action": "heartbeat"},
                    actor=actor,
                )
                error = BoardError(409, "lease_rejected", "lease_not_found")
            else:
                run_id = lease["run_id"]
                run = self._run_row(conn, run_id)
                cfg = RunConfig.model_validate(json.loads(run["config_json"])) if run else None
                if lease["status"] != "active" or lease["worker_id"] != worker_id:
                    error = self._lease_conflict(
                        conn,
                        run_id,
                        lease_id,
                        fencing_seq,
                        worker_id,
                        "lease_not_active_or_wrong_worker",
                        "heartbeat",
                        actor or {},
                    )
                elif fencing_seq is None or int(fencing_seq) != int(lease["fencing_seq"]):
                    error = self._lease_conflict(
                        conn, run_id, lease_id, fencing_seq, worker_id, "stale_fencing_token", "heartbeat", actor or {}
                    )
                elif float(lease["expires_at"]) <= now:
                    error = self._lease_conflict(
                        conn, run_id, lease_id, fencing_seq, worker_id, "lease_expired", "heartbeat", actor or {}
                    )
                else:
                    expires = now + float(cfg.worker.lease_ttl_s if cfg else 90.0)
                    conn.execute("UPDATE leases SET expires_at=? WHERE lease_id=?", (expires, lease_id))
        self.storage.flush_outbox()
        if error:
            raise error
        return {"ok": True, "lease_id": lease_id, "fencing_seq": int(fencing_seq), "expires_at": expires}

    def _finish_lease(self, conn, lease: dict[str, Any], status: str, now: float) -> None:
        conn.execute("UPDATE leases SET status=?, ended_at=? WHERE lease_id=?", (status, now, lease["lease_id"]))
        if lease["kind"] in ("evaluate", "verify"):
            run = self._run_row(conn, lease["run_id"])
            if run:
                conn.execute(
                    "UPDATE runs SET evals_inflight=MAX(0, evals_inflight-1) WHERE run_id=?", (lease["run_id"],)
                )

    def release(
        self,
        lease_id: str,
        fencing_seq: Any,
        worker_id: str,
        actor: dict[str, Any] | None = None,
        reason: str = "released",
    ) -> dict[str, Any]:
        now = time.time()
        error: BoardError | None = None
        with self.storage.tx() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
            if not lease:
                self._event(
                    conn,
                    "_system",
                    "lease.rejected",
                    {"lease_id": lease_id, "reason": "lease_not_found", "action": "release"},
                    actor=actor,
                )
                error = BoardError(409, "lease_rejected", "lease_not_found")
            else:
                lease = dict(lease)
                run_id = lease["run_id"]
                err = self._check_simple_lease(conn, lease, fencing_seq, worker_id, now)
                if err:
                    error = self._lease_conflict(
                        conn, run_id, lease_id, fencing_seq, worker_id, err, "release", actor or {}
                    )
                else:
                    self._finish_lease(conn, lease, "released", now)
                    if lease["kind"] not in ("evaluate", "verify") or not lease["work_item_id"]:
                        pass
                    work = conn.execute("SELECT * FROM work_items WHERE id=?", (lease["work_item_id"],)).fetchone()
                    if work and work["status"] == "leased":
                        # Give the work item back; if it is an evaluation, no budget was consumed.
                        conn.execute("UPDATE work_items SET status='open', updated_at=? WHERE id=?", (now, work["id"]))
                    self._event(
                        conn,
                        run_id,
                        "work.released",
                        {
                            "lease_id": lease_id,
                            "work_item_id": lease["work_item_id"],
                            "kind": lease["kind"],
                            "worker_id": worker_id,
                            "reason": reason,
                        },
                        actor=actor or _actor(worker_id=worker_id),
                    )
                    self._finish_if_needed(conn, run_id)
        self.storage.flush_outbox()
        if error:
            raise error
        return {"released": True, "lease_id": lease_id}

    def _check_simple_lease(
        self, conn, lease: dict[str, Any], fencing_seq: Any, worker_id: str, now: float
    ) -> str | None:
        if lease["status"] != "active":
            return f"lease_not_active:{lease['status']}"
        if lease["worker_id"] != worker_id:
            return "lease_worker_mismatch"
        if fencing_seq is None or int(fencing_seq) != int(lease["fencing_seq"]):
            return "stale_fencing_token"
        if float(lease["expires_at"]) <= now:
            return "lease_expired"
        return None

    def fail_work(
        self,
        lease_id: str,
        fencing_seq: Any,
        worker_id: str,
        error_class: str,
        error: str,
        retryable: bool = True,
        actor: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        error: BoardError | None = None
        result: dict[str, Any] = {}
        with self.storage.tx() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
            if not lease:
                self._event(
                    conn,
                    "_system",
                    "lease.rejected",
                    {"lease_id": lease_id, "reason": "lease_not_found", "action": "fail"},
                    actor=actor,
                )
                error = BoardError(409, "lease_rejected", "lease_not_found")
            else:
                lease = dict(lease)
                run_id = lease["run_id"]
                err = self._check_simple_lease(conn, lease, fencing_seq, worker_id, now)
                if err:
                    error = self._lease_conflict(
                        conn, run_id, lease_id, fencing_seq, worker_id, err, "fail", actor or {}
                    )
                else:
                    self._finish_lease(conn, lease, "failed", now)
                    work = dict(
                        conn.execute("SELECT * FROM work_items WHERE id=?", (lease["work_item_id"],)).fetchone()
                    )
                    run = self._run_row(conn, run_id)
                    cfg = json.loads(run["config_json"]) if run else {"budget": {"evals": 0}}
                    if lease["kind"] in ("evaluate", "verify"):
                        # The evaluator may have executed before the error was observed:
                        # conservatively count the reserved slot so budgets can never overshoot.
                        used = min(int(cfg["budget"]["evals"]), int(run["evals_used"]) + 1)
                        conn.execute("UPDATE runs SET evals_used=? WHERE run_id=?", (used, run_id))
                    retry = bool(retryable) and int(work["attempts"]) <= 2 and run and run["status"] == "running"
                    if retry:
                        conn.execute("UPDATE work_items SET status='open', updated_at=? WHERE id=?", (now, work["id"]))
                    else:
                        self._fail_work_item(conn, run_id, work, error_class, error, actor=actor)
                    used_after = (
                        self._run_row(conn, run_id)["evals_used"] if lease["kind"] in ("evaluate", "verify") else None
                    )
                    self._event(
                        conn,
                        run_id,
                        "work.failed",
                        {
                            "lease_id": lease_id,
                            "work_item_id": work["id"],
                            "kind": lease["kind"],
                            "target_id": work["target_id"],
                            "worker_id": worker_id,
                            "failure_class": error_class,
                            "error": error,
                            "attempt": work["attempts"],
                            "will_retry": retry,
                            "evals_used_after": used_after,
                        },
                        actor=actor or _actor(worker_id=worker_id),
                    )
                    self._finish_if_needed(conn, run_id)
                    result = {"work_item_id": work["id"], "will_retry": retry, "attempt": work["attempts"]}
        self.storage.flush_outbox()
        if error:
            raise error
        return result

    def complete_lease(
        self, lease_id: str, fencing_seq: Any, worker_id: str, result: Any = None, actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now = time.time()
        error: BoardError | None = None
        with self.storage.tx() as conn:
            lease = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
            if not lease:
                error = BoardError(409, "lease_rejected", "lease_not_found")
            else:
                lease = dict(lease)
                if lease["kind"] in ("evaluate", "verify"):
                    error = BoardError(400, "use_specialized_endpoint", lease["kind"])
                else:
                    err = self._check_simple_lease(conn, lease, fencing_seq, worker_id, now)
                    if err:
                        error = self._lease_conflict(
                            conn, lease["run_id"], lease_id, fencing_seq, worker_id, err, "complete", actor or {}
                        )
                    else:
                        self._finish_lease(conn, lease, "completed", now)
                        conn.execute(
                            "UPDATE work_items SET status='completed', updated_at=?, completed_at=? WHERE id=?",
                            (now, now, lease["work_item_id"]),
                        )
                        self._event(
                            conn,
                            lease["run_id"],
                            "work.completed",
                            {
                                "lease_id": lease_id,
                                "work_item_id": lease["work_item_id"],
                                "kind": lease["kind"],
                                "worker_id": worker_id,
                                "result": result,
                            },
                            actor=actor or _actor(worker_id=worker_id),
                        )
                        self._finish_if_needed(conn, lease["run_id"])
        self.storage.flush_outbox()
        if error:
            raise error
        return {"completed": True}

    # -------------------------------------------------------------- candidates
    def _default_parents(self, conn, run_id: str) -> list[str]:
        archived = conn.execute(
            "SELECT candidate_id FROM archive WHERE run_id=? ORDER BY rank LIMIT 1", (run_id,)
        ).fetchone()
        if archived:
            return [archived["candidate_id"]]
        seed = conn.execute(
            "SELECT id FROM candidates WHERE run_id=? AND generation=0 ORDER BY created_at LIMIT 1", (run_id,)
        ).fetchone()
        return [seed["id"]] if seed else []

    def propose_candidate(
        self, run_id: str, worker_id: str, body: dict[str, Any], actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        actor = actor or _actor(worker_id=worker_id)
        code = body.get("program_code")
        run = self.get_run(run_id)
        if run["status"] != "running":
            raise BoardError(409, "run_not_running", run["status"])
        cfg = self.get_config(run)
        if not isinstance(code, str) or not code.strip():
            raise BoardError(422, "invalid_program", "empty program")
        limits = json.loads(run["task_json"]).get("limits", {})
        max_bytes = int(limits.get("max_program_bytes", 20000))
        size = len(code.encode("utf-8"))
        if size > max_bytes:
            with self.storage.tx() as conn:
                self._event(
                    conn,
                    run_id,
                    "policy.decision",
                    {
                        "decision": "deny",
                        "action": "candidate.propose",
                        "reason": f"program_too_large:{size}>{max_bytes}",
                        "failure_class": "invalid_program",
                        "worker_id": worker_id,
                    },
                    actor=actor,
                )
            self.storage.flush_outbox()
            raise BoardError(422, "invalid_program", f"program too large ({size} > {max_bytes})")
        norm = normalized_ast_sha(code)
        if not norm:
            with self.storage.tx() as conn:
                self._event(
                    conn,
                    run_id,
                    "policy.decision",
                    {
                        "decision": "deny",
                        "action": "candidate.propose",
                        "reason": "syntax_error",
                        "failure_class": "invalid_program",
                        "worker_id": worker_id,
                    },
                    actor=actor,
                )
            self.storage.flush_outbox()
            raise BoardError(422, "invalid_program", "syntax error")
        program_sha = self.blobs.put(code)
        parent_ids = body.get("parent_ids") or []
        if not isinstance(parent_ids, list):
            raise BoardError(422, "invalid_parents", "parent_ids must be a list")
        model_call_ids = body.get("model_call_ids") or []
        taint_sources = body.get("taint_sources") or []
        context_refs = body.get("context_refs") or {}
        if not isinstance(context_refs, dict):
            context_refs = {"items": context_refs}
        now = time.time()
        result: dict[str, Any] = {}
        with self.storage.tx() as conn:
            run_row = self._run_row(conn, run_id)
            if not run_row or run_row["status"] != "running":
                raise BoardError(409, "run_not_running", "run is not running")
            parents = [str(p) for p in dict.fromkeys(parent_ids)] if parent_ids else self._default_parents(conn, run_id)
            parent_rows = []
            for pid in parents:
                p = conn.execute("SELECT * FROM candidates WHERE id=? AND run_id=?", (pid, run_id)).fetchone()
                if not p:
                    raise BoardError(422, "invalid_parents", f"parent {pid} not found in run")
                parent_rows.append(dict(p))
            generation = max((int(p["generation"]) for p in parent_rows), default=-1) + 1
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM candidates WHERE run_id=? AND author_worker=? AND status IN ('proposed','evaluated','verified')",
                (run_id, worker_id),
            ).fetchone()["n"]
            max_active = int(cfg.worker.max_active_proposals)
            existing = conn.execute(
                "SELECT * FROM candidates WHERE run_id=? AND normalized_ast_sha=?", (run_id, norm)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE runs SET duplicate_proposals=duplicate_proposals+1, duplicate_streak=duplicate_streak+1 "
                    "WHERE run_id=?",
                    (run_id,),
                )
                existing_eval = conn.execute(
                    "SELECT eval_key FROM evaluations WHERE candidate_id=?", (existing["id"],)
                ).fetchone()
                self._post_memory(
                    conn,
                    run_id,
                    candidate_id=existing["id"],
                    kind="duplicate",
                    title=f"Duplicate proposal rejected ({existing['id']})",
                    body=(
                        f"Worker {worker_id} proposed a program with the same normalised AST as {existing['id']}. "
                        f"No new evaluation was queued. mutation_note={body.get('mutation_note', '')!r}. "
                        "Do not repeat this program; vary the algorithm instead."
                    ),
                    failure_class="duplicate_rejected",
                    taint="untrusted",
                    author=worker_id,
                    actor=actor,
                )
                self._event(
                    conn,
                    run_id,
                    "duplicate_rejected",
                    {
                        "existing_candidate_id": existing["id"],
                        "worker_id": worker_id,
                        "normalized_ast_sha": norm,
                        "program_sha256": program_sha,
                        "model_call_ids": model_call_ids,
                        "tokens_spent": int(body.get("tokens_spent") or 0),
                        "mutation_note": body.get("mutation_note", ""),
                        "failure_class": "duplicate_rejected",
                    },
                    actor=actor,
                )
                self._event(
                    conn,
                    run_id,
                    "evaluation.cache_hit",
                    {
                        "candidate_id": existing["id"],
                        "eval_key": existing_eval["eval_key"] if existing_eval else "",
                        "source": "normalized_program_duplicate",
                        "no_new_eval": True,
                        "worker_id": worker_id,
                        "reason": "duplicate normalized program reused the existing candidate/evaluation cache entry; no eval budget consumed",
                    },
                    actor=actor,
                )
                result = {
                    "candidate_id": existing["id"],
                    "generation": existing["generation"],
                    "duplicate": True,
                    "status": existing["status"],
                }
            elif int(active) >= max_active:
                raise BoardError(
                    429, "active_proposal_limit", f"worker already has {active} candidates awaiting selection"
                )
            else:
                cid = new_id("c")
                conn.execute(
                    "INSERT INTO candidates(id, run_id, program_sha256, normalized_ast_sha, parent_ids, generation, author_worker, role, model, "
                    "prompt_sha256, mutation_note, status, tokens_spent, model_call_ids, context_refs, taint_sources, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        run_id,
                        program_sha,
                        norm,
                        canonical_json(parents),
                        generation,
                        worker_id,
                        body.get("role") or "mutator",
                        body.get("model") or "unknown",
                        body.get("prompt_sha256"),
                        body.get("mutation_note") or "",
                        "proposed",
                        int(body.get("tokens_spent") or 0),
                        canonical_json(model_call_ids),
                        canonical_json(context_refs),
                        canonical_json(taint_sources),
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE runs SET generation=MAX(generation, ?), duplicate_streak=0 WHERE run_id=?",
                    (generation, run_id),
                )
                self._event(
                    conn,
                    run_id,
                    "candidate.proposed",
                    {
                        "candidate_id": cid,
                        "program_sha256": program_sha,
                        "normalized_ast_sha": norm,
                        "parent_ids": parents,
                        "generation": generation,
                        "author_worker": worker_id,
                        "role": body.get("role") or "mutator",
                        "model": body.get("model") or "unknown",
                        "prompt_sha256": body.get("prompt_sha256"),
                        "mutation_note": body.get("mutation_note") or "",
                        "model_call_ids": model_call_ids,
                        "tokens_spent": int(body.get("tokens_spent") or 0),
                        "context_refs": context_refs,
                        "taint_sources": taint_sources,
                        "is_seed": False,
                    },
                    actor=actor,
                )
                self._event(
                    conn,
                    run_id,
                    "policy.decision",
                    {
                        "decision": "allow",
                        "action": "candidate.propose",
                        "profile": cfg.security.policy_profile,
                        "context_tainted": bool(taint_sources),
                        "taint_sources": taint_sources,
                        "check": "untrusted_context_does_not_expand_capabilities",
                    },
                    actor=actor,
                )
                self._create_work(conn, run_id, "evaluate", cid, {"candidate_id": cid})
                result = {"candidate_id": cid, "generation": generation, "duplicate": False, "status": "proposed"}
        self.storage.flush_outbox()
        return result

    def _evaluation_fields(self, ev: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(ev, dict):
            raise BoardError(422, "invalid_evaluation", "evaluation must be an object")
        correct = ev.get("correct")
        fitness = ev.get("fitness")
        metrics = ev.get("metrics", {})
        error = ev.get("error")
        if not isinstance(correct, bool):
            raise BoardError(422, "invalid_evaluation", "correct must be bool")
        try:
            fitness_f = float(fitness)
        except (TypeError, ValueError):
            raise BoardError(422, "invalid_evaluation", "fitness must be numeric") from None
        if not math.isfinite(fitness_f):
            raise BoardError(422, "invalid_evaluation", "fitness must be finite")
        if not isinstance(metrics, dict):
            raise BoardError(422, "invalid_evaluation", "metrics must be an object")
        if error is not None and not isinstance(error, str):
            error = str(error)
        return {"correct": correct, "fitness": fitness_f, "metrics": metrics, "error": error}

    def record_evaluation(
        self, run_id: str, candidate_id: str, worker_id: str, body: dict[str, Any], actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        actor = actor or _actor(worker_id=worker_id)
        fields = self._evaluation_fields(body.get("evaluation"))
        now = time.time()
        error: BoardError | None = None
        result: dict[str, Any] = {}
        cfg = self.get_config(run_id)
        with self.storage.tx() as conn:
            run = self._run_row(conn, run_id)
            if not run:
                raise BoardError(404, "run_not_found", run_id)
            lease_id = body.get("lease_id", "")
            fencing = body.get("fencing_seq")
            lease, err = self._validate_lease(conn, run_id, lease_id, fencing, worker_id, "evaluate", candidate_id, now)
            if err:
                error = self._lease_conflict(
                    conn, run_id, lease_id, fencing, worker_id, err, "evaluation.record", actor
                )
            elif run["status"] != "running":
                error = BoardError(409, "run_not_running", run["status"])
            else:
                existing_eval = conn.execute(
                    "SELECT id FROM evaluations WHERE candidate_id=?", (candidate_id,)
                ).fetchone()
                cand = conn.execute(
                    "SELECT * FROM candidates WHERE id=? AND run_id=?", (candidate_id, run_id)
                ).fetchone()
                work = conn.execute("SELECT * FROM work_items WHERE id=?", (lease["work_item_id"],)).fetchone()
                if existing_eval:
                    error = self._lease_conflict(
                        conn,
                        run_id,
                        lease_id,
                        fencing,
                        worker_id,
                        "evaluation_already_recorded",
                        "evaluation.record",
                        actor,
                    )
                elif not cand or not work:
                    error = self._lease_conflict(
                        conn, run_id, lease_id, fencing, worker_id, "target_not_found", "evaluation.record", actor
                    )
                else:
                    eval_id = new_id("e")
                    cache_hit = bool(body.get("cache_hit"))
                    ev_meta = body.get("evaluation_meta") or {}
                    duration_ms = float(ev_meta.get("duration_ms", fields.get("duration_ms", 0.0)) or 0.0)
                    evaluator_sha = str(ev_meta.get("evaluator_sha256", body.get("evaluator_sha256", "")) or "")
                    seed = int(ev_meta.get("seed", body.get("seed", 0)) or 0)
                    eval_key = str(body.get("eval_key") or ev_meta.get("eval_key") or "")
                    sandbox_logs = body.get("sandbox_logs_sha256")
                    sandbox_mode = body.get("sandbox_mode") or ev_meta.get("sandbox_mode") or run.get("sandbox_mode")
                    failure_class = failure_class_for_error(fields["error"])
                    if not fields["correct"] and failure_class is None:
                        failure_class = "invalid_program" if fields["error"] else None
                    conn.execute(
                        "INSERT INTO evaluations(id, run_id, candidate_id, correct, fitness, metrics_json, error, evaluator_sha256, seed, duration_ms, "
                        "eval_key, cache_hit, eval_worker_id, sandbox_logs_sha256, sandbox_mode, failure_class, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            eval_id,
                            run_id,
                            candidate_id,
                            int(fields["correct"]),
                            fields["fitness"],
                            canonical_json(fields["metrics"]),
                            fields["error"],
                            evaluator_sha,
                            seed,
                            duration_ms,
                            eval_key,
                            int(cache_hit),
                            worker_id,
                            sandbox_logs,
                            sandbox_mode,
                            failure_class,
                            now,
                        ),
                    )
                    self._finish_lease(conn, lease, "completed", now)
                    conn.execute(
                        "UPDATE work_items SET status='completed', updated_at=?, completed_at=?, result_json=? WHERE id=?",
                        (now, now, canonical_json({"evaluation_id": eval_id}), work["id"]),
                    )
                    used = int(run["evals_used"])
                    cache_hits = int(run["cache_hits"])
                    if cache_hit:
                        cache_hits += 1
                    else:
                        used += 1
                    # _finish_lease already decremented evals_inflight in DB.
                    conn.execute(
                        "UPDATE runs SET evals_used=?, cache_hits=? WHERE run_id=?", (used, cache_hits, run_id)
                    )
                    passed = fields["correct"] and fields["error"] is None and math.isfinite(fields["fitness"])
                    self._event(
                        conn,
                        run_id,
                        "evaluation.recorded",
                        {
                            "evaluation_id": eval_id,
                            "candidate_id": candidate_id,
                            "program_sha256": cand["program_sha256"],
                            "correct": fields["correct"],
                            "fitness": fields["fitness"],
                            "metrics": fields["metrics"],
                            "error": fields["error"],
                            "evaluator_sha256": evaluator_sha,
                            "seed": seed,
                            "duration_ms": duration_ms,
                            "eval_key": eval_key,
                            "cache_hit": cache_hit,
                            "eval_worker_id": worker_id,
                            "sandbox_logs_sha256": sandbox_logs,
                            "sandbox_mode": sandbox_mode,
                            "failure_class": failure_class,
                            "evals_used_after": used,
                        },
                        actor=actor,
                    )
                    if cache_hit:
                        self._event(
                            conn,
                            run_id,
                            "evaluation.cache_hit",
                            {
                                "candidate_id": candidate_id,
                                "eval_key": eval_key,
                                "eval_worker_id": worker_id,
                                "reason": "cached deterministic evaluation reused; no eval budget consumed",
                            },
                            actor=actor,
                        )
                    if fields["error"] and fields["error"].startswith("constraint_violation"):
                        self._event(
                            conn,
                            run_id,
                            "policy.decision",
                            {
                                "decision": "deny",
                                "action": "candidate.execute",
                                "profile": cfg.security.policy_profile,
                                "reason": fields["error"],
                                "failure_class": "policy_denied",
                                "candidate_id": candidate_id,
                                "taint_sources": json.loads(cand["taint_sources"] or "[]"),
                                "taint_context": bool(json.loads(cand["taint_sources"] or "[]")),
                            },
                            actor=actor,
                        )
                    if passed:
                        conn.execute("UPDATE candidates SET status='evaluated' WHERE id=?", (candidate_id,))
                        self._create_work(
                            conn,
                            run_id,
                            "verify",
                            candidate_id,
                            {"candidate_id": candidate_id, "evaluation_id": eval_id},
                        )
                    else:
                        conn.execute("UPDATE candidates SET status='rejected' WHERE id=?", (candidate_id,))
                        fc = failure_class or "evaluation_failed"
                        self._post_memory(
                            conn,
                            run_id,
                            candidate_id=candidate_id,
                            kind="failure",
                            title=f"Failed candidate {candidate_id} ({fc})",
                            body=(
                                f"Evaluation of candidate {candidate_id} failed: correct={fields['correct']}, fitness={fields['fitness']}, "
                                f"error={fields['error'] or 'none'}. Metrics keys: {sorted(fields['metrics'].keys())}. Do not repeat this approach."
                            ),
                            failure_class=fc,
                            taint="untrusted",
                            author=worker_id,
                            actor=actor,
                        )
                    self._event(
                        conn,
                        run_id,
                        "work.completed",
                        {
                            "lease_id": lease_id,
                            "work_item_id": work["id"],
                            "kind": "evaluate",
                            "target_id": candidate_id,
                            "worker_id": worker_id,
                            "outcome": "evaluated",
                        },
                        actor=actor,
                    )
                    self._finish_if_needed(conn, run_id)
                    result = {
                        "evaluation_id": eval_id,
                        "candidate_id": candidate_id,
                        "passed": passed,
                        "verify_work": passed,
                        "cache_hit": cache_hit,
                    }
        self.storage.flush_outbox()
        if error:
            raise error
        return result

    @staticmethod
    def _compare_evaluations(recorded: dict[str, Any], repro: dict[str, Any]) -> tuple[bool, str | None]:
        if bool(recorded["correct"]) != bool(repro["correct"]):
            return False, "correct_mismatch"
        a, b = float(recorded["fitness"]), float(repro["fitness"])
        if not (math.isfinite(a) and math.isfinite(b)):
            return False, "non_finite_fitness"
        tol = max(1e-9, 1e-6 * max(abs(a), abs(b)))
        if abs(a - b) > tol:
            return False, f"fitness_mismatch:{a}!={b}"
        try:
            ma = (
                json.loads(recorded["metrics_json"])
                if isinstance(recorded.get("metrics_json"), str)
                else recorded.get("metrics", {})
            )
        except Exception:
            ma = {}
        mb = repro.get("metrics") or {}
        if set(ma.keys()) != set(mb.keys()):
            return False, "metric_keys_mismatch"
        return True, None

    def record_verdict(
        self, run_id: str, candidate_id: str, worker_id: str, body: dict[str, Any], actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        actor = actor or _actor(worker_id=worker_id)
        worker_verdict = str(body.get("verdict", "")).lower()
        if worker_verdict not in ("pass", "fail"):
            raise BoardError(422, "invalid_verdict", "verdict must be pass or fail")
        repro = self._evaluation_fields(body.get("reproduced_evaluation"))
        now = time.time()
        cfg = self.get_config(run_id)
        error: BoardError | None = None
        result: dict[str, Any] = {}
        with self.storage.tx() as conn:
            run = self._run_row(conn, run_id)
            if not run:
                raise BoardError(404, "run_not_found", run_id)
            lease_id = body.get("lease_id", "")
            fencing = body.get("fencing_seq")
            lease, err = self._validate_lease(conn, run_id, lease_id, fencing, worker_id, "verify", candidate_id, now)
            if err:
                error = self._lease_conflict(
                    conn, run_id, lease_id, fencing, worker_id, err, "verification.verdict", actor
                )
            elif run["status"] != "running":
                error = BoardError(409, "run_not_running", run["status"])
            else:
                ev = dict(conn.execute("SELECT * FROM evaluations WHERE candidate_id=?", (candidate_id,)).fetchone())
                work = dict(conn.execute("SELECT * FROM work_items WHERE id=?", (lease["work_item_id"],)).fetchone())
                team = int(cfg.run.team)
                # Independence gate: the verifier must differ from the worker that ran the evaluation.
                # (The author may verify only if a different worker performed the evaluation; with a
                # two-worker team requiring a third distinct party for every verification is impossible.)
                independent = worker_id != ev["eval_worker_id"]
                if team > 1 and not independent:
                    self._event(
                        conn,
                        run_id,
                        "policy.decision",
                        {
                            "decision": "deny",
                            "action": "verification.verdict",
                            "reason": "verifier_not_independent",
                            "candidate_id": candidate_id,
                            "worker_id": worker_id,
                            "eval_worker_id": ev["eval_worker_id"],
                        },
                        actor=actor,
                    )
                    error = BoardError(
                        403,
                        "verifier_not_independent",
                        "team>1 requires a verifier different from the evaluation claimant",
                    )
                else:
                    match, mismatch_reason = self._compare_evaluations(ev, repro)
                    if worker_verdict == "pass" and match:
                        final_verdict, failure_class, mismatch_reason = "pass", None, None
                    else:
                        final_verdict = "fail"
                        if worker_verdict != "pass":
                            failure_class = "verification_mismatch" if not match else None
                            mismatch_reason = mismatch_reason or "verifier_reported_fail"
                        else:
                            failure_class = "verification_mismatch"
                    self_verified = bool(team == 1 and worker_id == ev["eval_worker_id"])
                    ver_id = new_id("v")
                    nonce = str(body.get("nonce") or body.get("reproduced_nonce") or "")
                    conn.execute(
                        "INSERT INTO verifications(id, run_id, candidate_id, evaluation_id, verifier_worker_id, eval_worker_id, verdict, reproduced_json, checklist_notes, self_verified, mismatch_reason, nonce, eval_key, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            ver_id,
                            run_id,
                            candidate_id,
                            ev["id"],
                            worker_id,
                            ev["eval_worker_id"],
                            final_verdict,
                            canonical_json(
                                {
                                    "correct": repro["correct"],
                                    "fitness": repro["fitness"],
                                    "metrics": repro["metrics"],
                                    "error": repro["error"],
                                }
                            ),
                            body.get("checklist_notes", ""),
                            int(self_verified),
                            mismatch_reason,
                            nonce,
                            body.get("eval_key", ""),
                            now,
                        ),
                    )
                    self._finish_lease(conn, lease, "completed", now)
                    conn.execute(
                        "UPDATE work_items SET status='completed', updated_at=?, completed_at=?, result_json=? WHERE id=?",
                        (now, now, canonical_json({"verification_id": ver_id, "verdict": final_verdict}), work["id"]),
                    )
                    run2 = self._run_row(conn, run_id)
                    used = min(int(cfg.budget.evals), int(run2["evals_used"]) + 1)
                    conn.execute("UPDATE runs SET evals_used=? WHERE run_id=?", (used, run_id))
                    self._event(
                        conn,
                        run_id,
                        "verification.verdict",
                        {
                            "verification_id": ver_id,
                            "candidate_id": candidate_id,
                            "evaluation_id": ev["id"],
                            "verifier_worker_id": worker_id,
                            "eval_worker_id": ev["eval_worker_id"],
                            "self_verified": self_verified,
                            "verdict": final_verdict,
                            "match": match,
                            "mismatch_reason": mismatch_reason,
                            "worker_verdict": worker_verdict,
                            "reproduced": {
                                "correct": repro["correct"],
                                "fitness": repro["fitness"],
                                "metrics": repro["metrics"],
                                "error": repro["error"],
                            },
                            "checklist_notes": body.get("checklist_notes", ""),
                            "nonce": nonce,
                            "eval_key": body.get("eval_key", ""),
                            "failure_class": failure_class,
                            "evals_used_after": used,
                        },
                        actor=actor,
                    )
                    if final_verdict == "pass":
                        conn.execute("UPDATE candidates SET status='verified' WHERE id=?", (candidate_id,))
                        self._create_work(
                            conn,
                            run_id,
                            "select",
                            candidate_id,
                            {"candidate_id": candidate_id, "verification_id": ver_id},
                        )
                    else:
                        conn.execute("UPDATE candidates SET status='rejected' WHERE id=?", (candidate_id,))
                        self._post_memory(
                            conn,
                            run_id,
                            candidate_id=candidate_id,
                            kind="failure",
                            title=f"Verification failed for candidate {candidate_id}",
                            body=f"Verification verdict=fail, match={match}, reason={mismatch_reason}. Evaluated fitness={ev['fitness']}, reproduced fitness={repro['fitness']}. Candidate flagged nondeterministic_or_failed.",
                            failure_class=failure_class or "verification_mismatch",
                            taint="untrusted",
                            author=worker_id,
                            actor=actor,
                        )
                    self._event(
                        conn,
                        run_id,
                        "work.completed",
                        {
                            "lease_id": lease_id,
                            "work_item_id": work["id"],
                            "kind": "verify",
                            "target_id": candidate_id,
                            "worker_id": worker_id,
                            "outcome": final_verdict,
                        },
                        actor=actor,
                    )
                    self._finish_if_needed(conn, run_id)
                    result = {
                        "verification_id": ver_id,
                        "verdict": final_verdict,
                        "match": match,
                        "self_verified": self_verified,
                        "mismatch_reason": mismatch_reason,
                        "select_work": final_verdict == "pass",
                    }
        self.storage.flush_outbox()
        if error:
            raise error
        return result

    def record_selection(
        self, run_id: str, candidate_id: str, worker_id: str, body: dict[str, Any], actor: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        actor = actor or _actor(worker_id=worker_id)
        now = time.time()
        cfg = self.get_config(run_id)
        error: BoardError | None = None
        result: dict[str, Any] = {}
        with self.storage.tx() as conn:
            run = self._run_row(conn, run_id)
            if not run:
                raise BoardError(404, "run_not_found", run_id)
            lease_id = body.get("lease_id", "")
            fencing = body.get("fencing_seq")
            lease, err = self._validate_lease(conn, run_id, lease_id, fencing, worker_id, "select", candidate_id, now)
            if err:
                error = self._lease_conflict(conn, run_id, lease_id, fencing, worker_id, err, "selection", actor)
            elif run["status"] != "running":
                error = BoardError(409, "run_not_running", run["status"])
            else:
                cand = dict(
                    conn.execute("SELECT * FROM candidates WHERE id=? AND run_id=?", (candidate_id, run_id)).fetchone()
                )
                ver = conn.execute(
                    "SELECT * FROM verifications WHERE candidate_id=? AND verdict='pass'", (candidate_id,)
                ).fetchone()
                work = dict(conn.execute("SELECT * FROM work_items WHERE id=?", (lease["work_item_id"],)).fetchone())
                if not ver:
                    error = self._lease_conflict(
                        conn, run_id, lease_id, fencing, worker_id, "candidate_not_verified", "selection", actor
                    )
                else:
                    rows = conn.execute(
                        "SELECT c.id, c.normalized_ast_sha, e.fitness, e.metrics_json, e.correct, v.verdict FROM candidates c "
                        "JOIN evaluations e ON e.candidate_id=c.id JOIN verifications v ON v.candidate_id=c.id "
                        "WHERE c.run_id=? AND v.verdict='pass'",
                        (run_id,),
                    ).fetchall()
                    verified = []
                    for r in rows:
                        try:
                            metrics = json.loads(r["metrics_json"])
                        except Exception:
                            metrics = {}
                        verified.append(
                            {
                                "id": r["id"],
                                "fitness": float(r["fitness"]),
                                "normalized_ast_sha": r["normalized_ast_sha"],
                                "metrics": metrics,
                            }
                        )
                    policy = cfg.archive.model_dump()
                    archive_result = compute_archive(verified, policy)
                    entries = archive_result["entries"]
                    elite_before = [
                        {
                            "candidate_id": r["candidate_id"],
                            "rank": r["rank"],
                            "kind": r["kind"],
                            "fitness": r["fitness"],
                            "novelty_score": r["novelty_score"],
                        }
                        for r in conn.execute(
                            "SELECT * FROM archive WHERE run_id=? ORDER BY rank", (run_id,)
                        ).fetchall()
                    ]
                    selected_ids = {e["candidate_id"] for e in entries}
                    for v in verified:
                        new_status = "elite" if v["id"] in selected_ids else "archived"
                        conn.execute("UPDATE candidates SET status=? WHERE id=?", (new_status, v["id"]))
                    old_best = run["best_fitness"]
                    new_best = max((float(e["fitness"]) for e in entries), default=None)
                    if new_best is not None and (old_best is None or new_best > float(old_best) + 1e-12):
                        gens = 0
                    else:
                        gens = int(run["gens_without_improvement"]) + 1
                    best_fitness = new_best if new_best is not None else old_best
                    conn.execute("DELETE FROM archive WHERE run_id=?", (run_id,))
                    for e in entries:
                        conn.execute(
                            "INSERT INTO archive(run_id, candidate_id, rank, kind, fitness, novelty_score, signature_hash, selected_at) VALUES (?,?,?,?,?,?,?,?)",
                            (
                                run_id,
                                e["candidate_id"],
                                e["rank"],
                                e["kind"],
                                e["fitness"],
                                e["novelty_score"],
                                e["signature_hash"],
                                now,
                            ),
                        )
                    conn.execute(
                        "UPDATE runs SET best_fitness=?, gens_without_improvement=? WHERE run_id=?",
                        (best_fitness, gens, run_id),
                    )
                    self._finish_lease(conn, lease, "completed", now)
                    sel_entry = next((e for e in entries if e["candidate_id"] == candidate_id), None)
                    conn.execute(
                        "UPDATE work_items SET status='completed', updated_at=?, completed_at=?, result_json=? WHERE id=?",
                        (
                            now,
                            now,
                            canonical_json(
                                {
                                    "selected": sel_entry is not None,
                                    "elite": sel_entry is not None,
                                    "archive": [e["candidate_id"] for e in entries],
                                }
                            ),
                            work["id"],
                        ),
                    )
                    self._event(
                        conn,
                        run_id,
                        "selection.made",
                        {
                            "candidate_id": candidate_id,
                            "fitness": float(cand["fitness"]) if "fitness" in cand.keys() else None,
                            "signature_hash": sel_entry["signature_hash"] if sel_entry else None,
                            "novelty_score": archive_result["scores"].get(candidate_id, 0.0),
                            "selected": sel_entry is not None,
                            "elite": sel_entry is not None,
                            "elite_kind": sel_entry["kind"] if sel_entry else None,
                            "policy": policy,
                            "policy_hash": policy_hash(policy),
                            "elite_before": elite_before,
                            "elite_after": entries,
                            "best_fitness_before": old_best,
                            "best_fitness_after": best_fitness,
                            "gens_without_improvement": gens,
                            "worker_id": worker_id,
                        },
                        actor=actor,
                    )
                    self._event(
                        conn,
                        run_id,
                        "work.completed",
                        {
                            "lease_id": lease_id,
                            "work_item_id": work["id"],
                            "kind": "select",
                            "target_id": candidate_id,
                            "worker_id": worker_id,
                            "outcome": "selected" if sel_entry else "archived",
                        },
                        actor=actor,
                    )
                    self._finish_if_needed(conn, run_id)
                    result = {
                        "selected": sel_entry is not None,
                        "elite": sel_entry is not None,
                        "elite_kind": sel_entry["kind"] if sel_entry else None,
                        "archive_size": len(entries),
                        "archive": [e["candidate_id"] for e in entries],
                    }
        self.storage.flush_outbox()
        if error:
            raise error
        return result

    # ------------------------------------------------------------- knowledge/memory
    def _post_memory(
        self,
        conn,
        run_id: str,
        candidate_id: str | None,
        kind: str,
        title: str,
        body: str,
        failure_class: str | None,
        taint: str,
        author: str | None,
        actor: dict[str, Any] | None,
    ) -> str:
        mid = new_id("m")
        now = time.time()
        taint = "trusted" if taint == "trusted" else "untrusted"
        title = title[:300]
        body = body[:8000]
        conn.execute(
            "INSERT INTO memory(id, run_id, candidate_id, kind, title, body, failure_class, taint, author, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mid, run_id, candidate_id, kind, title, body, failure_class, taint, author, now),
        )
        self._fts_insert(conn, "memory_fts", mid, run_id, title, body)
        self._event(
            conn,
            run_id,
            "memory.posted",
            {
                "id": mid,
                "candidate_id": candidate_id,
                "kind": kind,
                "title": title,
                "body": body,
                "failure_class": failure_class,
                "taint": taint,
                "author": author,
                "body_sha256": sha256_text(body),
            },
            actor=actor or _actor(worker_id=author, role="worker"),
        )
        return mid

    def add_knowledge(self, run_id: str, body: dict[str, Any], taint: str, author: str | None) -> dict[str, Any]:
        self.get_run(run_id)
        title = str(body.get("title") or "Untitled knowledge")[:300]
        text = str(body.get("body") or "")
        if not text.strip():
            raise BoardError(422, "empty_knowledge", "body is required")
        taint = "trusted" if taint == "trusted" else "untrusted"
        kid = new_id("k")
        now = time.time()
        row = {
            "id": kid,
            "run_id": run_id,
            "kind": body.get("kind") or "note",
            "title": title,
            "body": text[:20000],
            "source": body.get("source") or "worker",
            "taint": taint,
            "author": author,
            "created_at": now,
        }
        with self.storage.tx() as conn:
            conn.execute(
                "INSERT INTO knowledge(id, run_id, kind, title, body, source, taint, author, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (kid, run_id, row["kind"], title, row["body"], row["source"], taint, author, now),
            )
            self._fts_insert(conn, "knowledge_fts", kid, run_id, title, row["body"])
            self._event(
                conn,
                run_id,
                "knowledge.posted",
                {
                    **{k: row[k] for k in ("id", "kind", "title", "source", "taint", "author")},
                    "body_sha256": sha256_text(row["body"]),
                    "body": row["body"],
                },
                actor=_actor(worker_id=author, role="worker"),
            )
        self.storage.flush_outbox()
        return row

    def add_memory(self, run_id: str, body: dict[str, Any], taint: str, author: str | None) -> dict[str, Any]:
        self.get_run(run_id)
        title = str(body.get("title") or "Attempt note")[:300]
        text = str(body.get("body") or "")
        if not text.strip():
            raise BoardError(422, "empty_memory", "body is required")
        taint = "trusted" if taint == "trusted" else "untrusted"
        with self.storage.tx() as conn:
            mid = self._post_memory(
                conn,
                run_id,
                candidate_id=body.get("candidate_id"),
                kind=body.get("kind") or "note",
                title=title,
                body=text,
                failure_class=body.get("failure_class"),
                taint=taint,
                author=author,
                actor=_actor(worker_id=author, role="worker"),
            )
        self.storage.flush_outbox()
        row = self.storage.query_one("SELECT * FROM memory WHERE id=?", (mid,))
        return row or {"id": mid}

    # ---------------------------------------------------------------- approvals
    def request_approval(self, run_id: str, body: dict[str, Any], requested_by: str) -> dict[str, Any]:
        self.get_run(run_id)
        action = str(body.get("action") or "")
        if not action:
            raise BoardError(422, "invalid_approval", "action required")
        args = body.get("args") or {}
        aid = new_id("a")
        now = time.time()
        with self.storage.tx() as conn:
            conn.execute(
                "INSERT INTO approvals(id, run_id, action, args_json, status, requested_by, created_at) VALUES (?,?,?,?,?,?,?)",
                (aid, run_id, action, canonical_json(args), "pending", requested_by, now),
            )
            self._event(
                conn,
                run_id,
                "approval.requested",
                {"approval_id": aid, "action": action, "args": args, "requested_by": requested_by},
                actor=_actor(worker_id=requested_by, role="worker"),
            )
            self._event(
                conn,
                run_id,
                "policy.decision",
                {
                    "decision": "ask",
                    "action": action,
                    "args": args,
                    "approval_id": aid,
                    "reason": "human approval required",
                },
                actor=_actor(worker_id=requested_by, role="worker"),
            )
        self.storage.flush_outbox()
        return self.storage.query_one("SELECT * FROM approvals WHERE id=?", (aid,)) or {"id": aid}

    def decide_approval(
        self, run_id: str, approval_id: str, decision: str, decided_by: str = "admin"
    ) -> dict[str, Any]:
        if decision not in ("granted", "denied"):
            raise BoardError(422, "invalid_decision", "decision must be granted or denied")
        now = time.time()
        error: BoardError | None = None
        with self.storage.tx() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id=? AND run_id=?", (approval_id, run_id)).fetchone()
            if not row:
                error = BoardError(404, "approval_not_found", approval_id)
            elif row["status"] != "pending":
                error = BoardError(409, "approval_already_decided", row["status"])
            else:
                args = json.loads(row["args_json"])
                conn.execute(
                    "UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE id=?",
                    (decision, decided_by, now, approval_id),
                )
                self._event(
                    conn,
                    run_id,
                    "approval.granted" if decision == "granted" else "approval.denied",
                    {"approval_id": approval_id, "action": row["action"], "args": args, "decided_by": decided_by},
                    actor=_actor(worker_id=decided_by, role="admin"),
                )
                if decision == "granted" and row["action"] in ("extend_budget", "budget.extend"):
                    run = self._run_row(conn, run_id)
                    if run:
                        cfg = json.loads(run["config_json"])
                        b = cfg["budget"]
                        if args.get("tokens") is not None:
                            b["tokens"] = int(b["tokens"]) + int(args["tokens"])
                        if args.get("evals") is not None:
                            b["evals"] = int(b["evals"]) + int(args["evals"])
                        if args.get("time_seconds") is not None:
                            b["time_seconds"] = float(b["time_seconds"]) + float(args["time_seconds"])
                        cfg_json = canonical_json(cfg)
                        conn.execute(
                            "UPDATE runs SET config_json=?, config_sha256=?, tokens_exhausted=0 WHERE run_id=?",
                            (cfg_json, sha256_text(cfg_json), run_id),
                        )
                        if run["status"] == "completed" and run["stop_reason"] in (
                            "tokens_budget",
                            "evals_budget",
                            "time_budget",
                        ):
                            conn.execute(
                                "UPDATE runs SET status='running', stop_reason=NULL, ended_at=NULL, stop_requested=0 WHERE run_id=?",
                                (run_id,),
                            )
                            self._event(
                                conn,
                                run_id,
                                "run.created",
                                {
                                    "run_id": run_id,
                                    "resumed": True,
                                    "reason": "budget_extension_granted",
                                    "config_sha256": sha256_text(cfg_json),
                                },
                                actor=_actor(worker_id="admin", role="admin"),
                            )
                        self._event(
                            conn,
                            run_id,
                            "budget.updated",
                            {"resource": "all", "budget": b, "reason": "approval_granted", "approval_id": approval_id},
                            actor=_actor(worker_id="admin", role="admin"),
                        )
        self.storage.flush_outbox()
        if error:
            raise error
        return self.storage.query_one("SELECT * FROM approvals WHERE id=?", (approval_id,)) or {"id": approval_id}

    def list_approvals(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if run_id:
            return self.storage.query("SELECT * FROM approvals WHERE run_id=? ORDER BY created_at DESC", (run_id,))
        return self.storage.query("SELECT * FROM approvals ORDER BY created_at DESC")

    # ------------------------------------------------------- policy log helper
    def log_policy_decision(self, run_id: str, body: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
        self.get_run(run_id)
        payload = dict(body)
        payload.setdefault("decision", "deny")
        payload.setdefault("action", "unknown")
        if payload["decision"] not in ("allow", "deny", "ask"):
            payload["decision"] = "deny"
        with self.storage.tx() as conn:
            self._event(conn, run_id, "policy.decision", payload, actor=actor)
        self.storage.flush_outbox()
        return {"ok": True}

    # -------------------------------------------------------------- candidate views
    def candidate_detail(
        self, candidate_id: str, run_id: str | None = None, include_code: bool = True
    ) -> dict[str, Any]:
        cand = self.storage.query_one("SELECT * FROM candidates WHERE id=?", (candidate_id,))
        if not cand or (run_id and cand["run_id"] != run_id):
            raise BoardError(404, "candidate_not_found", candidate_id)
        for key in ("parent_ids", "model_call_ids", "context_refs", "taint_sources"):
            try:
                cand[key] = json.loads(cand[key]) if cand[key] else ([] if key != "context_refs" else {})
            except Exception:
                pass
        if include_code:
            try:
                cand["program_code"] = self.blobs.get_text(cand["program_sha256"])
            except Exception:
                cand["program_code"] = ""
        ev = self.storage.query_one("SELECT * FROM evaluations WHERE candidate_id=?", (candidate_id,))
        if ev:
            ev = dict(ev)
            ev["metrics"] = json.loads(ev.pop("metrics_json") or "{}")
            ev["correct"] = bool(ev["correct"])
            ev["cache_hit"] = bool(ev["cache_hit"])
        ver = self.storage.query_one("SELECT * FROM verifications WHERE candidate_id=?", (candidate_id,))
        if ver:
            ver = dict(ver)
            ver["reproduced"] = json.loads(ver.pop("reproduced_json") or "{}")
            ver["self_verified"] = bool(ver["self_verified"])
        archive = self.storage.query_one("SELECT * FROM archive WHERE candidate_id=?", (candidate_id,))
        children = self.storage.query("SELECT id FROM candidates WHERE run_id=?", (cand["run_id"],))
        child_ids = []
        for ch in children:
            p = self.storage.query_one("SELECT parent_ids FROM candidates WHERE id=?", (ch["id"],))
            try:
                if candidate_id in json.loads(p["parent_ids"] or "[]"):
                    child_ids.append(ch["id"])
            except Exception:
                pass
        return {"candidate": cand, "evaluation": ev, "verification": ver, "archive": archive, "children": child_ids}

    def list_candidates(self, run_id: str) -> list[dict[str, Any]]:
        self.get_run(run_id)
        rows = self.storage.query(
            "SELECT c.id, c.run_id, c.generation, c.status, c.author_worker, c.role, c.model, c.mutation_note, c.created_at, c.tokens_spent, "
            "c.parent_ids, c.program_sha256, c.normalized_ast_sha, e.correct, e.fitness, e.error, e.failure_class, v.verdict AS verification_verdict, "
            "v.self_verified, a.rank AS archive_rank, a.kind AS archive_kind, a.novelty_score "
            "FROM candidates c LEFT JOIN evaluations e ON e.candidate_id=c.id LEFT JOIN verifications v ON v.candidate_id=c.id "
            "LEFT JOIN archive a ON a.candidate_id=c.id WHERE c.run_id=? ORDER BY c.created_at",
            (run_id,),
        )
        for r in rows:
            try:
                r["parent_ids"] = json.loads(r["parent_ids"] or "[]")
            except Exception:
                r["parent_ids"] = []
            r["correct"] = bool(r["correct"]) if r["correct"] is not None else None
            r["self_verified"] = bool(r["self_verified"]) if r["self_verified"] is not None else None
        return rows

    def evaluation_for(self, candidate_id: str) -> dict[str, Any] | None:
        ev = self.storage.query_one("SELECT * FROM evaluations WHERE candidate_id=?", (candidate_id,))
        if ev:
            ev = dict(ev)
            ev["metrics"] = json.loads(ev.pop("metrics_json") or "{}")
        return ev

    def worker_action(self, run_id: str, worker_id: str, action: str, detail: dict[str, Any] | None = None) -> None:
        try:
            with self.storage.tx() as conn:
                conn.execute(
                    "INSERT INTO worker_actions(run_id, worker_id, action, detail_json, created_at) VALUES (?,?,?,?,?)",
                    (run_id, worker_id, action, canonical_json(detail or {}), time.time()),
                )
        except Exception:
            pass
