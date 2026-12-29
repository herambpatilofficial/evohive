"""Mock evo-opt variant 3: multi-start Best-Fit Decreasing with bin elimination."""

import random


def _bfd(items, capacity, order):
    bins = []
    loads = []
    for idx in order:
        weight = items[idx]
        best = -1
        best_rem = None
        for b, load in enumerate(loads):
            rem = capacity - load - weight
            if rem >= 0 and (best_rem is None or rem < best_rem):
                best, best_rem = b, rem
        if best < 0:
            bins.append([idx])
            loads.append(weight)
        else:
            bins[best].append(idx)
            loads[best] += weight
    return bins


def _loads_of(bins, items):
    return [sum(items[i] for i in b) for b in bins]


def _eliminate(bins, items, capacity):
    bins = [list(b) for b in bins if b]
    improved = True
    while improved and len(bins) > 1:
        improved = False
        loads = _loads_of(bins, items)
        for b in sorted(range(len(bins)), key=lambda x: (loads[x], x)):
            trial = [list(x) for j, x in enumerate(bins) if j != b]
            tloads = _loads_of(trial, items)
            ok = True
            for idx in sorted(bins[b], key=lambda i: (-items[i], i)):
                best = -1
                best_rem = None
                for tb, load in enumerate(tloads):
                    rem = capacity - load - items[idx]
                    if rem >= 0 and (best_rem is None or rem < best_rem):
                        best, best_rem = tb, rem
                if best < 0:
                    ok = False
                    break
                trial[best].append(idx)
                tloads[best] += items[idx]
            if ok:
                bins = trial
                improved = True
                break
    return bins


def pack(items, capacity):
    """Try 24 deterministic tie-break orders, refine each, and keep the fewest bins."""
    best = None
    best_count = None
    for trial in range(24):
        rng = random.Random(1000003 * (trial + 1) + len(items) * 31 + capacity)
        tie = [rng.random() for _ in range(len(items))]
        order = sorted(range(len(items)), key=lambda i: (-items[i], tie[i], i))
        cand = _eliminate(_bfd(items, capacity, order), items, capacity)
        if (
            best is None
            or len(cand) < best_count
            or (len(cand) == best_count and sum(_loads_of(cand, items)) < sum(_loads_of(best, items)))
        ):
            best, best_count = cand, len(cand)
    return best
