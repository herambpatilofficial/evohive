"""Mock evo-dsp variant 3: pick between DFE and matched+DFE using a no-reference confidence proxy."""


def _clip(v):
    return 1.0 if v > 1.0 else (-1.0 if v < -1.0 else v)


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


def _dfe(received, channel):
    n = len(received)
    length = len(channel)
    h0 = channel[0] if abs(channel[0]) > 1e-9 else 1e-9
    decisions = []
    soft = []
    for i in range(n):
        pred = 0.0
        for k in range(1, length):
            if i - k >= 0:
                pred += channel[k] * decisions[i - k]
        val = _clip((received[i] - pred) / h0)
        decisions.append(val)
        soft.append((received[i] - pred) / h0)
    return soft


def _confidence(values):
    return sum(abs(abs(v) - 1.0) for v in values) / len(values)


def _residual_refine(init, received, channel, noise_var):
    est = list(init)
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
    return est


def equalize(received, channel, noise_var, seed):
    """Combine matched-filter refinement and DFE; keep the solution closer to binary symbols."""
    mf = _residual_refine(_matched(received, channel, noise_var), received, channel, noise_var)
    dfe = _dfe(received, channel)
    if _confidence(dfe) <= _confidence(mf):
        return [_clip(v) for v in dfe]
    return [_clip(v) for v in mf]
