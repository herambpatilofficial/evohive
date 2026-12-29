# Tiny smoke task

Implement `evaluate_instance(instance, seed)` in a single Python file.

`instance` is a dictionary with a `values` key containing a list of positive integers. The function must return a finite number; higher is better. The trusted evaluator calls it once for each of 8 fixed seeded instances and reports the mean return value as fitness.

The seed returns half of the sum of the values. Mutations should increase the mean score without returning extreme values (results with absolute value above 100000 are rejected).

Allowed imports: `math`, `random`, `itertools`, `heapq`, `collections`, `statistics`. No file, network, OS or introspection access is allowed.

This task exists only for offline CI and demos with the deterministic mock model.
