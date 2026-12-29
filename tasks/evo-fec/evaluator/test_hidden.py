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


def test_repetition_code_beats_seed():
    code = (
        "def encode(m):\n    out=[]\n    for b in m:\n        out.extend([b,b,b])\n    return out\n"
        "def decode(r, max_iter=8):\n    return [1 if sum(r[i*3:i*3+3]) >= 2 else 0 for i in range(8)]\n"
    )
    res = _run(code)
    assert res["correct"] is True
    assert res["metrics"]["ber"] < 0.05
    broken = _run("def encode(m):\n    return list(m)\ndef decode(r, max_iter=8):\n    return list(r[:8])\n")
    assert broken["correct"] is True and broken["fitness"] < 1.2
