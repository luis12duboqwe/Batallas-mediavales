"""Opt-in real PG15 teardown diagnostic; GitHub-hosted Docker only."""
from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops.ci_g5_session_drain_diagnostics import rehearse


_HOSTED_PG15 = (
    os.environ.get("G5_SESSION_DRAIN_PG15") == "1"
    and os.environ.get("CI") == "true"
    and os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
)


@pytest.mark.skipif(not _HOSTED_PG15, reason="opt-in GitHub-hosted isolated PG15 required")
def test_real_pg15_session_teardown_and_adversarial_blockers():
    result = rehearse()
    assert result["server_version_num"] // 10000 == 15
    assert result["baseline"]["status"] == "observed_clear"
    assert "executor_session_live" in result["live_executor"]["blockers"]
    assert result["after_executor_exit"][-1]["session_count"] == 0
    assert result["prepared_transaction"]["blockers"] == ["prepared_transactions_remain"]
    assert "application_role_can_login" in result["role_drift"]["blockers"]
    assert "database_connection_limit_not_zero" in result["database_limit_drift"]["blockers"]
    assert result["final"]["status"] == "observed_clear"
    assert result["strict_fence_changed"] is False
