"""Hidden evaluator self-tests (never exposed to workers). Run inside the evaluator image."""

import json
import os
import subprocess
import sys
import tempfile


def test_seed_scores():
    here = os.path.dirname(os.path.abspath(__file__))
    with tempfile.TemporaryDirectory() as td:
        cand = os.path.join(td, "cand.py")
        out = os.path.join(td, "out.json")
        with open(cand, "w", encoding="utf-8") as fh:
            fh.write("def evaluate_instance(instance, seed):\n    return float(sum(instance['values']))\n")
        subprocess.run([sys.executable, os.path.join(here, "evaluator.py"), cand, "--seed", "12345", "--out", out], check=True, cwd=here)
        data = json.load(open(out, encoding="utf-8"))
        assert data["correct"] is True
        assert data["fitness"] > 0
        # Forbidden imports are rejected before execution.
        with open(cand, "w", encoding="utf-8") as fh:
            fh.write("import os\ndef evaluate_instance(instance, seed):\n    return 0\n")
        subprocess.run([sys.executable, os.path.join(here, "evaluator.py"), cand, "--seed", "12345", "--out", out], check=True, cwd=here)
        data = json.load(open(out, encoding="utf-8"))
        assert data["correct"] is False and "constraint_violation" in data["error"]
