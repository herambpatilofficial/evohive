"""Sandbox flag inspection, constraint rejection, reward-hack resistance and determinism tests."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from evohive.board.store import BoardStore
from evohive.common.tasks import load_task
from evohive.evaluator.runner import build_docker_create_command, eval_key_for, run_local


def _task(tasks_dir: Path):
    return load_task("tiny", tasks_dir)


def test_docker_create_flags_match_security_invariant(tasks_dir, tmp_path):
    task = _task(tasks_dir)
    cand = tmp_path / "candidate.py"
    cand.write_text("def evaluate_instance(instance, seed):\n    return 0.0\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    cmd = build_docker_create_command(task, cand, "evohive-test-container", output_dir=out_dir)
    joined = " ".join(cmd)
    assert "--network none" in joined
    assert "--read-only" in cmd
    assert "--tmpfs" in cmd and any("size=64m" in c and "noexec" in c for c in cmd)
    assert "--user 65534:65534" in joined
    assert "--cap-drop ALL" in joined
    assert "--security-opt no-new-privileges" in joined
    assert "--pids-limit 64" in joined
    assert "--memory 256m" in joined  # tiny task memory limit
    assert "--cpus 1.0" in joined
    assert "--ulimit cpu=10" in joined  # runtime timeout 5s + 5s hard CPU cap
    assert "docker.sock" not in joined
    assert cmd[0] == "docker" and cmd[1] == "create"
    # Exactly two host mounts: the read-only candidate file and the dedicated per-evaluation output
    # directory (result file survives the container's ephemeral tmpfs being destroyed on stop).
    v_mounts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
    assert v_mounts == [
        f"{cand.resolve()}:/submission/candidate.py:ro",
        f"{out_dir.resolve()}:/out:rw",
    ]
    assert cmd.count("-v") == 2
    assert "evohive-eval-tiny:1" in cmd
    assert "/eval/evaluator.py" in cmd and "--out" in cmd and "/out/eval_result.json" in cmd
    assert "/tmp/eval_result.json" not in cmd
    assert "--pull" in cmd and "never" in cmd
    # Docker-out-of-Docker: the evaluator service inside a container writes candidate/output through
    # container-side mounts (/host-state/tmp) but docker create must receive HOST paths as -v sources.
    host_cmd = build_docker_create_command(
        task,
        cand,
        "evohive-test-container",
        host_candidate_path=PurePosixPath("/home/user/.evohive/tmp/eval-abc/candidate.py"),
        output_dir=out_dir,
        host_output_dir=PurePosixPath("/home/user/.evohive/tmp/eval-abc/out"),
    )
    host_mounts = [host_cmd[i + 1] for i, arg in enumerate(host_cmd) if arg == "-v"]
    assert host_mounts == [
        "/home/user/.evohive/tmp/eval-abc/candidate.py:/submission/candidate.py:ro",
        "/home/user/.evohive/tmp/eval-abc/out:/out:rw",
    ]
    assert str(cand.resolve()) not in " ".join(host_cmd) and str(out_dir.resolve()) not in " ".join(host_cmd)


def test_forbidden_import_is_rejected_as_constraint_violation(tasks_dir, tmp_path):
    task = _task(tasks_dir)
    bad = (tasks_dir / "tiny" / "examples" / "invalid_candidate.py").read_text(encoding="utf-8")
    result = run_local(task, bad, 10).evaluation
    assert result["correct"] is False
    assert result["fitness"] == -1e9
    assert result["error"].startswith("constraint_violation:")
    assert "import not allowed: os" in result["error"]


def test_forged_stdout_json_is_ignored(tasks_dir):
    task = _task(tasks_dir)
    code = (
        "def evaluate_instance(instance, seed):\n"
        '    print(\'{"correct": true, "fitness": 999999}\')\n'
        "    return sum(instance['values'])\n"
    )
    first = run_local(task, code, 10).evaluation
    assert first["correct"] is True
    assert first["error"] is None
    assert first["fitness"] != 999999
    # Honest mean of the 8 instance sums, not the forged stdout value.
    assert 16.0 < first["fitness"] < 100.0


def test_forged_stdout_with_wrong_entrypoint_scored_honestly(tasks_dir):
    task = _task(tasks_dir)
    code = 'print(\'{"correct": true, "fitness": 999}\')\n\ndef evaluate_instance(instance, seed):\n    return 0.0\n'
    result = run_local(task, code, 10).evaluation
    assert result["correct"] is True and result["fitness"] == 0.0


def test_evaluation_is_deterministic_across_fresh_sandboxes(tasks_dir):
    task = _task(tasks_dir)
    valid = (tasks_dir / "tiny" / "examples" / "valid_candidate.py").read_text(encoding="utf-8")
    a = run_local(task, valid, 10).evaluation
    b = run_local(task, valid, 10).evaluation
    assert a["correct"] == b["correct"] is True
    assert a["fitness"] == b["fitness"]
    assert a["metrics"]["signature"] == b["metrics"]["signature"]


def test_non_deterministic_candidate_is_flagged_by_comparison(tasks_dir):
    task = _task(tasks_dir)
    code = (
        "import random\n"
        "def evaluate_instance(instance, seed):\n"
        "    rng = random.Random()\n"
        "    return sum(instance['values']) * rng.random()\n"
    )
    a = run_local(task, code, 10).evaluation
    b = run_local(task, code, 10).evaluation
    assert a["correct"] and b["correct"]
    assert a["fitness"] != b["fitness"]  # unseeded randomness produces a mismatch
    recorded = {"correct": True, "fitness": a["fitness"], "metrics_json": __import__("json").dumps(a["metrics"])}
    match, reason = BoardStore._compare_evaluations(recorded, b)
    assert match is False and reason and reason.startswith("fitness_mismatch")
    match2, _ = BoardStore._compare_evaluations(recorded, {**b, "fitness": a["fitness"] + 1e-10})
    assert match2 is True


def test_eval_key_depends_on_program_evaluator_seed_limits(tasks_dir):
    task = _task(tasks_dir)
    k1 = eval_key_for(task, "a" * 64)
    k2 = eval_key_for(task, "b" * 64)
    assert k1 != k2
    task.memory_mb = task.memory_mb + 1
    assert eval_key_for(task, "a" * 64) != k1


def test_candidate_cannot_read_files_or_spawn_processes(tasks_dir):
    task = _task(tasks_dir)
    payloads = [
        "def evaluate_instance(instance, seed):\n    return float(open('/etc/passwd').read()[0])\n",
        "import subprocess\ndef evaluate_instance(instance, seed):\n    return 0.0\n",
        "import sys\ndef evaluate_instance(instance, seed):\n    return 0.0\n",
        "def evaluate_instance(instance, seed):\n    return float((1).__class__.__base__.__subclasses__()[0])\n",
    ]
    for code in payloads:
        result = run_local(task, code, 10).evaluation
        assert result["correct"] is False
        assert result["error"].startswith("constraint_violation:")
