"""Mock tiny variant 2: full sum plus twice the maximum value."""


def evaluate_instance(instance, seed):
    """Return the sum plus a bonus based on the largest value."""
    values = instance["values"]
    return float(sum(values) + 2 * max(values))
