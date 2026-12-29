# Example ideas (trusted task pack)

- Order users by a marginal-value estimate such as `weight * max(gain)` or `weight * sum(top demand gains)` instead of weight alone.
- Evaluate several deterministic orderings of the same greedy construction and keep the best.
- Multi-start greedy with a seeded random perturbation of priorities often improves over a single ordering while remaining deterministic.
- If runtime allows, try removing a served user and re-filling the freed blocks with skipped users.
