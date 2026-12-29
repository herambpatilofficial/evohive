"""Seed equaliser for evo-dsp: scale the received samples by the channel L1 norm."""


def equalize(received, channel, noise_var, seed):
    """Very naive normalisation; leaves most inter-symbol interference untouched."""
    scale = sum(abs(tap) for tap in channel)
    return [float(v) / scale for v in received]
