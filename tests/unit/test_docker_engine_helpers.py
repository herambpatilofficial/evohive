"""Compose CLI helper tests: independent health polling, packaging dependencies for the viewer image."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest
from evohive.cli import docker_engine

REPO = Path(__file__).resolve().parents[2]


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code


def _setup_up(monkeypatch, tmp_path: Path, failing: set[str]):
    home = tmp_path / "home"
    home.mkdir()
    (home / "admin.token").write_text("admin-token", encoding="utf-8")
    monkeypatch.setattr(
        docker_engine, "run_compose", lambda h, *a, **kw: subprocess.CompletedProcess(["docker"], 0, "", "")
    )
    monkeypatch.setattr(docker_engine.time, "sleep", lambda s: None)
    calls: dict[str, int] = {"viewer": 0, "board": 0, "identity": 0, "proxy": 0, "evaluator": 0}
    name_for_url = {
        docker_engine.VIEWER_URL: "viewer",
        docker_engine.BOARD_URL: "board",
        docker_engine.IDENTITY_URL: "identity",
        docker_engine.PROXY_URL: "proxy",
        docker_engine.EVALUATOR_URL: "evaluator",
    }

    def fake_get(url: str, timeout: float = 1.5):
        name = name_for_url[url.removesuffix("/health")]
        calls[name] += 1
        if name in failing:
            raise RuntimeError(f"connection refused for {name}")
        return _FakeResponse(200)

    monkeypatch.setattr(docker_engine.httpx, "get", fake_get)
    return home, calls


def test_up_reports_each_service_health_independently(monkeypatch, tmp_path: Path):
    # Regression for F-04: one unhealthy service (previously viewer, polled first) must not consume
    # the shared deadline or cause the other healthy services to be reported as unhealthy.
    home, calls = _setup_up(monkeypatch, tmp_path, failing={"viewer"})
    result = docker_engine.up(home, build=False, health_timeout=0.05)
    assert result["ok"] is False
    assert result["health"]["viewer"]["ok"] is False
    assert "viewer" in result["health"]["viewer"]["error"]
    for name in ("board", "identity", "proxy", "evaluator"):
        assert result["health"][name]["ok"] is True, result["health"][name]
        assert calls[name] >= 1
    assert calls["viewer"] >= 1  # still polled, but independently


def test_up_succeeds_when_all_services_healthy(monkeypatch, tmp_path: Path):
    home, calls = _setup_up(monkeypatch, tmp_path, failing=set())
    result = docker_engine.up(home, build=False, health_timeout=0.05)
    assert result["ok"] is True
    assert all(h["ok"] and h["error"] is None for h in result["health"].values())
    assert result["admin_token"] == "admin-token"
    assert all(calls[name] >= 1 for name in calls)


def test_viewer_runtime_dependency_is_declared_for_docker_images():
    # Regression for F-02: FastAPI Form(...) routes require python-multipart, which must be installed
    # from pyproject.toml in the compose viewer image (the dev env having it accidentally is not enough).
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert any(str(d).lower().replace("_", "-").startswith("python-multipart") for d in deps), deps
    # The viewer code does use Form, confirming the dependency is genuinely required.
    viewer_src = (REPO / "src" / "evohive" / "viewer" / "app.py").read_text(encoding="utf-8")
    assert "Form(" in viewer_src
    dockerfile = (REPO / "deploy" / "Dockerfile.viewer").read_text(encoding="utf-8")
    assert "pip install --no-cache-dir ." in dockerfile


def test_up_raises_when_compose_up_fails(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    monkeypatch.setattr(docker_engine, "docker_available", lambda: (True, "test"))
    monkeypatch.setattr(
        docker_engine,
        "run_compose",
        lambda h, *a, **kw: subprocess.CompletedProcess(["docker"], 1, "", "compose build failed"),
    )
    with pytest.raises(docker_engine.DockerUnavailable) as exc:
        docker_engine.up(home)
    assert "compose build failed" in str(exc.value)
