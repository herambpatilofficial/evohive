# Domain facts (trusted task pack)

A single parity bit can detect an odd number of bit flips but cannot locate or correct them, so the seed decoder simply returns the first eight received bits. Its residual BER is therefore close to the channel flip probability of 0.08.

Redundancy is the key resource: frames may carry up to 64 bits for an 8-bit message. Repeating each message bit an odd number of times and decoding by majority vote corrects up to `(repetitions - 1) / 2` bit errors per group.
