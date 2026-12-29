"""Generic service entrypoint for compose containers (`python -m evohive.service_main`)."""

from __future__ import annotations

import os
import sys
from typing import Any

import uvicorn

from evohive.common.storage import Storage


def build_app() -> Any:
    service = os.environ.get("EVOHIVE_SERVICE", "board")
    home = os.environ.get("EVOHIVE_HOME", "/var/lib/evohive")
    tasks_dir = os.environ.get("EVOHIVE_TASKS_DIR") or None
    storage = Storage(home, tasks_dir)
    if service == "board":
        from evohive.board.app import create_app

        return create_app(storage, tasks_dir)
    if service == "identity":
        from evohive.identity.app import create_app

        return create_app(storage, tasks_dir)
    if service == "proxy":
        from evohive.proxy.app import create_app

        return create_app(storage, tasks_dir)
    if service == "evaluator":
        from evohive.evaluator.app import create_app

        return create_app(storage, tasks_dir, sandbox_mode=os.environ.get("EVOHIVE_SANDBOX", "docker"))
    if service == "workspace":
        from evohive.workspace.app import create_app

        return create_app(storage, tasks_dir)
    if service == "viewer":
        from evohive.viewer.app import create_app

        return create_app(storage, tasks_dir)
    raise SystemExit(f"unknown EVOHIVE_SERVICE={service!r}")


def main() -> None:
    port = int(os.environ.get("PORT", "8081"))
    uvicorn.run(
        build_app(),
        host="0.0.0.0",
        port=port,
        log_level=os.environ.get("EVOHIVE_LOG_LEVEL", "info"),
        proxy_headers=True,
    )


if __name__ == "__main__":
    main()
    sys.exit(0)
