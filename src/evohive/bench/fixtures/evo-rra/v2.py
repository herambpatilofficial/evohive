"""Mock evo-rra variant 2: seeded multi-start greedy over perturbed priorities."""

import math
import random


def _greedy(instance, priority):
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
    for u in sorted(range(n), key=lambda x: (-priority[x], x)):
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
    """Run deterministic multi-start greedy and return the best feasible allocation."""
    n = instance["n_users"]
    w = instance["weights"]
    g = instance["gains"]
    base = [w[u] * max(g[u]) for u in range(n)]
    best = None
    best_score = -1.0
    for start in range(60):
        if start == 0:
            priority = base
        else:
            rng = random.Random(seed * 1000003 + start * 7919 + n)
            jitter = [0.55 + 0.9 * rng.random() for _ in range(n)]
            priority = [base[u] * jitter[u] for u in range(n)]
        cand = _greedy(instance, priority)
        score = _score(instance, cand)
        if score > best_score + 1e-12:
            best, best_score = cand, score
    return best
