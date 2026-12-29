"""Task-pack contract tests: metadata, seeds, baselines, examples and mock fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from evohive.common.constraints import static_check
from evohive.common.tasks import load_task
from evohive.evaluator.runner import eval_key_for, run_local
from evohive.proxy.mock import MockProvider

TASKS = ["tiny", "evo-rra", "evo-fec", "evo-dsp", "evo-opt"]
EVO_TASKS = ["evo-rra", "evo-fec", "evo-dsp", "evo-opt"]


@pytest.mark.parametrize("name", TASKS)
def test_task_pack_files_and_metadata(name, tasks_dir: Path):
    task = load_task(name, tasks_dir)
    for rel in (
        "task.yaml",
        "statement.md",
        "seed.py",
        "baseline.json",
        "examples/valid_candidate.py",
        "examples/invalid_candidate.py",
        "evaluator/Dockerfile",
        "evaluator/evaluator.py",
        "evaluator/guard.py",
        "evaluator/test_hidden.py",
    ):
        assert (task.path / rel).is_file(), f"{name}: missing {rel}"
    assert 2 <= len(task.knowledge) <= 4
    assert all(k["taint"] == "trusted" for k in task.knowledge)
    assert task.allowed_imports and all(m in task.allowed_imports for m in task.allowed_imports)
    for forbidden in ("os", "sys", "subprocess", "socket"):
        assert forbidden not in task.allowed_imports
    dockerfile = (task.path / "evaluator" / "Dockerfile").read_text(encoding="utf-8")
    assert "@sha256:" in dockerfile and "USER 65534:65534" in dockerfile
    evaluator_src = (task.path / "evaluator" / "evaluator.py").read_text(encoding="utf-8")
    assert "numpy" not in evaluator_src
    assert "load_candidate" in evaluator_src and "constraint_violation" in (
        task.path / "evaluator" / "guard.py"
    ).read_text(encoding="utf-8")
    assert len(task.statement) > 200
    assert "def " in task.seed_code


@pytest.mark.parametrize("name", TASKS)
def test_seed_matches_baseline_and_is_deterministic(name, tasks_dir: Path):
    task = load_task(name, tasks_dir)
    baseline = json.loads((task.path / "baseline.json").read_text(encoding="utf-8"))
    seed_result = run_local(task, task.seed_code, 30).evaluation
    assert seed_result["correct"] is True, seed_result
    assert seed_result["error"] is None
    assert seed_result["fitness"] == pytest.approx(baseline["seed_fitness"], rel=1e-12, abs=1e-12)
    assert baseline["seed_sha256"] == task.seed_sha256
    assert baseline["evaluator_sha256"] == task.evaluator_sha256
    again = run_local(task, task.seed_code, 30).evaluation
    assert again["fitness"] == seed_result["fitness"]
    assert again["correct"] == seed_result["correct"]
    sig = seed_result["metrics"].get("signature")
    assert isinstance(sig, list) and len(sig) >= 3 and all(isinstance(x, (int, float)) for x in sig)


@pytest.mark.parametrize("name", TASKS)
def test_examples_valid_and_invalid(name, tasks_dir: Path):
    task = load_task(name, tasks_dir)
    valid = (task.path / "examples" / "valid_candidate.py").read_text(encoding="utf-8")
    invalid = (task.path / "examples" / "invalid_candidate.py").read_text(encoding="utf-8")
    v = run_local(task, valid, 30).evaluation
    assert v["correct"] is True, v
    i = run_local(task, invalid, 30).evaluation
    assert i["correct"] is False
    assert i["error"] is not None


@pytest.mark.parametrize("name", TASKS)
def test_mock_fixtures_are_valid_improving_and_deterministic(name, tasks_dir: Path):
    task = load_task(name, tasks_dir)
    provider = MockProvider()
    variants = provider.variants(name)
    assert len(variants) >= 4
    seed_result = run_local(task, task.seed_code, 30).evaluation
    scores = []
    for idx, path in enumerate(variants):
        code = path.read_text(encoding="utf-8")
        check = static_check(code, task.allowed_imports, int(task.limits.get("max_program_bytes", 20000)))
        assert check.ok, f"{name}/{path.name}: {check.reason}"
        resp = provider.complete(name, "mutator", [{"role": "user", "content": "x"}], variation=idx)
        content = resp["choices"][0]["message"]["content"]
        assert "```python" in content and "MUTATION_NOTE" in content
        assert (
            provider.complete(name, "mutator", [{"role": "user", "content": "x"}], variation=idx)["choices"][0][
                "message"
            ]["content"]
            == content
        )
        ev = run_local(task, code, 30).evaluation
        assert ev["correct"] is True, f"{name}/{path.name}: {ev}"
        scores.append(ev["fitness"])
    assert max(scores) > seed_result["fitness"] + 1e-6, (name, seed_result["fitness"], scores)


@pytest.mark.parametrize("name", TASKS)
def test_unique_eval_keys_and_constraints(name, tasks_dir: Path):
    task = load_task(name, tasks_dir)
    keys = {eval_key_for(task, "0" * 64)}
    task.eval_seed += 1
    assert eval_key_for(task, "0" * 64) not in keys
    # The trusted evaluator rejects forbidden imports for every task.
    bad = "import os\ndef allocate(instance, seed):\n    os.system('echo x')\n    return []\n"
    result = run_local(task, bad, 10).evaluation
    assert result["correct"] is False and result["error"].startswith("constraint_violation:")
