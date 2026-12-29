"""Mock tiny variant 1: full sum plus a count bonus."""


def evaluate_instance(instance, seed):
    """Return the full sum plus one per value."""
    values = instance["values"]
    return float(sum(values) + len(values))
