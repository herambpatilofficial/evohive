#!/usr/bin/env python3
"""Build-time helper: copy ONLY task.yaml + evaluator/ folders into the evaluator service image.

No seed, statement, knowledge, examples, baseline or worker code is included.

Usage: prepare_evaluator_tasks.py <source_tasks_dir> <dest_tasks_dir>
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for task_dir in sorted(p for p in src.iterdir() if p.is_dir() and (p / "task.yaml").is_file()):
        ev = task_dir / "evaluator"
        if ev.is_dir():
            target_root = dst / task_dir.name
            target_root.mkdir(parents=True, exist_ok=True)
            shutil.copy2(task_dir / "task.yaml", target_root / "task.yaml")
            target = target_root / "evaluator"
            shutil.copytree(ev, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            print(f"copied task.yaml + evaluator for {task_dir.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
