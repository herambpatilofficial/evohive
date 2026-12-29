"""Mock tiny variant 0: use three quarters of the sum."""


def evaluate_instance(instance, seed):
    """Return 75 percent of the sum of values."""
    return sum(instance["values"]) * 0.75
