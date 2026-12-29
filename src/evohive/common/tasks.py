"""Task-pack loading. Task folders are trusted inputs."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import repo_root
from .util import canonical_json, sha256_text

_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


@dataclass
class TaskSpec:
    name: str
    title: str
    version: int
    path: Path
    meta: dict[str, Any]
    statement: str
    seed_code: str
    seed_sha256: str
    statement_sha256: str
    evaluator_sha256: str
    allowed_imports: list[str]
    limits: dict[str, Any]
    runtime_timeout_s: float
    memory_mb: int
    cpus: float
    network: str
    eval_seed: int
    image: str
    baseline: dict[str, Any]
    knowledge: list[dict[str, Any]] = field(default_factory=list)


def default_tasks_dir() -> Path:
    env = os.environ.get("EVOHIVE_TASKS_DIR")
    if env:
        return Path(env)
    root = repo_root()
    if (root / "tasks").is_dir():
        return root / "tasks"
    return Path.cwd() / "tasks"


def task_names(tasks_dir: str | os.PathLike[str] | None = None) -> list[str]:
    base = Path(tasks_dir) if tasks_dir else default_tasks_dir()
    if not base.is_dir():
        return []
    names = []
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / "task.yaml").is_file():
            names.append(child.name)
    return names


def compute_evaluator_sha256(evaluator_dir: Path) -> str:
    """Hash every file of the trusted evaluator folder (path + content)."""
    h = []
    for path in sorted(evaluator_dir.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        rel = path.relative_to(evaluator_dir).as_posix()
        data = path.read_bytes()
        h.append({"path": rel, "sha256": sha256_text(data.decode("utf-8", errors="replace"))})
    return sha256_text(canonical_json(h))


def _read_meta(path: Path, name: str) -> dict[str, Any]:
    with open(path / "task.yaml", encoding="utf-8") as fh:
        meta = yaml.safe_load(fh) or {}
    if meta.get("name") != name:
        raise ValueError(f"task.yaml name {meta.get('name')!r} does not match folder {name!r}")
    return meta


def _evaluator_hash(path: Path, name: str) -> str:
    evaluator_dir = path / "evaluator"
    if evaluator_dir.is_dir():
        return compute_evaluator_sha256(evaluator_dir)
    # Sanitized task packs (board/viewer images) contain no evaluator source; they carry the
    # build-time hash in pack_manifest.json so config snapshots and lineage still agree.
    manifest = path / "pack_manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            value = str(data.get("evaluator_sha256") or "")
            if len(value) == 64:
                return value
        except (json.JSONDecodeError, OSError):
            pass
    raise FileNotFoundError(f"task {name!r} has no evaluator/ folder or pack_manifest.json")


def _task_spec(name: str, path: Path, meta: dict[str, Any], *, full: bool) -> TaskSpec:
    statement = (path / "statement.md").read_text(encoding="utf-8") if full else ""
    seed_code = (path / "seed.py").read_text(encoding="utf-8") if full else ""
    ev = meta.get("evaluator", {})
    knowledge: list[dict[str, Any]] = []
    if full:
        for idx, rel in enumerate(meta.get("knowledge", [])):
            kpath = path / rel
            if not kpath.is_file():
                raise FileNotFoundError(f"knowledge file missing: {kpath}")
            body = kpath.read_text(encoding="utf-8")
            title = _first_heading(body) or kpath.stem.replace("_", " ").title()
            knowledge.append(
                {
                    "id": f"kp-{name}-{idx}-{sha256_text(body)[:6]}",
                    "kind": "task-pack",
                    "title": title,
                    "body": body,
                    "source": rel,
                    "taint": "trusted",
                    "author": "task-pack",
                }
            )
    baseline_path = path / "baseline.json"
    baseline: dict[str, Any] = {}
    if baseline_path.is_file():
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    return TaskSpec(
        name=name,
        title=str(meta.get("title", name)),
        version=int(meta.get("version", 1)),
        path=path,
        meta=meta,
        statement=statement,
        seed_code=seed_code,
        seed_sha256=sha256_text(seed_code) if full else "",
        statement_sha256=sha256_text(statement) if full else "",
        evaluator_sha256=_evaluator_hash(path, name),
        allowed_imports=list(meta.get("allowed_imports", [])),
        limits=dict(meta.get("limits", {})),
        runtime_timeout_s=float(ev.get("runtime_timeout_s", 20)),
        memory_mb=int(ev.get("memory_mb", 512)),
        cpus=float(ev.get("cpu", 1.0)),
        network=str(ev.get("network", "none")),
        eval_seed=int(ev.get("seed", 12345)),
        image=str(ev.get("image", f"evohive-eval-{name}:1")),
        baseline=baseline,
        knowledge=knowledge,
    )


def load_task(name: str, tasks_dir: str | os.PathLike[str] | None = None) -> TaskSpec:
    """Load a full task pack (repo tasks) or a sanitized board/viewer pack with manifest."""
    if not _SAFE_NAME.match(name or ""):
        raise ValueError(f"invalid task name: {name!r}")
    base = Path(tasks_dir) if tasks_dir else default_tasks_dir()
    path = base / name
    if not path.is_dir():
        raise FileNotFoundError(f"task {name!r} not found in {base}")
    meta = _read_meta(path, name)
    for required in ("statement.md", "seed.py"):
        if not (path / required).is_file():
            raise FileNotFoundError(f"task {name!r} is missing {required}")
    return _task_spec(name, path, meta, full=True)


def load_evaluator_task(name: str, tasks_dir: str | os.PathLike[str] | None = None) -> TaskSpec:
    """Load only what the trusted evaluator needs (task.yaml + evaluator/ folder).

    Used by the compose evaluator service, whose task directory contains only task.yaml and
    evaluator/ for each task (no seed, knowledge, statement, examples or baseline).
    """
    if not _SAFE_NAME.match(name or ""):
        raise ValueError(f"invalid task name: {name!r}")
    base = Path(tasks_dir) if tasks_dir else default_tasks_dir()
    path = base / name
    if not path.is_dir():
        raise FileNotFoundError(f"task {name!r} not found in {base}")
    meta = _read_meta(path, name)
    evaluator_dir = path / "evaluator"
    if not (evaluator_dir / "evaluator.py").is_file():
        raise FileNotFoundError(f"task {name!r} has no evaluator/evaluator.py in {base}")
    return _task_spec(name, path, meta, full=False)


def _first_heading(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith("#"):
            return line.lstrip("#").strip()
    return None


def task_public_summary(task: TaskSpec) -> dict[str, Any]:
    """Task metadata that is safe to show to workers (never evaluator source)."""
    return {
        "name": task.name,
        "title": task.title,
        "version": task.version,
        "statement": task.statement,
        "allowed_imports": task.allowed_imports,
        "limits": task.limits,
        "seed_sha256": task.seed_sha256,
        "evaluator_sha256": task.evaluator_sha256,
        "baseline": task.baseline,
        "evaluation_budget_default": task.meta.get("evaluation_budget_default"),
    }
