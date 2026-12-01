"""Offline evidence classification for the G5 PG15 session diagnostic."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops.ci_g5_session_drain_diagnostics import (
    DATABASE,
    DiagnosticError,
    ExecutorPin,
    docker_command,
    docker_env,
    cleanup_owned_container,
    diagnose,
    parse_snapshot,
    snapshot_sql,
    validate_container_id,
    validate_container_inspect,
)
from ops import ci_g5_session_drain_diagnostics as diagnostics
from ops.g5_pg15_writer_fence import FenceError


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


def test_rehearse_refuses_local_execution_before_any_docker_call(monkeypatch):
    for key in ("CI", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        diagnostics, "_run",
        lambda *args, **kwargs: pytest.fail("Docker must not be invoked outside hosted CI"),
    )
    with pytest.raises(DiagnosticError, match="GitHub-hosted CI"):
        diagnostics.rehearse()


@pytest.mark.parametrize("launch_result", ["timeout", "short_id"])
def test_uncertain_or_unpinned_launch_is_never_cleaned_by_name(
    monkeypatch, launch_result,
):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if launch_result == "timeout":
            raise diagnostics.subprocess.TimeoutExpired("docker run", 90)
        return SimpleNamespace(returncode=0, stdout="short-container-id", stderr="")

    monkeypatch.setattr(diagnostics, "_run", fake_run)
    if launch_result == "timeout":
        with pytest.raises(diagnostics.subprocess.TimeoutExpired):
            diagnostics.rehearse()
    else:
        with pytest.raises(DiagnosticError, match="full container identity"):
            diagnostics.rehearse()
    assert len(calls) == 1
    assert calls[0][0] == "run"
    assert not any("rm" in call for call in calls)
    assert not any("inspect" in call for call in calls)


def test_docker_invocations_pin_local_socket_and_strip_remote_context(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote.invalid:2376")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote-context")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/tmp/remote-certs")
    monkeypatch.setenv("DOCKER_CONFIG", "/tmp/remote-config")

    assert docker_command(["ps"]) == [
        "docker", "--host", "unix:///var/run/docker.sock", "ps",
    ]
    env = docker_env()
    assert not any(key.startswith("DOCKER_") for key in env)
    assert "PATH" in env


OWNER_LABEL = "bm-g5-session-drain-" + "1" * 32


def container_inspect(*, container_id="a" * 64, label=OWNER_LABEL,
                      network="none", ports=None):
    return json.dumps([{
        "Id": container_id,
        "Config": {"Labels": {"medievol.g5.session-drain": label}},
        "HostConfig": {"NetworkMode": network, "PortBindings": ports},
    }])


def test_container_id_must_be_full_and_exact():
    assert validate_container_id("a" * 64 + "\n") == "a" * 64
    for invalid in ("a" * 12, "A" * 64, "a" * 64 + "\nextra", ""):
        with pytest.raises(DiagnosticError):
            validate_container_id(invalid)


@pytest.mark.parametrize("payload", [
    container_inspect(label="bm-g5-session-drain-" + "2" * 32),
    container_inspect(container_id="b" * 64),
])
def test_wrong_owner_label_or_inspected_id_refuses_and_never_cleans(
    monkeypatch, payload,
):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=payload)

    monkeypatch.setattr(diagnostics, "_run", fake_run)
    assert cleanup_owned_container("a" * 64, OWNER_LABEL) is False
    assert calls == [["inspect", "--type", "container", "a" * 64]]


@pytest.mark.parametrize("network,ports", [
    ("bridge", None),
    ("none", {"5432/tcp": [{"HostPort": "5432"}]}),
])
def test_wrong_network_or_published_ports_fail_isolation_validation(network, ports):
    with pytest.raises(DiagnosticError):
        validate_container_inspect(
            container_inspect(network=network, ports=ports), "a" * 64, OWNER_LABEL,
        )


def test_owned_cleanup_uses_only_exact_verified_container_id(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0,
                stdout=container_inspect(),
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(diagnostics, "_run", fake_run)
    assert cleanup_owned_container("a" * 64, OWNER_LABEL) is True
    assert calls == [
        ["inspect", "--type", "container", "a" * 64],
        ["rm", "-f", "a" * 64],
    ]


def test_docker_runner_passes_only_local_socket_and_sanitized_environment(
    monkeypatch,
):
    monkeypatch.setenv("DOCKER_HOST", "tcp://remote.invalid:2376")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote-context")
    observed = {}

    def fake_run(command, **kwargs):
        observed["command"] = command
        observed["env"] = kwargs["env"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(diagnostics.subprocess, "run", fake_run)
    diagnostics._run(["ps"], check=False)
    assert observed["command"] == docker_command(["ps"])
    assert observed["command"][1:3] == ["--host", "unix:///var/run/docker.sock"]
    assert not any(key.startswith("DOCKER_") for key in observed["env"])


def test_source_restore_reports_read_only_diagnostics_without_swallowing_fence_error(
    monkeypatch, capsys,
):
    from ops.ci_g5_multiwriter_source_restore import SourceRestorePort

    sql_calls = []
    admin = SimpleNamespace(sql=lambda statement, database=DATABASE: (
        sql_calls.append(statement) or payload(
            application_can_login=True,
            sessions=[session(application_name="arbitrary-statement-secret")],
        )
    ))

    def fail_closed():
        raise FenceError("strict fence rejected")

    port = object.__new__(SourceRestorePort)
    port.prep = SimpleNamespace(admin=admin, verify_drain=fail_closed)
    with pytest.raises(FenceError, match="strict fence rejected"):
        port.verify_drain()

    output = capsys.readouterr().err
    assert '"application_role_can_login"' in output
    assert '"unattributed_sessions_remain"' in output
    assert "arbitrary-statement-secret" not in output
    assert len(sql_calls) == 1
    assert "pg_stat_activity" in sql_calls[0]
    assert "pg_terminate_backend" not in sql_calls[0]


def test_source_identity_observation_preserves_original_fence_failure(monkeypatch, capsys):
    from ops import ci_g5_multiwriter_source_restore as source
    failure = FenceError("strict source fence rejected")
    calls = []
    def observe(prep):
        calls.append("observe")
        raise failure
    def sql(statement):
        calls.append(statement)
        return payload(application_can_login=True)
    monkeypatch.setattr(source, "observe_source", observe)
    port = object.__new__(source.SourceRestorePort)
    port.prep = SimpleNamespace(admin=SimpleNamespace(sql=sql))
    with pytest.raises(FenceError) as error:
        port.check_source()
    assert error.value is failure
    assert len(calls) == 2 and calls[0] == "observe"
    assert "pg_stat_activity" in calls[1]
    assert "pg_terminate_backend" not in calls[1]
    assert '"application_role_can_login"' in capsys.readouterr().err


def test_executor_handshake_holds_input_until_exact_observation(monkeypatch):
    from types import SimpleNamespace
    app_name = "g5_drain_diag_" + "a"*32
    events = []
    session = SimpleNamespace(application_name=app_name, role=diagnostics.MAINTENANCE_ROLE,
                              backend_type="client backend", pid=42)
    live = SimpleNamespace(sessions=[session])
    class Process:
        returncode = None
        stdin = SimpleNamespace(write=lambda value: events.append(("write", value)),
                                flush=lambda: events.append(("flush", None)))
        def poll(self):
            return self.returncode
        def communicate(self, input=None, timeout=None):
            events.append(("communicate", input))
            self.returncode = 0
            return ("42\n", "")
        def kill(self):
            pytest.fail("observed owned executor should exit normally")
    process = Process()
    monkeypatch.setattr(diagnostics.subprocess, "Popen", lambda *a, **k: process)
    def snapshot():
        events.append(("snapshot", None))
        assert process.returncode is None
        return live
    observed, pin = diagnostics.observe_owned_executor(
        SimpleNamespace(container="a"*64, snapshot=snapshot), app_name)
    assert observed is live and pin.pid == 42
    assert [entry[0] for entry in events] == ["write", "flush", "snapshot", "communicate"]
    assert events[-1][1] == "\\q\n"


@pytest.mark.parametrize("gate", [0, 1])
def test_same_statement_diagnostic_preserves_strict_gate(gate, capsys):
    from ops.ci_g5_multiwriter_source_restore import _ObservedFenceSession
    from ops.g5_pg15_writer_fence import Pg15PersistentFence, Pg15FenceTarget
    calls = []
    def query(statement):
        calls.append(statement)
        if "json_build_object('gate'" in statement:
            return json.dumps({"gate": gate, "snapshot": json.loads(payload(
                sessions=[session(application_name="secret-never-log")] if gate == 0 else []
            ))})
        return "1"
    target = Pg15FenceTarget(DATABASE, diagnostics.APPLICATION_ROLE,
                             diagnostics.MAINTENANCE_ROLE)
    original = SimpleNamespace(query_fresh=query)
    observed = _ObservedFenceSession(original, target)
    fence = Pg15PersistentFence(target, observed)
    if gate == 0:
        with pytest.raises(FenceError, match="writer fence is not closed"):
            fence.assert_closed()
    else:
        fence.assert_closed()
    assert len(calls) == 2
    assert observed.statement.rstrip(";") in calls[1]
    assert "pg_stat_activity" in calls[1] and "pg_terminate_backend" not in calls[1]
    output = capsys.readouterr().err
    assert "secret-never-log" not in output
    assert ("unattributed_sessions_remain" in output) == (gate == 0)


def test_same_statement_diagnostic_rejects_ambiguous_result():
    from ops.ci_g5_multiwriter_source_restore import _ObservedFenceSession
    from ops.g5_pg15_writer_fence import Pg15FenceTarget
    target = Pg15FenceTarget(DATABASE, diagnostics.APPLICATION_ROLE,
                             diagnostics.MAINTENANCE_ROLE)
    observed = _ObservedFenceSession(SimpleNamespace(
        query_fresh=lambda _: '{"gate":true,"snapshot":{}}'), target)
    with pytest.raises(FenceError, match="ambiguous"):
        observed.query_fresh(observed.statement)
