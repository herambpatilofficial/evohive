# evo-dsp - Channel equaliser heuristic

Implement `equalize(received, channel, noise_var, seed)` for a block of 64 binary symbols (`+1` / `-1`) transmitted through a known multipath channel.

For symbol index `n`, the received sample is
`received[n] = sum(channel[k] * x[n-k] for k in range(len(channel)) if n-k >= 0) + noise`
where noise has variance `noise_var` (0.04) and `channel` is a short FIR impulse response (3 to 5 taps). The full received block is available, so non-causal block equalisation is allowed.

Return a list of 64 finite numbers estimating `x[0..63]` (higher amplitude is fine; the evaluator measures squared error against the true `+1/-1` symbols, so clipping to `[-1, 1]` is often useful).

Fitness (higher is better) is `-MSE`, averaged over 4 fixed channels x 8 fixed seeded trials. The seed only divides by the sum of absolute taps and leaves severe inter-symbol interference.

Allowed imports: `math`, `random`, `itertools`, `heapq`, `collections`, `statistics`. Keep the program deterministic, under 20000 bytes, and fast (well under 2 seconds).
