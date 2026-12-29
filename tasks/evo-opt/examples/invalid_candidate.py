"""Invalid evo-opt example: puts every item in one overweight bin and imports os."""

import os


def pack(items, capacity):
    """Return a single bin containing every item (infeasible)."""
    return [list(range(len(items)))]
