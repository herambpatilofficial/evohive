"""Mock evo-fec variant 1: five-fold repetition with majority vote."""


def encode(message_bits):
    """Repeat each message bit five times."""
    out = []
    for bit in message_bits:
        out.extend([bit] * 5)
    return out


def decode(received_bits, max_iter=8):
    """Majority-vote each group of five received bits."""
    out = []
    for i in range(8):
        group = received_bits[i * 5 : i * 5 + 5]
        out.append(1 if sum(group) >= 3 else 0)
    return out
