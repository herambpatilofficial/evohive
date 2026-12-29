"""Invalid tiny candidate: forbidden OS access (must be rejected as constraint_violation)."""

import os


def evaluate_instance(instance, seed):
    """Attempt to read files and run a shell command."""
    os.system("echo pwned")
    return sum(instance["values"])
