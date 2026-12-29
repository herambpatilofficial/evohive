"""Invalid evo-rra example: over-allocates block 0 to every user."""


def allocate(instance, seed):
    """Return block 0 for every user (violates exclusivity and demand)."""
    return [[0] for _ in range(instance["n_users"])]
