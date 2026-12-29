"""Local in-process EvoHive stack (FastAPI/uvicorn threads) and worker launcher.

This is the zero-Docker engine used by ``evohive dev mock-run``, ``evohive run``
(local mode) and ``evohive bench``. Every service still speaks HTTP with
capability tokens, so the same APIs are exercised as in the compose stack.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from typing import Any

import httpx
import uvicorn

from evohive.board.app import create_app as create_board_app
from evohive.common.config import WORKER_ROLE_MODEL, RunConfig
from evohive.common.storage import Storage
from evohive.evaluator.app import create_app as create_evaluator_app
from evohive.identity.app import create_app as create_identity_app
from evohive.identity.tokens import TokenManager, worker_scopes
from evohive.proxy.app import create_app as create_proxy_app
from evohive.viewer.app import create_app as create_viewer_app
from evohive.worker.loop import Worker
from evohive.workspace.app import create_app as create_workspace_app


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


def team_roles(team: int) -> list[str]:
    if team <= 1:
        return ["mutator"]
    cycle = ["mutator", "verifier", "recombiner", "strategist"]
    return [cycle[i % len(cycle)] for i in range(team)]


class _ServerThread(threading.Thread):
    def __init__(self, app: Any, port: int, name: str):
        super().__init__(daemon=True, name=f"evohive-{name}")
        self.port = port
        self.name = name
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False, lifespan="on")
        self.server = uvicorn.Server(config)
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    def run(self) -> None:
        self.server.run()

    def stop(self) -> None:
        self.server.should_exit = True


class LocalStack:
    def __init__(
        self,
        home: str | os.PathLike[str],
        tasks_dir: str | os.PathLike[str] | None = None,
        *,
        sandbox_mode: str = "auto",
        start_viewer: bool = False,
        include_workspace: bool = True,
    ):
        self.storage = Storage(home, tasks_dir)
        self.tasks_dir = str(self.storage.tasks_dir or tasks_dir or "") or None
        self.sandbox_mode = sandbox_mode
        self.manager = TokenManager(self.storage)
        self.admin_token = self.manager.ensure_admin_token()
        self.start_viewer = start_viewer
        self.include_workspace = include_workspace
        self.servers: dict[str, _ServerThread] = {}
        self.urls: dict[str, str] = {}
        self.evaluator_mode: str | None = None
        self._client = httpx.Client(timeout=httpx.Timeout(60.0, connect=5.0))

    # ------------------------------------------------------------------ servers
    def start(self) -> LocalStack:
        apps = {
            "identity": create_identity_app(self.storage, self.tasks_dir),
            "board": create_board_app(self.storage, self.tasks_dir),
            "proxy": create_proxy_app(self.storage, self.tasks_dir),
            "evaluator": create_evaluator_app(self.storage, self.tasks_dir, sandbox_mode=self.sandbox_mode),
        }
        if self.include_workspace:
            apps["workspace"] = create_workspace_app(self.storage, self.tasks_dir)
        if self.start_viewer:
            apps["viewer"] = create_viewer_app(self.storage, self.tasks_dir)
        for name, app in apps.items():
            port = free_port()
            thread = _ServerThread(app, port, name)
            thread.start()
            self.servers[name] = thread
            self.urls[name] = f"http://127.0.0.1:{port}"
        deadline = time.time() + 20.0
        for name, base in self.urls.items():
            while True:
                try:
                    resp = self._client.get(base + "/health", timeout=1.0)
                    if resp.status_code == 200:
                        data = resp.json()
                        if name == "evaluator":
                            self.evaluator_mode = data.get("sandbox_mode")
                        break
                except Exception:
                    pass
                if time.time() > deadline:
                    self.stop()
                    raise RuntimeError(f"local stack service {name} did not become healthy")
                time.sleep(0.05)
        # Reflect the trusted evaluator's actual sandbox label in the run state.
        self._set_sandbox_mode("local-dev" if self.evaluator_mode != "docker" else "docker")
        return self

    def _set_sandbox_mode(self, mode: str) -> None:
        try:
            with self.storage.tx() as conn:
                conn.execute("UPDATE runs SET sandbox_mode=? WHERE sandbox_mode IS NULL OR sandbox_mode=''", (mode,))
        except Exception:
            pass

    def stop(self) -> None:
        for thread in self.servers.values():
            try:
                thread.stop()
            except Exception:
                pass
        for thread in self.servers.values():
            thread.join(timeout=4.0)
        self.servers.clear()
        try:
            self._client.close()
        except Exception:
            pass

    def __enter__(self) -> LocalStack:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # ------------------------------------------------------------------ helpers
    def _headers(self, token: str | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer {token or self.admin_token}"}

    def admin(
        self, method: str, path: str, payload: dict[str, Any] | None = None, base: str = "board", timeout: float = 60.0
    ) -> Any:
        url = self.urls[base] + path
        resp = self._client.request(method, url, json=payload, headers=self._headers(), timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"{method} {url} -> HTTP {resp.status_code}: {resp.text[:500]}")
        return resp.json() if resp.content else None

    def create_run(self, config: RunConfig) -> dict[str, Any]:
        data = self.admin("POST", "/runs", {"task": config.run.task, "config": config.snapshot()}, base="board")
        try:
            mode = self.evaluator_mode if self.evaluator_mode in ("docker", "local-dev") else "local-dev"
            with self.storage.tx() as conn:
                conn.execute("UPDATE runs SET sandbox_mode=? WHERE run_id=?", (mode, data["run_id"]))
        except Exception:
            pass
        return data

    def issue_worker_token(
        self, run_id: str, worker_id: str, role: str, model_role: str, ttl_s: float = 3600
    ) -> dict[str, Any]:
        return self.admin(
            "POST",
            "/tokens",
            {
                "run_id": run_id,
                "worker_id": worker_id,
                "role": role,
                "scopes": worker_scopes(model_role),
                "ttl_s": ttl_s,
            },
            base="identity",
        )

    def run_state(self, run_id: str) -> dict[str, Any]:
        return self.admin("GET", f"/runs/{run_id}/state", base="board")

    # ------------------------------------------------------------------ workers
    def start_workers(
        self, run_id: str, config: RunConfig, task: dict[str, Any], verbose: bool = False
    ) -> tuple[list[Worker], list[threading.Thread]]:
        team = int(config.run.team)
        roles = team_roles(team)
        ttl = float(config.budget.time_seconds) + 900.0
        workers: list[Worker] = []
        threads: list[threading.Thread] = []
        for idx, role in enumerate(roles):
            worker_id = f"w-{run_id.split('-')[-1]}-{idx}"
            model_role = WORKER_ROLE_MODEL.get(role, "mutator")
            if model_role not in config.models.roles:
                model_role = "mutator" if "mutator" in config.models.roles else next(iter(config.models.roles))
            issued = self.issue_worker_token(run_id, worker_id, role, model_role, ttl_s=ttl)
            worker = Worker(
                run_id=run_id,
                worker_id=worker_id,
                role=role,
                token=issued["token"],
                token_id=issued["token_id"],
                board_url=self.urls["board"],
                proxy_url=self.urls["proxy"],
                eval_url=self.urls["evaluator"],
                config=config,
                task=task,
                worker_index=idx,
                model_role=model_role,
                verbose=verbose,
            )
            workers.append(worker)
            threads.append(threading.Thread(target=worker.run, name=worker_id, daemon=True))
        for t in threads:
            t.start()
        return workers, threads

    def wait_workers(
        self, run_id: str, workers: list[Worker], threads: list[threading.Thread], config: RunConfig
    ) -> dict[str, Any]:
        deadline = time.time() + float(config.budget.time_seconds) + 120.0
        for t in threads:
            remaining = max(0.1, deadline - time.time())
            t.join(timeout=remaining)
        alive = [t.name for t in threads if t.is_alive()]
        state = self.run_state(run_id)
        if state.get("status") == "running" and (alive or all(getattr(w, "error", None) for w in workers)):
            try:
                self.admin("POST", f"/runs/{run_id}/stop", {}, base="board")
            except Exception:
                pass
            for t in threads:
                t.join(timeout=3.0)
            state = self.run_state(run_id)
        return {
            "run_id": run_id,
            "status": state.get("status"),
            "stop_reason": state.get("stop_reason"),
            "alive_threads": alive,
            "workers": [
                {
                    "worker_id": w.worker_id,
                    "role": w.role,
                    "proposals": w.proposals,
                    "actions": len(w.actions),
                    "error": w.error,
                }
                for w in workers
            ],
        }

    def execute_run(self, config: RunConfig, verbose: bool = False) -> dict[str, Any]:
        created = self.create_run(config)
        run_id = created["run_id"]
        try:
            task = self.admin("GET", f"/runs/{run_id}/context", base="board")
        except Exception:
            task = {"name": config.run.task, "title": config.run.task, "statement": "", "allowed_imports": []}
        workers, threads = self.start_workers(run_id, config, task, verbose=verbose)
        summary = self.wait_workers(run_id, workers, threads, config)
        summary["created"] = created
        return summary
