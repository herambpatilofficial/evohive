"""Sandboxed candidate execution.

Two runners are provided:

* ``docker`` (production / compose): a fresh unprivileged, network-less,
  read-only container per execution with the concrete flags from the spec.
* ``local`` (development / CI fallback when Docker is unavailable): a subprocess
  with rlimits (POSIX), a stripped environment and a wall-clock timeout. It is
  always labelled ``local-dev`` in results and never pretends to be a container.

Candidate code is statically validated by the evaluator service *and* by the
trusted evaluator image before any candidate code is imported.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evohive.common.tasks import TaskSpec
from evohive.common.util import sha256_bytes, sha256_text

DOCKER_BASE_IMAGE_NOTE = (
    "task evaluator images are built locally from the trusted task folder; no code is downloaded at runtime"
)


@dataclass
class SandboxResult:
    evaluation: dict[str, Any]
    logs_sha256: str
    mode: str
    duration_ms: float
    raw_stdout: bytes = b""
    raw_stderr: bytes = b""


def failure_evaluation(error: str, fitness: float = -1e9, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"correct": False, "fitness": float(fitness), "metrics": metrics or {}, "error": error}


def normalize_evaluation(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return failure_evaluation("evaluator_error: evaluator result is not a JSON object")
    try:
        correct = raw.get("correct")
        fitness = raw.get("fitness")
        metrics = raw.get("metrics", {})
        error = raw.get("error")
        if not isinstance(correct, bool):
            return failure_evaluation("evaluator_error: correct must be a boolean")
        if isinstance(fitness, bool):
            return failure_evaluation("evaluator_error: fitness must be numeric")
        fitness_f = float(fitness)
        if fitness_f != fitness_f or fitness_f in (float("inf"), float("-inf")):
            return failure_evaluation("evaluator_error: fitness must be finite")
        if not isinstance(metrics, dict):
            return failure_evaluation("evaluator_error: metrics must be an object")
        if error is not None and not isinstance(error, str):
            error = str(error)
        return {"correct": correct, "fitness": fitness_f, "metrics": metrics, "error": error}
    except (TypeError, ValueError) as exc:
        return failure_evaluation(f"evaluator_error: invalid evaluator result ({exc})")


DOCKER_CONTAINER_RESULT_PATH = "/out/eval_result.json"


def build_docker_create_command(
    task: TaskSpec,
    candidate_path: Path,
    container_name: str,
    host_candidate_path: Path | None = None,
    output_dir: Path | None = None,
    host_output_dir: Path | None = None,
) -> list[str]:
    """Return the exact ``docker create`` argv (also asserted by the sandbox tests).

    ``host_candidate_path`` / ``host_output_dir`` are used when the evaluator itself runs in a
    container: Docker-out-of-Docker bind mounts are resolved by the host daemon, so both mounted
    paths must live on host-visible paths even though the evaluator writes through container-side
    mounts of the same directories.

    The sandbox root filesystem is read-only and ``/tmp`` is an ephemeral tmpfs (destroyed when the
    container stops). The trusted evaluator therefore writes its result to ``/out/eval_result.json``
    in a dedicated, empty, per-evaluation directory bind-mounted read-write at ``/out``. Candidate
    code is statically blocked from filesystem APIs and the trusted evaluator writes the result only
    after candidate execution returns, overwriting anything that may have been placed there.
    """
    mount_source = str(host_candidate_path if host_candidate_path is not None else candidate_path.resolve())
    out_dir = Path(output_dir) if output_dir is not None else candidate_path.parent / "out"
    out_source = str(host_output_dir if host_output_dir is not None else out_dir.resolve())
    timeout = float(task.runtime_timeout_s)
    cmd = [
        "docker",
        "create",
        "--name",
        container_name,
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "64",
        "--memory",
        f"{int(task.memory_mb)}m",
        "--cpus",
        str(float(task.cpus)),
        "--ulimit",
        f"cpu={int(timeout) + 5}",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--env",
        "HOME=/tmp",
        "--pull",
        "never",
        "-v",
        f"{mount_source}:/submission/candidate.py:ro",
        "-v",
        f"{out_source}:/out:rw",
        "-w",
        "/submission",
        task.image,
        "python",
        "/eval/evaluator.py",
        "/submission/candidate.py",
        "--seed",
        str(task.eval_seed),
        "--out",
        DOCKER_CONTAINER_RESULT_PATH,
    ]
    return cmd


def run_docker(
    task: TaskSpec,
    candidate_path: Path,
    timeout_s: float,
    host_candidate_path: Path | None = None,
    output_dir: Path | None = None,
    host_output_dir: Path | None = None,
) -> SandboxResult:
    name = f"evohive-eval-{uuid.uuid4().hex[:12]}"
    start = time.perf_counter()
    stdout = b""
    stderr = b""
    raw: Any = None
    error: str | None = None
    cleanup_output = output_dir is None
    out_dir = Path(output_dir) if output_dir is not None else Path(tempfile.mkdtemp(prefix="evohive-out-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    # The sandboxed process runs as UID 65534; the per-evaluation output directory is empty and
    # dedicated to one result file. No other host path is writable from inside the sandbox.
    try:
        os.chmod(out_dir, 0o777)
    except OSError:
        pass
    create = build_docker_create_command(
        task,
        candidate_path,
        name,
        host_candidate_path=host_candidate_path,
        output_dir=out_dir,
        host_output_dir=host_output_dir,
    )
    try:
        cp = subprocess.run(create, capture_output=True, timeout=30)
        if cp.returncode != 0:
            error = (
                f"evaluator_error: docker create failed ({cp.returncode}): {cp.stderr.decode(errors='replace')[:300]}"
            )
        else:
            try:
                sp = subprocess.run(["docker", "start", "-a", name], capture_output=True, timeout=timeout_s + 2)
                stdout, stderr = sp.stdout, sp.stderr
            except subprocess.TimeoutExpired as exc:
                stdout = exc.stdout or b""
                stderr = exc.stderr or b""
                subprocess.run(["docker", "kill", name], capture_output=True, timeout=10)
                error = f"evaluator_timeout: container exceeded {timeout_s:.1f}s (+2s grace)"
            if error is None:
                # A tmpfs is destroyed when the container stops, so the result is retrieved from the
                # dedicated host directory instead of `docker cp` from /tmp.
                result_file = out_dir / "eval_result.json"
                try:
                    raw = json.loads(result_file.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    detail = (stderr or stdout).decode("utf-8", errors="replace").strip()[:200]
                    error = "evaluator_error: no result file produced" + (f" ({detail})" if detail else "")
                except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
                    error = f"evaluator_error: result file is not valid JSON ({exc})"
    except FileNotFoundError:
        error = "evaluator_error: docker executable not found"
    except subprocess.TimeoutExpired:
        error = "evaluator_timeout: sandbox operation timed out"
    finally:
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
        except Exception:
            pass
        if cleanup_output:
            shutil.rmtree(out_dir, ignore_errors=True)
    duration_ms = (time.perf_counter() - start) * 1000.0
    logs_sha = sha256_bytes(stdout + b"\n--stderr--\n" + stderr)
    if error is not None:
        return SandboxResult(failure_evaluation(error), logs_sha, "docker", duration_ms, stdout, stderr)
    evaluation = normalize_evaluation(raw)
    evaluation.setdefault("duration_ms", duration_ms)
    return SandboxResult(evaluation, logs_sha, "docker", duration_ms, stdout, stderr)


def _limit_resources(timeout_s: float, mem_mb: int) -> Any:
    def _preexec() -> None:  # pragma: no cover - POSIX only
        try:
            import resource

            cpu = max(1, int(timeout_s) + 1)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            mem = int(mem_mb) * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
            resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
            os.setsid()
        except Exception:
            pass

    return _preexec if os.name == "posix" else None


def run_local(task: TaskSpec, candidate_code: str, timeout_s: float) -> SandboxResult:
    """Subprocess fallback. Used for mock/CI runs without Docker; labelled local-dev."""
    start = time.perf_counter()
    tmp = Path(tempfile.mkdtemp(prefix="evohive-eval-"))
    stdout = b""
    stderr = b""
    error: str | None = None
    raw: Any = None
    try:
        eval_dir = tmp / "eval"
        shutil.copytree(task.path / "evaluator", eval_dir)
        sub_dir = tmp / "submission"
        sub_dir.mkdir()
        cand_path = sub_dir / "candidate.py"
        cand_path.write_text(candidate_code, encoding="utf-8")
        out_path = tmp / "eval_result.json"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "HOME": str(tmp),
        }
        cmd = [
            sys.executable,
            str(eval_dir / "evaluator.py"),
            str(cand_path),
            "--seed",
            str(task.eval_seed),
            "--out",
            str(out_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(tmp),
                env=env,
                capture_output=True,
                timeout=timeout_s + 2,
                preexec_fn=_limit_resources(timeout_s, task.memory_mb),
            )
            stdout, stderr = proc.stdout, proc.stderr
            if out_path.is_file():
                try:
                    raw = json.loads(out_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    error = f"evaluator_error: result file is not valid JSON ({exc})"
            elif proc.returncode == 124:
                error = f"evaluator_timeout: exceeded {timeout_s:.1f}s"
            else:
                error = f"evaluator_error: evaluator exited {proc.returncode} without a result file"
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or b""
            stderr = exc.stderr or b""
            error = f"evaluator_timeout: exceeded {timeout_s:.1f}s"
    except Exception as exc:
        error = f"evaluator_error: local runner failure: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    duration_ms = (time.perf_counter() - start) * 1000.0
    logs_sha = sha256_bytes(stdout + b"\n--stderr--\n" + stderr)
    if error is not None:
        return SandboxResult(failure_evaluation(error), logs_sha, "local-dev", duration_ms, stdout, stderr)
    evaluation = normalize_evaluation(raw)
    evaluation.setdefault("duration_ms", duration_ms)
    return SandboxResult(evaluation, logs_sha, "local-dev", duration_ms, stdout, stderr)


def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=4)
        return proc.returncode == 0
    except Exception:
        return False


def eval_key_for(task: TaskSpec, program_sha256: str) -> str:
    limits = {
        "max_program_bytes": int(task.limits.get("max_program_bytes", 20000)),
        "runtime_timeout_s": float(task.runtime_timeout_s),
        "memory_mb": int(task.memory_mb),
        "cpus": float(task.cpus),
        "network": task.network,
    }
    return sha256_text(
        json.dumps(
            {
                "program_sha256": program_sha256,
                "evaluator_sha256": task.evaluator_sha256,
                "seed": task.eval_seed,
                "limits": limits,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
