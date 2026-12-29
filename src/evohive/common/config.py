"""Typed run configuration, default merging and CLI override helpers."""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .util import canonical_json, parse_kv_list, sha256_text

DEFAULT_CONFIG: dict[str, Any] = {
    "run": {
        "task": "tiny",
        "team": 4,
        "stop": {"patience_generations": 8},
    },
    "models": {
        "endpoints": {
            "local": {
                "base_url": "http://host.docker.internal:11434/v1",
                "api_key_env": "LOCAL_LLM_KEY",
                "model": "qwen3:8b",
                "type": "openai",
                "supports_tools": False,
            }
        },
        "roles": {
            "mutator": {"endpoint": "local", "model": "qwen3:8b", "temperature": 0.9, "max_tokens": 1400},
            "recombiner": {"endpoint": "local", "model": "qwen3:8b", "temperature": 0.7, "max_tokens": 1400},
            "strategist": {"endpoint": "local", "model": "qwen3:8b", "temperature": 0.4, "max_tokens": 600},
            "summarizer": {"endpoint": "local", "model": "qwen3:4b", "temperature": 0.2, "max_tokens": 400},
        },
    },
    "budget": {"tokens": 300000, "evals": 60, "time_seconds": 3600},
    "archive": {"elite_size": 6, "novelty_slots": 2, "novelty_threshold": 0.15},
    "context": {"elites_shown": 2, "knowledge_shown": 2, "memory_shown": 2, "reflection_interval": 3},
    "security": {
        "policy_profile": "default",
        "sandbox": {"eval_timeout_s": 20, "mem_mb": 512, "cpus": 1.0, "network": "none"},
    },
    "audit": {"checkpoint_every": 500},
    "worker": {"lease_ttl_s": 90.0, "heartbeat_s": 15.0, "max_active_proposals": 2, "poll_s": 0.15},
}

WORKER_ROLE_MODEL = {
    "mutator": "mutator",
    "recombiner": "recombiner",
    "verifier": "mutator",
    "strategist": "strategist",
    "archivist": "mutator",
}


class RunSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    task: str = "tiny"
    team: int = Field(default=4, ge=1, le=32)
    stop: dict[str, Any] = Field(default_factory=lambda: {"patience_generations": 8})


class EndpointSettings(BaseModel):
    model_config = ConfigDict(extra="allow")
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key_env: str | None = None
    model: str = "qwen3:8b"
    type: str = "openai"
    supports_tools: bool = False


class RoleSettings(BaseModel):
    model_config = ConfigDict(extra="allow")
    endpoint: str = "local"
    model: str = "qwen3:8b"
    temperature: float = 0.8
    max_tokens: int = 1400


class ModelsSettings(BaseModel):
    endpoints: dict[str, EndpointSettings] = Field(default_factory=dict)
    roles: dict[str, RoleSettings] = Field(default_factory=dict)


class BudgetSettings(BaseModel):
    tokens: int = Field(default=300000, ge=1)
    evals: int = Field(default=60, ge=1)
    time_seconds: float = Field(default=3600, gt=0)


class ArchiveSettings(BaseModel):
    elite_size: int = Field(default=6, ge=1)
    novelty_slots: int = Field(default=2, ge=0)
    novelty_threshold: float = Field(default=0.15, ge=0.0, le=10.0)


class ContextSettings(BaseModel):
    elites_shown: int = Field(default=2, ge=0)
    knowledge_shown: int = Field(default=2, ge=0)
    memory_shown: int = Field(default=2, ge=0)
    reflection_interval: int = Field(default=3, ge=0)


class SandboxSettings(BaseModel):
    eval_timeout_s: float = Field(default=20, gt=0)
    mem_mb: int = Field(default=512, ge=32)
    cpus: float = Field(default=1.0, gt=0)
    network: str = "none"


class SecuritySettings(BaseModel):
    policy_profile: str = "default"
    sandbox: SandboxSettings = Field(default_factory=SandboxSettings)

    @field_validator("policy_profile")
    @classmethod
    def _profile(cls, value: str) -> str:
        if value not in {"default", "permissive"}:
            raise ValueError("policy_profile must be 'default' or 'permissive'")
        return value


class AuditSettings(BaseModel):
    checkpoint_every: int = Field(default=500, ge=1)


class WorkerSettings(BaseModel):
    lease_ttl_s: float = Field(default=90.0, ge=1.0)
    heartbeat_s: float = Field(default=15.0, ge=0.1)
    max_active_proposals: int = Field(default=2, ge=1)
    poll_s: float = 0.15


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    run: RunSection = Field(default_factory=RunSection)
    models: ModelsSettings = Field(default_factory=ModelsSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    archive: ArchiveSettings = Field(default_factory=ArchiveSettings)
    context: ContextSettings = Field(default_factory=ContextSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    audit: AuditSettings = Field(default_factory=AuditSettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)

    def snapshot(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def snapshot_sha256(self) -> str:
        return sha256_text(canonical_json(self.snapshot()))


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_yaml(path: str | os.PathLike[str]) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"config {path} must be a mapping")
    return data


def build_run_config(
    task_defaults: dict[str, Any] | None = None,
    config_file: str | os.PathLike[str] | None = None,
    overrides: dict[str, Any] | None = None,
) -> RunConfig:
    data = deep_merge(DEFAULT_CONFIG, task_defaults or {})
    if config_file:
        data = deep_merge(data, load_yaml(config_file))
    if overrides:
        data = deep_merge(data, overrides)
    return RunConfig.model_validate(data)


def apply_models_arg(cfg: RunConfig, models_arg: str | None) -> None:
    """Apply --model role=endpoint:model,... to a config in place."""
    if not models_arg:
        return
    parsed = parse_kv_list(models_arg)
    for role, spec in parsed.items():
        if role not in cfg.models.roles:
            raise ValueError(f"unknown model role {role!r}; known: {sorted(cfg.models.roles)}")
        if ":" not in spec:
            raise ValueError(f"model spec for {role} must be endpoint:model")
        endpoint_name, model_name = spec.split(":", 1)
        if endpoint_name not in cfg.models.endpoints:
            env_url = os.environ.get(f"EVOHIVE_ENDPOINT_{endpoint_name.upper().replace('-', '_')}")
            if not env_url:
                raise ValueError(
                    f"unknown endpoint {endpoint_name!r} for role {role}; define it under models.endpoints in --config "
                    f"or set EVOHIVE_ENDPOINT_{endpoint_name.upper().replace('-', '_')}"
                )
            cfg.models.endpoints[endpoint_name] = EndpointSettings(base_url=env_url, model=model_name)
        cfg.models.roles[role].endpoint = endpoint_name
        cfg.models.roles[role].model = model_name


def apply_budget_arg(cfg: RunConfig, budget_arg: str | None) -> None:
    if not budget_arg:
        return
    parsed = parse_kv_list(budget_arg)
    for key, value in parsed.items():
        if key == "tokens":
            cfg.budget.tokens = int(value)
        elif key == "evals":
            cfg.budget.evals = int(value)
        elif key in {"time", "time_seconds"}:
            cfg.budget.time_seconds = float(value)
        else:
            raise ValueError(f"unknown budget key {key!r}; use tokens, evals, time")


def make_mock_config(task_defaults: dict[str, Any] | None = None, overrides: dict[str, Any] | None = None) -> RunConfig:
    mock_override: dict[str, Any] = {
        "models": {
            "endpoints": {"mock": {"base_url": "mock://local", "model": "evohive-mock-v1", "type": "mock"}},
            "roles": {
                "mutator": {"endpoint": "mock", "model": "evohive-mock-v1", "temperature": 0.9, "max_tokens": 2400},
                "recombiner": {"endpoint": "mock", "model": "evohive-mock-v1", "temperature": 0.7, "max_tokens": 2400},
                "strategist": {"endpoint": "mock", "model": "evohive-mock-v1", "temperature": 0.4, "max_tokens": 2400},
                "summarizer": {"endpoint": "mock", "model": "evohive-mock-v1", "temperature": 0.2, "max_tokens": 2400},
            },
        }
    }
    merged = deep_merge(mock_override, overrides or {})
    return build_run_config(task_defaults=task_defaults, overrides=merged)


def run_config_from_snapshot(data: dict[str, Any]) -> RunConfig:
    return RunConfig.model_validate(data)


def repo_root() -> Path:
    """Best-effort repository root (contains pyproject.toml and tasks/)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists() and (parent / "tasks").exists():
            return parent
    return Path.cwd()
