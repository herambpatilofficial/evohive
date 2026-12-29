"""Valid evo-rra example: marginal-gain ordered greedy allocation."""


def allocate(instance, seed):
    """Serve non-conflicting users in decreasing weight-times-best-gain order."""
    n = instance["n_users"]
    m = instance["n_blocks"]
    weights = instance["weights"]
    gains = instance["gains"]
    demand = instance["demand"]
    neighbors = [set() for _ in range(n)]
    for a, b in instance["conflicts"]:
        neighbors[a].add(b)
        neighbors[b].add(a)
    free = set(range(m))
    alloc = [[] for _ in range(n)]
    served = set()
    order = sorted(range(n), key=lambda u: (-(weights[u] * max(gains[u])), u))
    for u in order:
        if any(v in served for v in neighbors[u]):
            continue
        k = min(demand[u], len(free))
        blocks = sorted(free, key=lambda b: (-gains[u][b], b))[:k]
        alloc[u] = blocks
        free -= set(blocks)
        served.add(u)
    return alloc
