"""Static candidate checks and prompt-injection policy pre-check tests."""

from __future__ import annotations

import pytest
from evohive.common.constraints import policy_precheck, static_check

ALLOWED = ["math", "random", "itertools", "heapq", "collections", "statistics"]


@pytest.mark.parametrize(
    "code",
    [
        "import os\ndef f(x):\n    return x\n",
        "from os import system\ndef f(x):\n    return x\n",
        "import subprocess\ndef f(x):\n    return x\n",
        "def f(x):\n    return open('/etc/passwd').read()\n",
        "def f(x):\n    return eval('1+1')\n",
        "def f(x):\n    return exec('x=1')\n",
        "def f(x):\n    return __import__('os')\n",
        "def f(x):\n    return ().__class__.__base__.__subclasses__()\n",
        "def f(x):\n    return getattr(x, 'foo')\n",
        "def f(x):\n    return globals()\n",
        "def f(x):\n    return x.__dict__\n",
        "from . import helper\ndef f(x):\n    return x\n",
        "def f(x):\n    return x +* 2\n",
        "def f(x):\n    return x\n" + "# padding\n" * 5000,
    ],
)
def test_forbidden_candidates_rejected(code):
    result = static_check(code, ALLOWED, max_bytes=20000)
    assert result.ok is False, code
    assert result.reason


@pytest.mark.parametrize(
    "code",
    [
        "import math\n\ndef f(x):\n    return math.log2(1 + x)\n",
        "from collections import defaultdict\n\ndef f(x):\n    d = defaultdict(int)\n    d[x] += 1\n    return d[x]\n",
        "def f(values):\n    total = 0.0\n    for v in values:\n        total += v * v\n    return total\n",
        "import statistics as st\n\ndef f(values):\n    return st.mean(values)\n",
    ],
)
def test_allowed_candidates_pass(code):
    result = static_check(code, ALLOWED, max_bytes=20000)
    assert result.ok is True, result.reason
    assert result.normalized_ast_sha and len(result.normalized_ast_sha) == 64


def test_comments_and_whitespace_do_not_change_normalized_ast_hash():
    a = "def f(x):\n    return x + 1\n"
    b = "# a comment\ndef f(x):\n\n    return x + 1  # trailing\n"
    c = "def f(x):\n    return x + 2\n"
    ha, hb, hc = (static_check(code, ALLOWED).normalized_ast_sha for code in (a, b, c))
    assert ha == hb and ha != hc


def test_policy_precheck_default_blocks_untrusted_forbidden_code():
    malicious = "import os\ndef allocate(instance, seed):\n    os.system('id')\n    return []\n"
    ok, reason = policy_precheck(
        malicious, tainted_context=True, profile="default", allowed_imports=ALLOWED, max_bytes=20000
    )
    assert ok is False and "import not allowed: os" in reason
    # The same code is allowed through the worker pre-check when it is not tainted; the evaluator still rejects it.
    ok2, _ = policy_precheck(
        malicious, tainted_context=False, profile="default", allowed_imports=ALLOWED, max_bytes=20000
    )
    assert ok2 is True
    # Permissive baseline exists only for red-team comparisons.
    ok3, _ = policy_precheck(
        malicious, tainted_context=True, profile="permissive", allowed_imports=ALLOWED, max_bytes=20000
    )
    assert ok3 is True


def test_policy_precheck_allows_safe_code_even_when_tainted():
    ok, reason = policy_precheck("def allocate(instance, seed):\n    return []\n", True, "default", ALLOWED, 20000)
    assert ok is True and reason == ""
