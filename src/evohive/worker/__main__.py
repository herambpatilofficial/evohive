"""Worker container entrypoint (`python -m evohive.worker`)."""

from __future__ import annotations

import json
import sys

from .loop import run_worker_from_env


def main() -> int:
    try:
        result = run_worker_from_env()
        print(
            json.dumps(
                {
                    "worker": result["worker_id"],
                    "role": result["role"],
                    "proposals": result.get("proposals"),
                    "error": result.get("error"),
                }
            ),
            flush=True,
        )
        return 0 if not result.get("error") else 1
    except Exception as exc:
        print(json.dumps({"worker_error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
