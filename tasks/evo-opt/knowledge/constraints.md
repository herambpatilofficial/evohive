# Constraints (trusted task pack)

- Return bins as lists of integer item indices. Every index `0 .. len(items)-1` must appear exactly once across all bins.
- The sum of `items[idx]` inside every bin must be `<= capacity`.
- Any duplicate, missing or out-of-range index, or overweight bin, makes the whole candidate infeasible (`correct=false`).
- Determinism is required; if you shuffle, use `random.Random(seed)` or a deterministic key. The evaluator calls `pack(items, capacity)` only (no seed argument).
- Do not mutate the input `items` list in a way that changes the item-to-weight mapping.
