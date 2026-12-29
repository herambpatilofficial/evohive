# Domain facts (trusted task pack)

First-fit in the original item order leaves avoidable gaps. Sorting items from largest to smallest before placing them (First-Fit Decreasing) is a classic improvement for bin packing.

Best-Fit Decreasing places each item, largest first, into the bin with the smallest remaining capacity that still fits it. It often uses the same or fewer bins than First-Fit Decreasing and tends to fill bins tightly.

After building a packing, local improvement can try to eliminate the least-loaded bin by redistributing its items into the other bins.
