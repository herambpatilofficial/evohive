"""Valid evo-dsp example: block matched filter with clipping."""


def equalize(received, channel, noise_var, seed):
    """Correlate the received block with the known channel taps and clip soft decisions."""
    n = len(received)
    length = len(channel)
    denom = sum(tap * tap for tap in channel) + noise_var
    out = []
    for i in range(n):
        acc = 0.0
        for k in range(length):
            if i + k < n:
                acc += channel[k] * received[i + k]
        estimate = acc / denom
        out.append(1.0 if estimate > 1.0 else (-1.0 if estimate < -1.0 else estimate))
    return out
