# Domain facts (trusted task pack)

Each resource block can serve at most one user. A user's rate grows logarithmically with the sum of gains of its assigned blocks, so the first block given to a user matters most. Conflict edges forbid serving both endpoints at all; choosing which users to serve is therefore a weighted independent-set decision layered under a per-user block assignment.

The seed orders users by weight only. That ignores how valuable the best blocks are to each user and how many blocks the user can absorb.
