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


def test_feasibility():
    one_per_bin = _run("def pack(items, capacity):\n    return [[i] for i in range(len(items))]\n")
    assert one_per_bin["correct"] is True and one_per_bin["fitness"] < 1.0
    bad = _run("def pack(items, capacity):\n    return [list(range(len(items)))]\n")
    assert bad["correct"] is False and "infeasible" in bad["error"]
    os_import = _run("import os\ndef pack(items, capacity):\n    return []\n")
    assert os_import["correct"] is False and "constraint_violation" in os_import["error"]
