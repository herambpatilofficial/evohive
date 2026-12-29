"""Seed heuristic for evo-opt: first-fit bin packing in the original item order."""


def pack(items, capacity):
    """Place each item into the first bin with enough remaining capacity."""
    bins = []
    loads = []
    for idx, weight in enumerate(items):
        placed = False
        for b, load in enumerate(loads):
            if load + weight <= capacity:
                bins[b].append(idx)
                loads[b] += weight
                placed = True
                break
        if not placed:
            bins.append([idx])
            loads.append(weight)
    return bins
