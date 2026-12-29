"""Mock evo-rra variant 3: wide multi-start greedy plus one-user destroy/refill."""

import math
import random


def _greedy(instance, priority, pre_alloc=None, pre_served=None):
    n = instance["n_users"]
    m = instance["n_blocks"]
    gains = instance["gains"]
    demand = instance["demand"]
    neighbors = [set() for _ in range(n)]
    for a, b in instance["conflicts"]:
        neighbors[a].add(b)
        neighbors[b].add(a)
    alloc = [list(x) for x in pre_alloc] if pre_alloc is not None else [[] for _ in range(n)]
    served = set(pre_served or [])
    used = set()
    for u in range(n):
        for b in alloc[u]:
            used.add(b)
    free = set(range(m)) - used
    for u in sorted(range(n), key=lambda x: (-priority[x], x)):
        if alloc[u]:
            continue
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
    """Search 140 seeded priority orders, then try freeing each served user for refill."""
    n = instance["n_users"]
    w = instance["weights"]
    g = instance["gains"]
    d = instance["demand"]
    base = [w[u] * max(g[u]) for u in range(n)]
    best = None
    best_score = -1.0
    for start in range(140):
        if start == 0:
            priority = base
        elif start == 1:
            priority = [w[u] * sum(sorted(g[u], reverse=True)[: d[u]]) for u in range(n)]
        else:
            rng = random.Random(seed * 15485863 + start * 104729 + n)
            jitter = [0.4 + 1.2 * rng.random() for _ in range(n)]
            priority = [base[u] * jitter[u] for u in range(n)]
        cand = _greedy(instance, priority)
        score = _score(instance, cand)
        if score > best_score + 1e-12:
            best, best_score = cand, score
    for u in range(n):
        if not best[u]:
            continue
        trial = [list(x) for x in best]
        trial_served = {x for x in range(n) if trial[x] and x != u}
        trial[u] = []
        trial = _greedy(instance, base, trial, trial_served)
        score = _score(instance, trial)
        if score > best_score + 1e-12:
            best, best_score = trial, score
    return best
