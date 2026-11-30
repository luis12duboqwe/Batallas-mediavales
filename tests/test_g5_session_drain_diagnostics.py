"""Offline evidence classification for the G5 PG15 session diagnostic."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops.ci_g5_session_drain_diagnostics import (
    DATABASE,
    DiagnosticError,
    ExecutorPin,
    diagnose,
    parse_snapshot,
    snapshot_sql,
)
from ops import ci_g5_session_drain_diagnostics as diagnostics


def payload(**updates):
    data = {
        "database": DATABASE,
        "maintenance_database": "postgres",
        "maintenance_role": "postgres",
        "server_version_num": 150020,
        "connection_limit": 0,
        "application_can_login": False,
        "prepared_transactions": 0,
        "sessions": [],
    }
    data.update(updates)
    return json.dumps(data)


def session(**updates):
    row = {
        "pid": 4312,
        "role": "postgres",
        "backend_type": "client backend",
        "state": "idle",
        "application_name": "g5_drain_diag_0123456789",
    }
    row.update(updates)
    return row


def test_snapshot_distinguishes_database_role_prepared_and_session_evidence():
    cases = [
        ({"connection_limit": -1}, "database_connection_limit_not_zero"),
        ({"application_can_login": True}, "application_role_can_login"),
        ({"prepared_transactions": 1}, "prepared_transactions_remain"),
        ({"sessions": [session()]}, "unattributed_sessions_remain"),
    ]
    for update, expected in cases:
        observation = diagnose(parse_snapshot(payload(**update)))
        assert expected in observation["blockers"]
        assert observation["status"] == "blocked"


def test_executor_requires_exact_independently_pinned_identity():
    row = session()
    pin = ExecutorPin(row["pid"], DATABASE, row["role"], row["application_name"])
    snapshot = parse_snapshot(payload(sessions=[row]))

    live = diagnose(snapshot, executor=pin)
    assert live["blockers"] == ["executor_session_live"]
    assert live["sessions"][0]["owner"] == "identified_executor"
    assert live["executor_process_exited"] is False

    exited = diagnose(snapshot, executor=pin, executor_exited=True)
    assert exited["blockers"] == ["executor_session_remains"]
    assert exited["executor_process_exited"] is True
    assert exited["status"] == "blocked"


@pytest.mark.parametrize("change", [
    {"pid": 4313},
    {"role": "unknown_role"},
    {"backend_type": "autovacuum worker"},
    {"application_name": "untrusted-statement-and-secret"},
])
def test_mismatched_executor_identity_is_unattributed_and_redacted(change):
    row = session(**change)
    pin = ExecutorPin(4312, DATABASE, "postgres", "g5_drain_diag_0123456789")
    observation = diagnose(parse_snapshot(payload(sessions=[row])), executor=pin)
    assert observation["blockers"] == ["unattributed_sessions_remain"]
    rendered = json.dumps(observation)
    assert "untrusted-statement-and-secret" not in rendered
    assert "application_name" not in rendered


def test_sql_is_read_only_scoped_and_excludes_statement_text():
    statement = snapshot_sql()
    assert "pg_stat_activity" in statement
    assert "pg_prepared_xacts" in statement
    assert "'query'" not in statement
    assert "query_start" not in statement
    assert "ALTER " not in statement
    assert "pg_terminate_backend" not in statement


@pytest.mark.parametrize("data", [
    {"database": None},
    {"server_version_num": 160000},
    {"connection_limit": True},
    {"prepared_transactions": -1},
    {"application_can_login": 0},
    {"sessions": [{"pid": 1}]},
    {"sessions": [session(), session()]},
    {"maintenance_role": "wrong_role"},
    {"maintenance_database": "target_database"},
    {"database": "other_database"},
])
def test_malformed_or_drifted_observation_fails_closed(data):
    with pytest.raises(DiagnosticError):
        parse_snapshot(payload(**data))


def test_unexpected_identity_is_rejected_before_sql_generation():
    with pytest.raises(DiagnosticError, match="unsafe diagnostic identity"):
        snapshot_sql('game_ci"; DROP DATABASE postgres;--')


def test_cli_refuses_non_hosted_execution(monkeypatch, capsys):
    for key in ("CI", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"):
        monkeypatch.delenv(key, raising=False)
    assert diagnostics.main() == 2
    assert "require GitHub-hosted CI" in capsys.readouterr().err
