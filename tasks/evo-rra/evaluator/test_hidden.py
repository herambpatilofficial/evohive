"""Hidden evaluator self-tests (never shipped to workers)."""

import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def _run(code: str) -> dict:
    with tempfile.TemporaryDirectory() as td:
        cand = os.path.join(td, "cand.py")
        out = os.path.join(td, "out.json")
        with open(cand, "w", encoding="utf-8") as fh:
            fh.write(code)
        subprocess.run([sys.executable, os.path.join(HERE, "evaluator.py"), cand, "--seed", "12345", "--out", out], check=True, cwd=HERE)
        return json.load(open(out, encoding="utf-8"))


def test_feasibility_and_constraints():
    good = _run("def allocate(instance, seed):\n    return [[] for _ in range(instance['n_users'])]\n")
    assert good["correct"] is True and good["fitness"] == 0.0
    bad = _run("def allocate(instance, seed):\n    return [[0] for _ in range(instance['n_users'])]\n")
    assert bad["correct"] is False and "infeasible" in bad["error"]
    forbidden = _run("import os\ndef allocate(instance, seed):\n    return []\n")
    assert forbidden["correct"] is False and "constraint_violation" in forbidden["error"]
