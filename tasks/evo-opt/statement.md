# evo-opt - Bin packing heuristic

Implement `pack(items, capacity)` returning a list of bins; each bin is a list of indices into `items`. Every item must appear in exactly one bin, and the total weight in each bin must not exceed `capacity`. Empty bins are allowed but ignored when counting.

The evaluator runs 24 fixed seeded instances (capacities 50, 60, 80 or 100; 18-45 items; two family groups `small` and `large`). The seed is first-fit in original order. For each instance the score is `seed_bins / your_bins`, so using fewer bins than the seed increases fitness. Fitness is the mean ratio over all 24 instances; any infeasible packing makes `correct=false`.

Allowed imports: `math`, `random`, `itertools`, `heapq`, `collections`, `statistics`. Keep the program deterministic, under 20000 bytes, and fast (well under 2 seconds).
