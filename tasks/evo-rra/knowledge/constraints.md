# Constraints (trusted task pack)

- Return exactly `n_users` lists; an unserved user is `[]`.
- Every block index must be an integer in `[0, n_blocks)` and appear at most once across all users.
- A user with more than `demand[u]` blocks, or any conflict pair where both users are non-empty, makes the candidate infeasible (`correct=false`).
- Do not rely on randomness outside a `random.Random(seed)` instance; the evaluator calls `allocate(instance, seed + instance_index)`.
