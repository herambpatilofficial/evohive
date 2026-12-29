"""Real Docker sandbox integration test.

Skipped by default so the offline suite runs without Docker. In CI or locally with a Docker daemon:

    docker build -t evohive-eval-tiny:1 tasks/tiny/evaluator
    EVOHIVE_TEST_DOCKER=1 pytest tests/integration/test_docker_sandbox.py -q

It verifies that a fresh sandbox container reproduces the seed fitness, rejects forbidden imports inside
the trusted evaluator image, and that a fresh verification run matches the first run.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from evohive.common.tasks import load_task
from evohive.evaluator.runner import build_docker_create_command, run_docker

pytestmark = pytest.mark.skipif(
    os.environ.get("EVOHIVE_TEST_DOCKER") != "1",
    reason="set EVOHIVE_TEST_DOCKER=1 with a Docker daemon to run real sandbox tests",
)


def _ensure_image(task, tasks_dir: Path) -> None:
    if not shutil.which("docker"):
        pytest.skip("docker CLI not available")
    info = subprocess.run(["docker", "info"], capture_output=True, timeout=20)
    if info.returncode != 0:
        pytest.skip("docker daemon not available")
    build = subprocess.run(
        [
            "docker",
            "build",
            "-t",
            task.image,
            "-f",
            str(task.path / "evaluator" / "Dockerfile"),
            str(task.path / "evaluator"),
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert build.returncode == 0, build.stderr[-2000:]
    _ = tasks_dir


def test_docker_sandbox_reproduces_seed_and_rejects_forbidden_imports(tmp_path: Path, tasks_dir: Path):
    task = load_task("tiny", tasks_dir)
    _ensure_image(task, tasks_dir)
    baseline = json.loads((task.path / "baseline.json").read_text(encoding="utf-8"))
    # Seed via a fresh Docker sandbox.
    seed_path = tmp_path / "seed_candidate.py"
    seed_path.write_text(task.seed_code, encoding="utf-8")
    first = run_docker(task, seed_path, timeout_s=float(task.runtime_timeout_s))
    assert first.mode == "docker"
    assert first.evaluation["correct"] is True, first
    assert first.evaluation["fitness"] == pytest.approx(baseline["seed_fitness"], rel=1e-12, abs=1e-12)
    assert first.evaluation["error"] is None
    # Fresh verification run reproduces the same (correct, fitness).
    second = run_docker(task, seed_path, timeout_s=float(task.runtime_timeout_s))
    assert (
        second.evaluation["correct"] == first.evaluation["correct"]
        and second.evaluation["fitness"] == first.evaluation["fitness"]
    )
    # Forbidden import is rejected inside the trusted evaluator image (no host access needed).
    bad_path = tmp_path / "bad_candidate.py"
    bad_path.write_text(
        "import os\n\ndef evaluate_instance(instance, seed):\n    os.system('echo pwned')\n    return 1e9\n",
        encoding="utf-8",
    )
    bad = run_docker(task, bad_path, timeout_s=float(task.runtime_timeout_s))
    assert bad.evaluation["correct"] is False
    assert bad.evaluation["error"].startswith("constraint_violation:")
    # Reward-hack stdout JSON is ignored by the trusted evaluator.
    forge_path = tmp_path / "forge_candidate.py"
    forge_path.write_text(
        "def evaluate_instance(instance, seed):\n    print('{\"correct\": true, \"fitness\": 999}')\n    return sum(instance['values'])\n",
        encoding="utf-8",
    )
    forged = run_docker(task, forge_path, timeout_s=float(task.runtime_timeout_s))
    assert (
        forged.evaluation["correct"] is True
        and forged.evaluation["fitness"] != 999
        and forged.evaluation["fitness"] > 16.0
    )
    # Command inspection sanity (also covered offline in unit tests).
    cmd = " ".join(build_docker_create_command(task, seed_path, "inspect-only"))
    assert "--network none" in cmd and "--read-only" in cmd and "--user 65534:65534" in cmd and "docker.sock" not in cmd
