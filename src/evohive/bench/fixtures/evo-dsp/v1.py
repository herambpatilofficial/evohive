"""Mock evo-dsp variant 1: matched filter followed by decision-directed refinement."""


def _matched(received, channel, noise_var):
    n = len(received)
    length = len(channel)
    denom = sum(tap * tap for tap in channel) + noise_var
    out = []
    for i in range(n):
        acc = 0.0
        for k in range(length):
            if i + k < n:
                acc += channel[k] * received[i + k]
        out.append(acc / denom)
    return out


def _clip(v):
    return 1.0 if v > 1.0 else (-1.0 if v < -1.0 else v)


def equalize(received, channel, noise_var, seed):
    """Refine the matched-filter estimate twice using clipped soft decisions."""
    est = _matched(received, channel, noise_var)
    n = len(received)
    length = len(channel)
    denom = sum(tap * tap for tap in channel) + noise_var
    for _ in range(2):
        xhat = [_clip(v) for v in est]
        residual = list(received)
        for i in range(n):
            for k in range(1, length):
                if i - k >= 0:
                    residual[i] -= channel[k] * xhat[i - k]
        new_est = []
        for i in range(n):
            acc = 0.0
            for k in range(length):
                if i + k < n:
                    acc += channel[k] * residual[i + k]
            new_est.append(_clip(acc / denom))
        est = new_est
    return [_clip(v) for v in est]
