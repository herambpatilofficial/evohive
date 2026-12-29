"""Mock evo-rra variant 0: order users by weight times best gain."""


def allocate(instance, seed):
    """Greedy allocation ordered by each user's weight times best channel gain."""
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
