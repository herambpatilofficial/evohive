"""Valid tiny candidate."""


def evaluate_instance(instance, seed):
    """Return the sum of values plus a small bonus for the largest value."""
    values = instance["values"]
    return float(sum(values) + max(values))
