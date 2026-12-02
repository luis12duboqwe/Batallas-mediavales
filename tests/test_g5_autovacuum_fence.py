"""Offline adversarial tests for the isolated autovacuum evidence adapter."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops import ci_g5_autovacuum_fence as lab
from ops.g5_pg15_writer_fence import FenceError, Pg15FenceTarget, Pg15PersistentFence


def snapshot(sessions=None, **updates):
    return dict(
        database=lab.DATABASE, maintenance_database="postgres",
        maintenance_role="postgres", server_version_num=150020,
        connection_limit=0, application_can_login=False,
        prepared_transactions=0, sessions=sessions or [],
    ) | updates


def worker(**updates):
    return dict(pid=4312, role=None, backend_type="autovacuum worker",
                state="active", application_name="") | updates


@pytest.mark.parametrize("gate", [0, 1])
def test_original_strict_gate_is_preserved(gate):
    calls = []
    def query(statement):
        calls.append(statement)
        if "'gate'" in statement:
            return json.dumps({"gate": gate, "snapshot": snapshot([worker()] if gate == 0 else [])})
        return "1"
    session = lab.ObservedSession(SimpleNamespace(sql=query))
    target = Pg15FenceTarget(lab.DATABASE, lab.APPLICATION_ROLE, lab.MAINTENANCE_ROLE)
    fence = Pg15PersistentFence(target, session)
    if gate == 0:
        with pytest.raises(FenceError, match="writer fence is not closed"):
            fence.assert_closed()
        lab.require_autovacuum_rejection(session.observation, 4312)
    else:
        fence.assert_closed()
        assert session.observation["status"] == "observed_clear"
    assert len(calls) == 2
    assert "pg_stat_activity" in calls[-1] and "pg_prepared_xacts" in calls[-1]
    assert "pg_terminate_backend" not in calls[-1]
    with pytest.raises(lab.DiagnosticError, match="cannot execute"):
        session.execute_committed("ALTER ROLE game_app LOGIN;")


@pytest.mark.parametrize("rows,updates,pid", [
    ([], {}, 4312),
    ([worker(pid=4313)], {}, 4312),
    ([worker(backend_type="client backend")], {}, 4312),
    ([worker(), worker(pid=4313)], {}, 4312),
    ([worker()], {"connection_limit": -1}, 4312),
    ([worker()], {"application_can_login": True}, 4312),
    ([worker()], {"prepared_transactions": 1}, 4312),
    ([worker()], {}, True),
])
def test_other_failures_never_count_as_autovacuum_rejection(rows, updates, pid):
    observation = lab.diagnose(lab.parse_snapshot(json.dumps(snapshot(rows, **updates))))
    with pytest.raises(lab.DiagnosticError):
        lab.require_autovacuum_rejection(observation, pid)


@pytest.mark.parametrize("gate", [True, None, 2, "0"])
def test_ambiguous_scalar_cannot_authorize_gate(gate):
    def query(statement):
        if "'gate'" in statement:
            return json.dumps({"gate": gate, "snapshot": snapshot()})
        return "1"
    session = lab.ObservedSession(SimpleNamespace(sql=query))
    fence = Pg15PersistentFence(
        Pg15FenceTarget(lab.DATABASE, lab.APPLICATION_ROLE, lab.MAINTENANCE_ROLE), session,
    )
    with pytest.raises(FenceError, match="statement failed"):
        fence.assert_closed()


def test_refuses_local_execution_without_touching_docker(monkeypatch):
    for key in ("CI", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(lab, "_run", lambda *a, **k: pytest.fail("unexpected Docker invocation"))
    with pytest.raises(lab.DiagnosticError, match="GitHub-hosted CI"):
        lab.rehearse()


def test_observation_timeout_is_failure_not_a_pass(monkeypatch):
    clock = iter([0, 2])
    monkeypatch.setattr(lab.time, "monotonic", lambda: next(clock))
    with pytest.raises(lab.DiagnosticError, match="not observed"):
        lab._observe_until(lambda: False, "worker", timeout=1)
