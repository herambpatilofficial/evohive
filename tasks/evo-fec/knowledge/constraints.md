# Constraints (trusted task pack)

- `encode` must return a list of 0/1 ints of length 8..64.
- `decode(received_bits, max_iter=8)` must return at least 8 bits; entries after the first 8 are ignored by the evaluator.
- Clean round-trip must be exact for all 16 hidden messages, otherwise `correct=false`.
- No randomness outside a seeded `random.Random`; the channel is fixed by the evaluator seed 12345.
- Avoid huge loops: 16 messages x 20 trials are decoded, so O(len^2) per frame is fine but exponential search in `max_iter` is not.
