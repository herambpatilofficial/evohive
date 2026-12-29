"""Mock benchmark runner tests: artifacts, required columns, labels and reproducibility."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from evohive.bench.runner import EVO_TASKS, benchmark_markdown, estimate_cost_usd, run_benchmark

REQUIRED_COLUMNS = [
    "task",
    "model",
    "team_size",
    "budget",
    "best_fitness",
    "improvement_pct",
    "evals_to_target",
    "cache_hit_rate",
    "tokens_used",
    "wall_time_s",
    "unique_verified",
    "diversity",
    "duplicate_rate",
    "verification_mismatch_rate",
    "recovery_events",
    "audit_verify",
    "injection_blocked",
]


def test_mock_benchmark_matrix_writes_artifacts(tmp_path: Path, tasks_dir: Path):
    out = tmp_path / "bench-out"
    result = run_benchmark(
        suite="tiny",
        teams=[1, 2],
        budget={"tokens": 200000, "evals": 6, "time_seconds": 120},
        repeats=1,
        mock=True,
        tasks_dir=str(tasks_dir),
        out_dir=str(out),
        verbose=False,
    )
    assert result["mock"] is True
    assert "MOCK" in result["label"] and "NOT real model performance" in result["mock_notice"]
    assert result["all_audit_verify_pass"] is True
    assert result["errors"] == []
    assert len(result["rows"]) == 2
    assert {r["team_size"] for r in result["rows"]} == {1, 2}
    for col in REQUIRED_COLUMNS:
        assert col in result["columns"]
    for r in result["rows"]:
        for col in REQUIRED_COLUMNS:
            assert col in r, col
        assert r["mock"] is True and r["task"] == "tiny" and r["model"] == "mock-deterministic"
        assert r["best_fitness"] is not None and r["best_fitness"] > r["seed_fitness"]
        assert r["improvement_pct"] > 0
        assert r["evals_used"] <= 6 and r["tokens_used"] <= 200000
        assert r["audit_verify"] is True
        assert r["unique_verified"] >= 1 and r["diversity"] >= 1
        assert 0.0 <= r["cache_hit_rate"] <= 1.0 and 0.0 <= r["duplicate_rate"] <= 1.0
        assert r["evals_to_target"] is not None and 2 <= r["evals_to_target"] <= 6
        assert r["stop_reason"] in ("evals_budget", "tokens_budget", "time_budget", "patience", "no_new_candidates")
    paths = result["artifacts"]
    saved = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert saved["mock"] is True and len(saved["rows"]) == 2
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "MOCK" in report and "NOT real model performance" in report
    assert "| Task | Model | Team | Budget | Best fitness | Improvement % |" in report
    assert "Task" in report and "Injection blocked" in report and "Cost USD" in report
    assert (
        "prompt_tokens" in saved["columns"]
        and "completion_tokens" in saved["columns"]
        and "cost_usd" in saved["columns"]
    )
    assert all(r["cost_usd"] is None for r in saved["rows"])  # mock rows are unpriced
    assert Path(paths["results_json"]).is_file() and Path(paths["report_md"]).is_file()
    # The report is deterministic given the same results JSON (no timestamps embedded in the table section).
    again = benchmark_markdown(saved)
    assert "## Results" in again and "Mock limitations" in again and "evals_to_target" in again


def test_cost_estimation_from_usd_per_million_prices():
    # 1M prompt tokens at $0.02/M + 2M completion tokens at $0.04/M = $0.10
    assert estimate_cost_usd(1_000_000, 2_000_000, {"prompt": 0.02, "completion": 0.04}) == pytest.approx(0.10)
    assert estimate_cost_usd(1500, 500, {"prompt": 0.05, "completion": 0.10}) == pytest.approx(
        1500 / 1e6 * 0.05 + 500 / 1e6 * 0.10
    )
    assert estimate_cost_usd(100, 100, None) is None
    assert estimate_cost_usd(100, 100, {"prompt": 0, "completion": 0}) == 0.0


def test_evo_suite_default_tasks_are_the_four_required_tasks():
    assert EVO_TASKS == ["evo-rra", "evo-fec", "evo-dsp", "evo-opt"]


def test_benchmark_rejects_unknown_suite_and_real_without_config(tmp_path: Path, tasks_dir: Path):
    import pytest

    with pytest.raises(ValueError):
        run_benchmark(suite="nope", mock=True, tasks_dir=str(tasks_dir), out_dir=str(tmp_path / "x"))
    with pytest.raises(ValueError):
        run_benchmark(suite="tiny", mock=False, tasks_dir=str(tasks_dir), out_dir=str(tmp_path / "y"))
