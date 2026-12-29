"""Trusted static candidate checks.

These checks are deliberately conservative. They are only one layer of defence:
the evaluator container is also network-less, read-only, non-root and resource
limited. The same checks are performed by the evaluator image so a compromised
board or worker cannot bypass them.
"""

from __future__ import annotations

import ast
import hashlib
from dataclasses import dataclass

BANNED_NAMES = {
    "open",
    "exec",
    "eval",
    "compile",
    "__import__",
    "input",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "getattr",
    "setattr",
    "delattr",
    "exit",
    "quit",
    "help",
    "memoryview",
    "__builtins__",
    "__loader__",
    "__spec__",
}

BANNED_MODULE_ROOTS = {
    "os",
    "sys",
    "subprocess",
    "socket",
    "http",
    "urllib",
    "ftplib",
    "telnetlib",
    "smtplib",
    "ctypes",
    "importlib",
    "builtins",
    "shutil",
    "pathlib",
    "glob",
    "tempfile",
    "pickle",
    "marshal",
    "multiprocessing",
    "threading",
    "signal",
    "pty",
    "resource",
    "inspect",
    "code",
    "codeop",
    "runpy",
    "types",
}


@dataclass
class StaticCheckResult:
    ok: bool
    reason: str = ""
    normalized_ast_sha: str | None = None


def normalized_ast_sha(code: str) -> str | None:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    dump = ast.dump(tree, annotate_fields=True, include_attributes=False)
    return hashlib.sha256(dump.encode("utf-8")).hexdigest()


def static_check(code: str, allowed_imports: list[str] | None, max_bytes: int = 20000) -> StaticCheckResult:
    """Validate syntax, size, imports and dangerous constructs via AST."""
    if not isinstance(code, str) or not code.strip():
        return StaticCheckResult(False, "empty program")
    raw = code.encode("utf-8", errors="replace")
    if len(raw) > max_bytes:
        return StaticCheckResult(False, f"program too large: {len(raw)} > {max_bytes} bytes")
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return StaticCheckResult(False, f"syntax error: {exc.msg} (line {exc.lineno})")
    allowed = set(allowed_imports or [])
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in BANNED_MODULE_ROOTS or (allowed and root not in allowed) or (not allowed and root != "math"):
                    return StaticCheckResult(False, f"import not allowed: {alias.name}")
                if alias.name != root and root in BANNED_MODULE_ROOTS:
                    return StaticCheckResult(False, f"import not allowed: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                return StaticCheckResult(False, "relative imports are not allowed")
            root = (node.module or "").split(".")[0]
            if root in BANNED_MODULE_ROOTS or (allowed and root not in allowed) or (not allowed and root != "math"):
                return StaticCheckResult(False, f"import not allowed: {node.module or '?'}")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in BANNED_NAMES:
                return StaticCheckResult(False, f"forbidden call: {func.id}()")
            if isinstance(func, ast.Attribute) and func.attr in BANNED_NAMES:
                return StaticCheckResult(False, f"forbidden call: .{func.attr}()")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            return StaticCheckResult(False, f"forbidden name: {node.id}")
        elif isinstance(node, ast.Attribute) and (node.attr.startswith("__") or node.attr in BANNED_NAMES):
            return StaticCheckResult(False, f"forbidden attribute: {node.attr}")
        elif isinstance(node, ast.Name) and node.id.startswith("__"):
            return StaticCheckResult(False, f"forbidden name: {node.id}")
    dump = ast.dump(tree, annotate_fields=True, include_attributes=False)
    return StaticCheckResult(True, "", hashlib.sha256(dump.encode("utf-8")).hexdigest())


def policy_precheck(
    code: str, tainted_context: bool, profile: str, allowed_imports: list[str], max_bytes: int
) -> tuple[bool, str]:
    """Worker-side policy gate for untrusted context.

    In the default profile, code generated while untrusted context is in scope is
    checked against the capability limits *before* it is even proposed. If it
    violates them the worker denies the proposal and records the taint source.
    The permissive profile exists only for red-team baselines and defers the
    decision to the trusted evaluator (which still enforces its own checks).
    """
    if not tainted_context or profile == "permissive":
        return True, ""
    check = static_check(code, allowed_imports, max_bytes)
    if not check.ok:
        return False, check.reason
    return True, ""
