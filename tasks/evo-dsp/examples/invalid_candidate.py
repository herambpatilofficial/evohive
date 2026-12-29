"""Invalid evo-dsp example: forbidden stdlib import and wrong output length."""


def equalize(received, channel, noise_var, seed):
    """Return a three-tap zero-forcing attempt with the wrong output length."""
    return [received[i] / channel[0] for i in range(3)]
