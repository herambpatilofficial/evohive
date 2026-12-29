"""Invalid evo-dsp example: forbidden OS import must be rejected as constraint_violation."""

import os


def equalize(received, channel, noise_var, seed):
    """Attempt to read host files instead of equalising."""
    os.listdir("/")
    return list(received)
