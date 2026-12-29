"""Seed candidate for the tiny smoke task."""


def evaluate_instance(instance, seed):
    """Return half of the sum of the instance values (baseline)."""
    return sum(instance["values"]) / 2.0
