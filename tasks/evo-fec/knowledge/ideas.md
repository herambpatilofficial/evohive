# Example ideas (trusted task pack)

- Triple repetition with majority vote is a simple first improvement (24-bit frames).
- Five-fold and seven-fold repetition reduce BER further; 7 repetitions use 56 of the 64 allowed bits.
- Break ties deterministically (for example with the parity of the group or the received bit).
- Interleave repeated bits so a burst of channel errors is spread across groups, then de-interleave in `decode`.
- Always test the clean round-trip before returning; a clever decoder that fails on a noiseless channel scores zero.
