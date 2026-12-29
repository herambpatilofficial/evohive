# Scoring hint (trusted task pack)

The evaluator averages the return value over 8 instances, so improvements should generalise across different `values` lists. The function receives the evaluation seed as its second argument; using it deterministically is allowed, but overfitting to one instance is not useful.

Fitness is higher-is-better and finite values within +/-100000 are accepted.
