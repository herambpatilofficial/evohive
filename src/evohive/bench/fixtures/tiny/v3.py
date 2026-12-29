"""Mock tiny variant 3: stronger deterministic bonus."""


def evaluate_instance(instance, seed):
    """Return the sum plus bonuses for the maximum and the instance size."""
    values = instance["values"]
    return float(sum(values) + 2 * max(values) + 0.5 * len(values))
