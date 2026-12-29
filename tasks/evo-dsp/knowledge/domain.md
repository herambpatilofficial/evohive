# Domain facts (trusted task pack)

The channel is FIR: past symbols leak into later samples through `channel[1:]`. Scaling the whole received vector by a constant (the seed) cannot undo that interference.

For additive white noise with variance `noise_var`, a matched-filter style estimate for symbol `n` correlates the known channel taps with the received samples around `n`, followed by normalisation by `sum(h^2) + noise_var`. Because the whole block is given, future samples `received[n+k]` are available too.

A causal decision-feedback equaliser estimates symbols left to right: subtract the contribution of already-decided previous symbols, divide by the main tap, then clip to `[-1, 1]`.
