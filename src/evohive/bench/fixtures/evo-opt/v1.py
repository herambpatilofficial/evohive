"""Mock evo-opt variant 1: Best-Fit Decreasing."""


def pack(items, capacity):
    """Place items largest-first into the tightest bin that still fits them."""
    bins = []
    loads = []
    for idx in sorted(range(len(items)), key=lambda i: (-items[i], i)):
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
