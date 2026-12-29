"""Invalid evo-fec example: frame exceeds the 64-bit limit and round-trip fails."""

import socket


def encode(message_bits):
    """Return an over-long frame (and the module import is forbidden)."""
    return list(message_bits) * 9


def decode(received_bits, max_iter=8):
    """Return the first eight bits."""
    return list(received_bits[:8])
