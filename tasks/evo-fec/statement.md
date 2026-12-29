# evo-fec - FEC codec heuristic

Design a small forward-error-correction codec for 8-bit messages sent over a binary symmetric channel with bit-flip probability 0.08.

Implement two functions in one Python file:
- `encode(message_bits)` -> list of 0/1 integers. The encoded frame must contain between 8 and 64 bits.
- `decode(received_bits, max_iter=8)` -> list of bits whose first 8 entries are the estimated message.

The evaluator first checks codec validity: for each of 16 fixed messages, `decode(encode(msg), 8)[:8]` must equal `msg`. It then transmits each encoded frame 20 times through a fixed seeded BSC and measures residual bit error rate (BER) and frame error rate (FER).

Fitness (higher is better): `-log10(BER + 1e-9)`. The seed appends a parity bit but ignores it when decoding, so it has a BER of about 0.08.

Allowed imports: `math`, `random`, `itertools`, `heapq`, `collections`, `statistics`. The evaluator must stay fast (well under 3 seconds), the file under 20000 bytes, and the codec deterministic. Do not use network, OS or file APIs.
