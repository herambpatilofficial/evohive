"""Deterministic mock model provider. Used only for tests, CI and smoke runs - never real performance."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from evohive.common.util import canonical_json, sha256_text

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "bench" / "fixtures"


class MockProvider:
    def __init__(self, fixtures_dir: Path | None = None):
        self.fixtures_dir = Path(fixtures_dir) if fixtures_dir else FIXTURES_DIR

    def variants(self, task: str) -> list[Path]:
        folder = self.fixtures_dir / task
        if not folder.is_dir():
            return []
        return sorted(folder.glob("v*.py"))

    def complete(
        self,
        task: str,
        role: str,
        messages: list[dict[str, Any]],
        variation: Any = None,
        model: str = "evohive-mock-v1",
    ) -> dict[str, Any]:
        variants = self.variants(task)
        if not variants:
            raise ValueError(f"no mock fixtures for task {task!r}")
        if variation is None:
            idx = int(sha256_text(canonical_json(messages))[:8], 16) % len(variants)
        else:
            try:
                idx = int(variation) % len(variants)
            except (TypeError, ValueError):
                idx = int(sha256_text(str(variation))[:8], 16) % len(variants)
        if idx < 0:
            idx = 0
        code = variants[idx].read_text(encoding="utf-8")
        note = f"Mock deterministic variant {idx} ({variants[idx].stem}) for {task}; role={role}."
        content = f"```python\n{code.rstrip()}\n```\n\nMUTATION_NOTE: {note}\n"
        prompt_tokens = max(1, math.ceil(len(canonical_json(messages).encode("utf-8")) / 4))
        completion_tokens = max(1, math.ceil(len(content.encode("utf-8")) / 4))
        digest = sha256_text(content + model)
        return {
            "id": f"chatcmpl-mock-{digest[:16]}",
            "object": "chat.completion",
            "created": int(digest[:8], 16),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
            "evohive_mock": True,
            "mock_variant": idx,
            "mutation_note": note,
        }
