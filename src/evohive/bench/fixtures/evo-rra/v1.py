"""Mock evo-rra variant 1: try several deterministic orderings and keep the best."""

import math


def _greedy(instance, order):
    n = instance["n_users"]
    m = instance["n_blocks"]
    gains = instance["gains"]
    demand = instance["demand"]
    neighbors = [set() for _ in range(n)]
    for a, b in instance["conflicts"]:
        neighbors[a].add(b)
        neighbors[b].add(a)
    free = set(range(m))
    alloc = [[] for _ in range(n)]
    served = set()
    for u in order:
        if any(v in served for v in neighbors[u]):
            continue
        k = min(demand[u], len(free))
        blocks = sorted(free, key=lambda b: (-gains[u][b], b))[:k]
        alloc[u] = blocks
        free -= set(blocks)
        served.add(u)
    return alloc


def _score(instance, alloc):
    total = 0.0
    for u, blocks in enumerate(alloc):
        gain = sum(instance["gains"][u][b] for b in blocks)
        total += instance["weights"][u] * math.log2(1.0 + gain)
    return total


def allocate(instance, seed):
    """Evaluate weight, best-gain, demand and top-gain orderings; return the best."""
    n = instance["n_users"]
    w = instance["weights"]
    g = instance["gains"]
    d = instance["demand"]
    orders = [
        sorted(range(n), key=lambda u: (-w[u], u)),
        sorted(range(n), key=lambda u: (-(w[u] * max(g[u])), u)),
        sorted(range(n), key=lambda u: (-(w[u] * sum(sorted(g[u], reverse=True)[: d[u]])), u)),
        sorted(range(n), key=lambda u: (-d[u], -w[u], u)),
        sorted(range(n), key=lambda u: (-(w[u] * max(g[u]) / d[u]), u)),
    ]
    best = None
    best_score = -1.0
    for order in orders:
        cand = _greedy(instance, order)
        score = _score(instance, cand)
        if score > best_score + 1e-12:
            best, best_score = cand, score
    return best
