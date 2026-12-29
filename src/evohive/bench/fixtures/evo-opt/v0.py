"""Mock evo-opt variant 0: First-Fit Decreasing."""


def pack(items, capacity):
    """Place items largest-first into the first bin that still fits them."""
    bins = []
    loads = []
    for idx in sorted(range(len(items)), key=lambda i: (-items[i], i)):
        weight = items[idx]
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
