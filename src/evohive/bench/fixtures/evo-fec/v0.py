"""Mock evo-fec variant 0: triple repetition with majority vote."""


def encode(message_bits):
    """Repeat each message bit three times."""
    out = []
    for bit in message_bits:
        out.extend([bit, bit, bit])
    return out


def decode(received_bits, max_iter=8):
    """Majority-vote each group of three received bits."""
    out = []
    for i in range(8):
        group = received_bits[i * 3 : i * 3 + 3]
        out.append(1 if sum(group) >= 2 else 0)
    return out
