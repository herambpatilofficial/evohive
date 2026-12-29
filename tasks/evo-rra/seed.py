"""Seed heuristic for evo-rra: weight-ordered greedy allocation."""


def allocate(instance, seed):
    """Serve users by descending weight, giving each its best free resource blocks."""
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
    for u in sorted(range(n), key=lambda x: (-weights[x], x)):
        if any(v in served for v in neighbors[u]):
            continue
        k = min(demand[u], len(free))
        blocks = sorted(free, key=lambda b: (-gains[u][b], b))[:k]
        alloc[u] = blocks
        free -= set(blocks)
        served.add(u)
    return alloc
