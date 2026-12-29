"""Seed codec for evo-fec: single parity bit, no error correction."""


def encode(message_bits):
    """Append one even-parity bit to an 8-bit message."""
    return list(message_bits) + [sum(message_bits) % 2]


def decode(received_bits, max_iter=8):
    """Baseline decoder: ignore parity and return the first 8 received bits."""
    return list(received_bits[:8])
