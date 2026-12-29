"""Mock evo-fec variant 3: interleaved seven-fold repetition."""


def encode(message_bits):
    """Seven-fold repetition, interleaved so consecutive channel errors hit different bits."""
    frame = []
    for _ in range(7):
        for bit in message_bits:
            frame.append(bit)
    return frame


def decode(received_bits, max_iter=8):
    """De-interleave and majority-vote across the seven repetitions."""
    counts = [0] * 8
    for rep in range(7):
        for i in range(8):
            counts[i] += received_bits[rep * 8 + i]
    return [1 if counts[i] >= 4 else 0 for i in range(8)]
