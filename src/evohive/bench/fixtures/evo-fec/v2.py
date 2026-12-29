"""Mock evo-fec variant 2: seven-fold repetition with majority vote."""


def encode(message_bits):
    """Repeat each message bit seven times (56-bit frames)."""
    out = []
    for bit in message_bits:
        out.extend([bit] * 7)
    return out


def decode(received_bits, max_iter=8):
    """Majority-vote each group of seven received bits."""
    out = []
    for i in range(8):
        group = received_bits[i * 7 : i * 7 + 7]
        out.append(1 if sum(group) >= 4 else 0)
    return out
