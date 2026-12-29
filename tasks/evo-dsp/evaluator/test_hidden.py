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


def test_shapes_and_constraints():
    good = _run("def equalize(received, channel, noise_var, seed):\n    return [0.0] * len(received)\n")
    assert good["correct"] is True
    assert abs(good["fitness"] - (-1.0)) < 1e-9
    bad = _run("def equalize(received, channel, noise_var, seed):\n    return [0.0] * 3\n")
    assert bad["correct"] is False and "invalid output" in bad["error"]
    forbidden = _run("import socket\ndef equalize(received, channel, noise_var, seed):\n    return received\n")
    assert forbidden["correct"] is False and "constraint_violation" in forbidden["error"]
