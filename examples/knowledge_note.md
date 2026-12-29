# Researcher note example

Use `evohive knowledge add <run_id> --file examples/knowledge_note.md --trusted` to inject a researcher-provided trusted fact/constraint/hint into a running or completed run.

The entry is stored with `taint: trusted`, `author: cli-admin`, appended as `knowledge.posted`, and included in worker retrieval when FTS/keyword matching or the compact context budget selects it. Without `--trusted` the same entry is labelled `untrusted` and delimited as data-only in worker prompts.

Example hint: for `evo-rra`, prefer orderings that combine user weight with marginal channel gain rather than weight alone; respect conflict edges before allocating blocks.
