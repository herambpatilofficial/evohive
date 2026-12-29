# Constraints (trusted task pack)

- Return exactly 64 values, each finite (no NaN or infinity).
- The symbol alphabet is binary (`+1`, `-1`), so values far outside `[-1, 1]` usually hurt MSE.
- Handle every channel length from 3 to 5 taps; do not assume a fixed length or that `channel[0]` is the largest tap (one hidden channel has a zero second tap and another has weak first tap).
- The function is called with `seed + case_index`; if you use randomness, use `random.Random(seed)` and keep it deterministic.
- Do not import anything outside the allowed list.
