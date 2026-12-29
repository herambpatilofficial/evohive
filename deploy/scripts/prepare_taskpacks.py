#!/usr/bin/env python3
"""Build-time helper: copy only worker/viewer-safe task files (never evaluator/ or tests/).

Also writes ``pack_manifest.json`` with the build-time evaluator hash so the board can snapshot
and audit configs without ever possessing evaluator source.

Usage: prepare_taskpacks.py <source_tasks_dir> <dest_tasks_dir>
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

ALLOWED_FILES = ["task.yaml", "statement.md", "seed.py", "baseline.json"]
ALLOWED_DIRS = ["knowledge", "examples"]
FORBIDDEN_NAMES = {"evaluator", "tests", "test_hidden.py", "Dockerfile"}


def _evaluator_sha256(evaluator_dir: Path) -> str:
    """Same algorithm as evohive.common.tasks.compute_evaluator_sha256 (kept standalone for builds)."""
    entries = []
    for path in sorted(evaluator_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        rel = path.relative_to(evaluator_dir).as_posix()
        entries.append({"path": rel, "sha256": hashlib.sha256(path.read_bytes().decode("utf-8", errors="replace").encode("utf-8")).hexdigest()})
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for task_dir in sorted(p for p in src.iterdir() if p.is_dir() and (p / "task.yaml").is_file()):
        out = dst / task_dir.name
        out.mkdir()
        for name in ALLOWED_FILES:
            f = task_dir / name
            if f.is_file():
                shutil.copy2(f, out / name)
        for dname in ALLOWED_DIRS:
            d = task_dir / dname
            if d.is_dir():
                for f in sorted(d.rglob("*")):
                    if f.is_file() and f.name not in FORBIDDEN_NAMES and "evaluator" not in f.parts and "tests" not in f.parts:
                        rel = f.relative_to(task_dir)
                        (out / rel).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(f, out / rel)
        ev = task_dir / "evaluator"
        manifest = {"task": task_dir.name, "evaluator_sha256": _evaluator_sha256(ev) if ev.is_dir() else "0" * 64, "note": "Task pack sanitized at image build time; evaluator source/tests are not present."}
        (out / "pack_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"prepared task packs in {dst}: {[p.name for p in sorted(dst.iterdir()) if p.is_dir()]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
