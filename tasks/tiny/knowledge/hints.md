# Ideas (trusted task pack)

- The seed only uses half of the sum; using the full sum is a safe first improvement.
- Adding a deterministic bonus based on the largest value is usually better than adding a constant.
- Keep the function pure, short and readable; add a docstring.
- Do not use forbidden APIs: the trusted evaluator rejects any import outside the allowed list and any call to `open`, `eval`, `exec` or dunder attributes.
