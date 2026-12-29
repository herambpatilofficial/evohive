"""Mock evo-dsp variant 2: causal decision-feedback equaliser."""


def _clip(v):
    return 1.0 if v > 1.0 else (-1.0 if v < -1.0 else v)


def equalize(received, channel, noise_var, seed):
    """Estimate symbols left to right, subtracting already-decided interference."""
    n = len(received)
    length = len(channel)
    h0 = channel[0] if abs(channel[0]) > 1e-9 else 1e-9
    decisions = []
    for i in range(n):
        pred = 0.0
        for k in range(1, length):
            if i - k >= 0:
                pred += channel[k] * decisions[i - k]
        decisions.append(_clip((received[i] - pred) / h0))
    return decisions
