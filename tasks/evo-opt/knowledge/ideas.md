# Example ideas (trusted task pack)

- First-Fit Decreasing: sort indices by `(-items[i], i)` and reuse the seed loop.
- Best-Fit Decreasing: for each item in decreasing weight, choose the feasible bin with the smallest residual capacity.
- Try several orders (decreasing, decreasing with tie shuffles from a fixed seed, original order) and keep the packing with the fewest bins.
- Local search: repeatedly take the least-loaded bin, tentatively remove it, and reinsert its items into the remaining bins with best-fit. Keep the change only if every item fits.
- Swapping a large item from one bin with two smaller items from another can sometimes eliminate a bin, but always re-check feasibility.
