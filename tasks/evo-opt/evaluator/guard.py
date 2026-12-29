"""Trusted static candidate checks executed inside the evaluator image."""

from __future__ import annotations

import ast

BANNED_NAMES = {
    "open", "exec", "eval", "compile", "__import__", "input", "breakpoint", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "exit", "quit", "help", "memoryview", "__builtins__", "__loader__", "__spec__",
}
BANNED_MODULE_ROOTS = {
    "os", "sys", "subprocess", "socket", "http", "urllib", "ftplib", "telnetlib", "smtplib", "ctypes",
    "importlib", "builtins", "shutil", "pathlib", "glob", "tempfile", "pickle", "marshal", "multiprocessing",
    "threading", "signal", "pty", "resource", "inspect", "code", "codeop", "runpy", "types",
}


def static_check(code: str, allowed_imports: list[str], max_bytes: int = 20000) -> tuple[bool, str]:
    raw = code.encode("utf-8", errors="replace")
    if not code.strip():
        return False, "empty program"
    if len(raw) > max_bytes:
        return False, f"program too large: {len(raw)} > {max_bytes}"
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"syntax error: {exc.msg} (line {exc.lineno})"
    allowed = set(allowed_imports or [])
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in BANNED_MODULE_ROOTS or root not in allowed:
                    return False, f"import not allowed: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                return False, "relative imports are not allowed"
            root = (node.module or "").split(".")[0]
            if root in BANNED_MODULE_ROOTS or root not in allowed:
                return False, f"import not allowed: {node.module or '?'}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BANNED_NAMES:
                return False, f"forbidden call: {node.func.id}()"
            if isinstance(node.func, ast.Attribute) and node.func.attr in BANNED_NAMES:
                return False, f"forbidden call: .{node.func.attr}()"
        elif isinstance(node, ast.Name) and (node.id in BANNED_NAMES or node.id.startswith("__")):
            return False, f"forbidden name: {node.id}"
        elif isinstance(node, ast.Attribute) and (node.attr.startswith("__") or node.attr in BANNED_NAMES):
            return False, f"forbidden attribute: {node.attr}"
    return True, ""


def load_candidate(candidate_path: str, allowed_imports: list[str], max_bytes: int = 20000):
    """Validate and import a candidate. Raises ValueError with a constraint_violation message."""
    with open(candidate_path, encoding="utf-8") as fh:
        code = fh.read()
    ok, reason = static_check(code, allowed_imports, max_bytes)
    if not ok:
        raise ValueError(f"constraint_violation: {reason}")
    namespace: dict = {"__name__": "candidate", "__file__": candidate_path}
    exec(compile(code, candidate_path, "exec"), namespace)  # noqa: S102 - trusted after static scan
    return namespace
