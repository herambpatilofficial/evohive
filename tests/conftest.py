"""Shared pytest fixtures for EvoHive tests."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from evohive.common.config import RunConfig, make_mock_config
from evohive.common.storage import Storage
from evohive.common.tasks import default_tasks_dir, load_task, task_public_summary


@pytest.fixture(scope="session")
def tasks_dir() -> Path:
    return default_tasks_dir()


@pytest.fixture(scope="session")
def tiny_task(tasks_dir: Path) -> dict[str, Any]:
    return task_public_summary(load_task("tiny", tasks_dir))


def mock_config_for(
    task_name: str,
    tasks_dir: Path,
    *,
    team: int = 2,
    evals: int = 10,
    tokens: int = 250000,
    time_seconds: float = 120,
    **extra: Any,
) -> RunConfig:
    overrides: dict[str, Any] = {
        "run": {"task": task_name, "team": int(team)},
        "budget": {"tokens": int(tokens), "evals": int(evals), "time_seconds": float(time_seconds)},
        "worker": {"poll_s": 0.03, "lease_ttl_s": 30.0, "heartbeat_s": 2.0},
    }
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(overrides.get(key), dict):
            overrides[key] = {**overrides[key], **value}
        else:
            overrides[key] = value
    return make_mock_config(None, overrides=overrides)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home"


@pytest.fixture
def storage(home: Path, tasks_dir: Path) -> Storage:
    return Storage(home, tasks_dir)


def copy_home(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    return dst
