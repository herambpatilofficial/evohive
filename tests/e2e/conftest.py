"""Session-scoped completed mock run reused by read-only end-to-end tests."""

from __future__ import annotations

import pytest
from evohive.runtime import LocalStack

from tests.conftest import mock_config_for


@pytest.fixture(scope="session")
def e2e_run(tmp_path_factory, tasks_dir):
    home = tmp_path_factory.mktemp("e2e-state") / "home"
    cfg = mock_config_for("tiny", tasks_dir, team=2, evals=10, tokens=250000, time_seconds=120)
    with LocalStack(home, tasks_dir, sandbox_mode="local") as stack:
        exec_summary = stack.execute_run(cfg, verbose=False)
        run_id = exec_summary["run_id"]
        yield {"stack": stack, "home": home, "run_id": run_id, "exec": exec_summary, "cfg": cfg}
