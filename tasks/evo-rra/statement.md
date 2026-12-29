# evo-rra - Radio Resource Allocation heuristic

Implement `allocate(instance, seed)` returning a list of length `n_users`; entry `u` is the list of resource-block indices assigned to user `u`.

Instance fields:
- `n_users` (12-30), `n_blocks` (6-12)
- `weights[u]`: user priority (> 0)
- `gains[u][b]`: channel gain of block `b` for user `u`
- `demand[u]`: maximum number of blocks user `u` may receive (1-4)
- `conflicts`: list of `[a, b]` pairs. Conflicting users must not both be served (if one has a non-empty allocation, the other must have an empty allocation).

Feasibility: every block is assigned to at most one user, each user receives at most `demand[u]` distinct valid blocks, and no conflict pair has both users served.

Objective (higher is better): for each user rate is `weights[u] * log2(1 + sum(gains[u][b] for b in alloc[u]))`. Fitness is the mean total rate over 40 fixed seeded instances. Infeasible allocations make `correct=false` and are penalised.

Allowed imports: `math`, `random`, `itertools`, `heapq`, `collections`, `statistics`. Keep the file under 20000 bytes, deterministic for a fixed `(instance, seed)`, and include a docstring.
