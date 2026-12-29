"""Evaluator service: trusted validation, sandbox execution and deterministic cache."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from evohive.common.constraints import static_check
from evohive.common.storage import Storage
from evohive.common.tasks import TaskSpec, load_evaluator_task
from evohive.common.util import atomic_write, read_json_file, sha256_text
from evohive.workspace.cas import BlobStore

from .runner import SandboxResult, docker_available, eval_key_for, failure_evaluation, run_docker, run_local


class EvaluatorError(Exception):
    def __init__(self, status_code: int, reason: str, detail: Any = None):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason
        self.detail = detail


class EvaluatorService:
    def __init__(self, storage: Storage, tasks_dir: Any = None, sandbox_mode: str | None = None):
        self.storage = storage
        self.tasks_dir = tasks_dir or storage.tasks_dir
        self.blobs = BlobStore(storage)
        requested = (sandbox_mode or os.environ.get("EVOHIVE_SANDBOX") or "auto").lower()
        if requested == "auto":
            requested = "docker" if docker_available() else "local"
        self.sandbox_mode = "docker" if requested == "docker" else "local"
        self.mode_label = "docker" if self.sandbox_mode == "docker" else "local-dev"

    def _cache_path(self, eval_key: str) -> Path:
        return self.storage.eval_cache_dir / f"{eval_key}.json"

    def cache_get(self, eval_key: str) -> dict[str, Any] | None:
        data = read_json_file(self._cache_path(eval_key))
        return data if isinstance(data, dict) else None

    def _cache_put(self, eval_key: str, payload: dict[str, Any]) -> None:
        atomic_write(self._cache_path(eval_key), json.dumps(payload, sort_keys=True).encode("utf-8"))

    def _log_constraint_denial(
        self, run_id: str, actor: dict[str, Any] | None, candidate_sha: str, reason: str
    ) -> None:
        try:
            self.storage.ledger.append(
                run_id,
                "policy.decision",
                {
                    "decision": "deny",
                    "action": "eval.run",
                    "profile": "trusted-evaluator",
                    "reason": f"constraint_violation: {reason}",
                    "failure_class": "policy_denied",
                    "candidate_sha256": candidate_sha,
                    "enforced_by": "trusted_evaluator_static_scan",
                    "sandbox_executed": False,
                },
                actor={
                    "worker_id": (actor or {}).get("worker_id"),
                    "token_id": (actor or {}).get("token_id"),
                    "role": (actor or {}).get("role"),
                },
                task_id="evaluator",
            )
        except Exception:
            pass

    def evaluate(
        self,
        run_id: str,
        task_name: str,
        candidate_sha256: str,
        nonce: str,
        purpose: str = "evaluate",
        actor: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if purpose not in ("evaluate", "verify"):
            raise EvaluatorError(422, "invalid_purpose", "purpose must be evaluate or verify")
        task: TaskSpec = load_evaluator_task(task_name, self.tasks_dir)
        # The blob must belong to a candidate of this run.
        cand = self.storage.query_one(
            "SELECT id, program_sha256 FROM candidates WHERE run_id=? AND program_sha256=? LIMIT 1",
            (run_id, candidate_sha256),
        )
        if not cand:
            raise EvaluatorError(404, "candidate_not_found", "candidate blob is not registered for this run")
        try:
            code = self.blobs.get_text(candidate_sha256)
        except Exception:
            raise EvaluatorError(404, "blob_not_found", candidate_sha256) from None
        eval_key = eval_key_for(task, candidate_sha256)

        # Cached deterministic evaluation (only for the evaluate phase; verification is always fresh).
        if purpose == "evaluate":
            cached = self.cache_get(eval_key)
            if cached and isinstance(cached.get("evaluation"), dict):
                return {
                    "evaluation": cached["evaluation"],
                    "eval_key": eval_key,
                    "sandbox_logs_sha256": cached.get("sandbox_logs_sha256", ""),
                    "cache_hit": True,
                    "sandbox_mode": cached.get("sandbox_mode", self.mode_label),
                    "nonce": nonce,
                    "purpose": purpose,
                    "cache_written": False,
                    "evaluator_sha256": task.evaluator_sha256,
                    "seed": task.eval_seed,
                }

        max_bytes = int(task.limits.get("max_program_bytes", 20000))
        timeout_s = min(float(task.runtime_timeout_s), 120.0)
        check = static_check(code, task.allowed_imports, max_bytes)
        if not check.ok:
            self._log_constraint_denial(run_id, actor, candidate_sha256, check.reason)
            evaluation = failure_evaluation(
                f"constraint_violation: {check.reason}",
                fitness=-1e9,
                metrics={"constraint_violation": 1.0, "runtime_ms": 0.0},
            )
            evaluation["duration_ms"] = 0.0
            logs_sha = sha256_text("")
            result = {
                "evaluation": evaluation,
                "eval_key": eval_key,
                "sandbox_logs_sha256": logs_sha,
                "cache_hit": False,
                "sandbox_mode": self.mode_label,
                "nonce": nonce,
                "purpose": purpose,
                "cache_written": False,
                "skipped_by": "trusted_evaluator_static_scan",
                "evaluator_sha256": task.evaluator_sha256,
                "seed": task.eval_seed,
            }
            if purpose == "evaluate":
                self._cache_put(
                    eval_key,
                    {
                        "evaluation": evaluation,
                        "eval_key": eval_key,
                        "sandbox_logs_sha256": logs_sha,
                        "sandbox_mode": self.mode_label,
                    },
                )
                result["cache_written"] = True
            return result

        if self.sandbox_mode == "docker":
            # Per-evaluation host directory containing candidate.py (mounted read-only) and out/
            # (mounted read-write at /out for the trusted result file). When the evaluator service
            # itself runs in a container (compose), the host Docker daemon resolves bind-mount sources
            # in the HOST namespace, so the directory lives under EVOHIVE_DOCKER_MOUNT_ROOT (container
            # side, e.g. /host-state/tmp) and is passed as EVOHIVE_DOCKER_HOST_ROOT/<name> to docker.
            mount_root = os.environ.get("EVOHIVE_DOCKER_MOUNT_ROOT")
            host_root = os.environ.get("EVOHIVE_DOCKER_HOST_ROOT")
            host_candidate: Any = None
            host_output: Any = None
            if mount_root and host_root:
                base = Path(mount_root)
                base.mkdir(parents=True, exist_ok=True)
                work_dir = base / f"eval-{uuid.uuid4().hex}"
                work_dir.mkdir(parents=True)
                host_work = (Path(host_root) / work_dir.name).as_posix()
                host_candidate = f"{host_work}/candidate.py"
                host_output = f"{host_work}/out"
            else:
                work_dir = Path(tempfile.mkdtemp(prefix="evohive-eval-"))
            try:
                os.chmod(work_dir, 0o755)
                candidate_path = work_dir / "candidate.py"
                with open(candidate_path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(code)
                os.chmod(candidate_path, 0o644)
                out_dir = work_dir / "out"
                out_dir.mkdir(exist_ok=True)
                os.chmod(out_dir, 0o777)
                sb: SandboxResult = run_docker(
                    task,
                    candidate_path,
                    timeout_s,
                    host_candidate_path=host_candidate,
                    output_dir=out_dir,
                    host_output_dir=host_output,
                )
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
        else:
            sb = run_local(task, code, timeout_s)

        evaluation = dict(sb.evaluation)
        evaluation["duration_ms"] = round(sb.duration_ms, 3)
        # runtime_ms is informational (never part of fitness, behaviour signature or comparison values;
        # verification compares metric keys, correct and fitness only).
        if isinstance(evaluation.get("metrics"), dict):
            evaluation["metrics"] = {**evaluation["metrics"], "runtime_ms": round(sb.duration_ms, 3)}
        result = {
            "evaluation": evaluation,
            "eval_key": eval_key,
            "sandbox_logs_sha256": sb.logs_sha256,
            "cache_hit": False,
            "sandbox_mode": sb.mode,
            "nonce": nonce,
            "purpose": purpose,
            "cache_written": False,
            "evaluator_sha256": task.evaluator_sha256,
            "seed": task.eval_seed,
        }
        # Only a fresh evaluate-phase execution populates the deterministic cache.
        if purpose == "evaluate":
            self._cache_put(
                eval_key,
                {
                    "evaluation": evaluation,
                    "eval_key": eval_key,
                    "sandbox_logs_sha256": sb.logs_sha256,
                    "sandbox_mode": sb.mode,
                },
            )
            result["cache_written"] = True
        return result

    def cache_entry(self, eval_key: str) -> dict[str, Any] | None:
        return self.cache_get(eval_key)
