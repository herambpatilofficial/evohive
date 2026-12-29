"""Docker Compose orchestration helpers for `evohive up/down/status` and `evohive run --engine docker`."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from evohive.common.config import WORKER_ROLE_MODEL, RunConfig, repo_root
from evohive.common.storage import Storage
from evohive.identity.tokens import TokenManager, worker_scopes
from evohive.runtime import team_roles

BOARD_URL = "http://127.0.0.1:8081"
IDENTITY_URL = "http://127.0.0.1:8082"
PROXY_URL = "http://127.0.0.1:8083"
EVALUATOR_URL = "http://127.0.0.1:8084"
VIEWER_URL = "http://127.0.0.1:8080"


class DockerUnavailable(RuntimeError):
    pass


def compose_file() -> Path:
    root = repo_root()
    candidate = root / "deploy" / "docker-compose.yml"
    if not candidate.is_file():
        candidate = Path.cwd() / "deploy" / "docker-compose.yml"
    return candidate


def _env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["EVOHIVE_HOST_HOME"] = str(Path(home).resolve())
    return env


def _compose_cmd(home: Path, *args: str) -> list[str]:
    return ["docker", "compose", "-f", str(compose_file()), "-p", "evohive", *args]


def _run_text(
    cmd: list[str], *, env: dict[str, str] | None = None, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    """Run a command capturing text as UTF-8 (Docker output is not always cp1252-decodable on Windows)."""
    return subprocess.run(
        cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
    )


def docker_available() -> tuple[bool, str]:
    try:
        proc = _run_text(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=8)
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout or "docker info failed").strip()[:300]
        return True, proc.stdout.strip()
    except FileNotFoundError:
        return False, "docker executable not found"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def run_compose(
    home: Path, *args: str, timeout: float = 900.0, capture: bool = True
) -> subprocess.CompletedProcess[str]:
    ok, detail = docker_available()
    if not ok:
        raise DockerUnavailable(detail)
    return subprocess.run(
        _compose_cmd(home, *args),
        env=_env(home),
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def up(home: Path, build: bool = True, health_timeout: float = 90.0) -> dict[str, Any]:
    Path(home).mkdir(parents=True, exist_ok=True)
    args = ["up", "-d"]
    if build:
        args.append("--build")
    proc = run_compose(home, *args)
    if proc.returncode != 0:
        raise DockerUnavailable((proc.stderr or proc.stdout or "docker compose up failed")[-2000:])
    # Wait for the generated admin token, then poll every service concurrently with its own
    # deadline so one unhealthy service cannot starve or misreport the others.
    token_path = Path(home) / "admin.token"
    token_deadline = time.time() + 45.0
    while not token_path.is_file() and time.time() < token_deadline:
        time.sleep(0.25)
    service_urls = {
        "viewer": VIEWER_URL,
        "board": BOARD_URL,
        "identity": IDENTITY_URL,
        "proxy": PROXY_URL,
        "evaluator": EVALUATOR_URL,
    }
    health: dict[str, Any] = {
        name: {"ok": False, "url": url, "error": "not checked"} for name, url in service_urls.items()
    }
    pending = dict(service_urls)
    last_errors: dict[str, str] = {}
    health_deadline = time.time() + float(health_timeout)
    while pending and time.time() < health_deadline:
        for name, url in list(pending.items()):
            try:
                resp = httpx.get(url + "/health", timeout=1.5)
                if resp.status_code == 200:
                    health[name] = {"ok": True, "url": url, "error": None}
                    pending.pop(name, None)
                else:
                    last_errors[name] = f"HTTP {resp.status_code}"
            except Exception as exc:
                last_errors[name] = str(exc)[:160]
        if pending:
            time.sleep(0.25)
    for name, url in pending.items():
        health[name] = {"ok": False, "url": url, "error": last_errors.get(name, "health check timed out")}
    return {
        "ok": all(h["ok"] for h in health.values()),
        "home": str(Path(home).resolve()),
        "token_file": str(token_path),
        "admin_token": token_path.read_text(encoding="utf-8").strip() if token_path.is_file() else None,
        "health": health,
        "urls": {
            "viewer": VIEWER_URL,
            "board": BOARD_URL,
            "identity": IDENTITY_URL,
            "proxy": PROXY_URL,
            "evaluator": EVALUATOR_URL,
        },
    }


def down(home: Path) -> dict[str, Any]:
    proc = run_compose(home, "down", "--remove-orphans")
    return {"ok": proc.returncode == 0, "output": (proc.stdout or proc.stderr or "").strip()[-2000:]}


def status(home: Path) -> dict[str, Any]:
    proc = run_compose(home, "ps", "--format", "json")
    services: list[Any] = []
    text = (proc.stdout or "").strip()
    if proc.returncode == 0 and text:
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                services = parsed if isinstance(parsed, list) else [parsed]
            except json.JSONDecodeError:
                services = []
        else:
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    services.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return {"ok": proc.returncode == 0, "services": services, "output": (proc.stderr or "").strip()[-1000:]}


def run_docker_run(home: Path, config: RunConfig, verbose: bool = False) -> dict[str, Any]:
    """Create a run on the compose stack and launch one worker container per team member."""
    home = Path(home).resolve()
    manager = TokenManager(Storage(home))
    admin_token = manager.ensure_admin_token()
    headers = {"Authorization": f"Bearer {admin_token}"}
    client = httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0))
    try:
        health = client.get(BOARD_URL + "/health").json()
        if not health.get("ok"):
            raise DockerUnavailable("compose board service is not healthy; run `evohive up` first")
        resp = client.post(
            BOARD_URL + "/runs", json={"task": config.run.task, "config": config.snapshot()}, headers=headers
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"board rejected run: HTTP {resp.status_code}: {resp.text[:500]}")
        created = resp.json()
        run_id = created["run_id"]
        # The compose evaluator always executes candidates in Docker sandboxes; reflect that in run state.
        try:
            with Storage(home).tx() as conn:
                conn.execute("UPDATE runs SET sandbox_mode='docker' WHERE run_id=?", (run_id,))
        except Exception:
            pass
        task = client.get(f"{BOARD_URL}/runs/{run_id}/context", headers=headers).json()
        roles = team_roles(int(config.run.team))
        ttl = float(config.budget.time_seconds) + 900.0
        containers: list[tuple[str, str]] = []
        cfg_json = config.model_dump_json()
        for idx, role in enumerate(roles):
            worker_id = f"w-{run_id.split('-')[-1]}-{idx}"
            model_role = WORKER_ROLE_MODEL.get(role, "mutator")
            if model_role not in config.models.roles:
                model_role = "mutator" if "mutator" in config.models.roles else next(iter(config.models.roles))
            tok = client.post(
                IDENTITY_URL + "/tokens",
                json={
                    "run_id": run_id,
                    "worker_id": worker_id,
                    "role": role,
                    "scopes": worker_scopes(model_role),
                    "ttl_s": ttl,
                },
                headers=headers,
            )
            if tok.status_code != 200:
                raise RuntimeError(f"identity rejected token: HTTP {tok.status_code}: {tok.text[:300]}")
            issued = tok.json()
            name = f"evohive-{run_id}-{idx}"
            cmd = _compose_cmd(
                home,
                "run",
                "-d",
                "--no-deps",
                "--name",
                name,
                "-e",
                f"EVOHIVE_RUN_ID={run_id}",
                "-e",
                f"EVOHIVE_WORKER_ID={worker_id}",
                "-e",
                f"EVOHIVE_WORKER_ROLE={role}",
                "-e",
                f"EVOHIVE_MODEL_ROLE={model_role}",
                "-e",
                f"EVOHIVE_WORKER_TOKEN={issued['token']}",
                "-e",
                f"EVOHIVE_TOKEN_ID={issued['token_id']}",
                "-e",
                f"EVOHIVE_RUN_CONFIG={cfg_json}",
                "-e",
                f"EVOHIVE_TASK_JSON={json.dumps(task)}",
                "-e",
                f"EVOHIVE_WORKER_INDEX={idx}",
                "-e",
                f"EVOHIVE_WORKER_VERBOSE={'1' if verbose else '0'}",
                "worker",
            )
            proc = _run_text(cmd, env=_env(home), timeout=120)
            if proc.returncode != 0:
                client.post(f"{BOARD_URL}/runs/{run_id}/stop", headers=headers)
                raise RuntimeError(f"failed to start worker container {idx}: {(proc.stderr or proc.stdout)[-1200:]}")
            containers.append((name, worker_id))
        deadline = time.time() + float(config.budget.time_seconds) + 180.0
        last_state: dict[str, Any] = {}
        while time.time() < deadline:
            st = client.get(f"{BOARD_URL}/runs/{run_id}/state", headers=headers, timeout=20.0)
            if st.status_code == 200:
                last_state = st.json()
                if last_state.get("status") != "running":
                    break
            time.sleep(0.5)
        if last_state.get("status") == "running":
            client.post(f"{BOARD_URL}/runs/{run_id}/stop", headers=headers)
        for name, _ in containers:
            try:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)
            except Exception:
                pass
        return {"run_id": run_id, "created": created, "state": last_state, "containers": [c[0] for c in containers]}
    finally:
        client.close()
