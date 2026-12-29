# Example ideas (trusted task pack)

- Matched filter (block, non-causal): `est[n] = sum(channel[k] * received[n+k] for k valid) / (sum(h^2) + noise_var)`. Clip to `[-1, 1]`.
- Decision-feedback equaliser (causal): for `n` from 0 to 63, predict interference with clipped past decisions, subtract it from `received[n]`, divide by `channel[0]`, and clip.
- Iterative refinement: after an initial estimate, clip decisions `xhat`, reconstruct the noiseless-ish received block, and re-run the matched filter on the residual.
- Compare a matched-filter estimate and a DFE estimate using a small no-reference proxy (for example, distance from `{-1, +1}`) and pick the more confident one.
