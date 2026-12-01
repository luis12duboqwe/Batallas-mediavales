#!/usr/bin/env python3
"""Read-only PG15 session diagnostics using a disposable Docker fixture."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import subprocess
import sys
import time
from uuid import uuid4


DATABASE = "game_migration_ci"
APPLICATION_ROLE = "game_app"
MAINTENANCE_ROLE = "postgres"
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\Z")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}\Z")
OWNER_LABEL = re.compile(r"bm-g5-session-drain-[0-9a-f]{32}\Z")
SAFE_ROLE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}\Z")
DOCKER_SOCKET = "unix:///var/run/docker.sock"
STATES = {
    "active", "idle", "idle in transaction", "idle in transaction (aborted)",
    "fastpath function call", "disabled",
}
BACKEND_TYPES = {
    "client backend", "autovacuum launcher", "autovacuum worker",
    "background writer", "checkpointer",
    "io worker", "logical replication launcher", "parallel worker",
    "startup", "wal sender", "walreceiver", "walwriter",
}


class DiagnosticError(RuntimeError):
    """Diagnostic evidence is missing, malformed, or from the wrong target."""


@dataclass(frozen=True)
class Session:
    pid: int
    role: str | None
    backend_type: str
    state: str
    application_name: str


@dataclass(frozen=True)
class Snapshot:
    database: str
    maintenance_database: str
    maintenance_role: str
    server_version_num: int
    connection_limit: int
    application_can_login: bool
    prepared_transactions: int
    sessions: tuple[Session, ...]


@dataclass(frozen=True)
class ExecutorPin:
    pid: int
    database: str
    role: str
    application_name: str


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise DiagnosticError("unsafe diagnostic identity")
    return '"' + value + '"'


def _count(value, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise DiagnosticError(f"invalid diagnostic {name}")
    return value


def parse_snapshot(payload: str, expected_database: str = DATABASE) -> Snapshot:
    """Parse a single sanitized pg_stat_activity/catalog snapshot."""
    _identifier(expected_database)
    try:
        data = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        raise DiagnosticError("diagnostic snapshot is not valid JSON") from None
    keys = {
        "database", "maintenance_database", "maintenance_role", "server_version_num",
        "connection_limit", "application_can_login", "prepared_transactions", "sessions",
    }
    if not isinstance(data, dict) or set(data) != keys:
        raise DiagnosticError("diagnostic snapshot fields are incomplete or unexpected")
    if data["database"] != expected_database or data["maintenance_database"] != "postgres":
        raise DiagnosticError("diagnostic database identity changed")
    if data["maintenance_role"] != MAINTENANCE_ROLE:
        raise DiagnosticError("diagnostic maintenance role changed")
    version = _count(data["server_version_num"], "server version")
    if not 150000 <= version < 160000:
        raise DiagnosticError("diagnostic server is not PostgreSQL 15")
    limit = _count(data["connection_limit"], "connection limit", minimum=-1)
    if type(data["application_can_login"]) is not bool:
        raise DiagnosticError("diagnostic application role state is invalid")
    prepared = _count(data["prepared_transactions"], "prepared transaction count")
    if not isinstance(data["sessions"], list):
        raise DiagnosticError("diagnostic sessions are invalid")
    sessions = []
    seen_pids = set()
    for row in data["sessions"]:
        if not isinstance(row, dict) or set(row) != {
            "pid", "role", "backend_type", "state", "application_name",
        }:
            raise DiagnosticError("diagnostic session fields are incomplete")
        pid = _count(row["pid"], "session pid", minimum=1)
        if pid in seen_pids:
            raise DiagnosticError("duplicate diagnostic session pid")
        seen_pids.add(pid)
        role = row["role"]
        if role is not None and (not isinstance(role, str) or len(role) > 63):
            raise DiagnosticError("diagnostic session role is invalid")
        backend_type = row["backend_type"]
        state = row["state"]
        app_name = row["application_name"]
        if not isinstance(backend_type, str) or len(backend_type) > 64:
            raise DiagnosticError("diagnostic backend type is invalid")
        if state is not None and (not isinstance(state, str) or len(state) > 64):
            raise DiagnosticError("diagnostic session state is invalid")
        if not isinstance(app_name, str) or len(app_name) > 128:
            raise DiagnosticError("diagnostic application name is invalid")
        sessions.append(Session(
            pid=pid,
            role=role,
            backend_type=backend_type,
            state=state or "unknown",
            application_name=app_name,
        ))
    return Snapshot(
        database=expected_database,
        maintenance_database="postgres",
        maintenance_role=MAINTENANCE_ROLE,
        server_version_num=version,
        connection_limit=limit,
        application_can_login=data["application_can_login"],
        prepared_transactions=prepared,
        sessions=tuple(sessions),
    )


def diagnose(snapshot: Snapshot, *, executor: ExecutorPin | None = None,
             executor_exited: bool = False) -> dict:
    """Describe blockers without exposing query text or arbitrary app names."""
    blockers = []
    if snapshot.connection_limit != 0:
        blockers.append("database_connection_limit_not_zero")
    if snapshot.application_can_login:
        blockers.append("application_role_can_login")
    if snapshot.prepared_transactions:
        blockers.append("prepared_transactions_remain")

    summaries = []
    for session in snapshot.sessions:
        identified = bool(
            executor is not None
            and session.pid == executor.pid
            and snapshot.database == executor.database
            and session.role == executor.role
            and session.backend_type == "client backend"
            and session.application_name == executor.application_name
        )
        if identified:
            owner = "identified_executor"
            blockers.append(
                "executor_session_remains" if executor_exited else "executor_session_live"
            )
        else:
            owner = "unattributed"
            blockers.append("unattributed_sessions_remain")
        summaries.append({
            "pid": session.pid,
            "role": session.role if session.role and SAFE_ROLE.fullmatch(session.role) else "other",
            "backend_type": session.backend_type if session.backend_type in BACKEND_TYPES else "other",
            "state": session.state if session.state in STATES else "other",
            "owner": owner,
        })

    return {
        "status": "blocked" if blockers else "observed_clear",
        "blockers": sorted(set(blockers)),
        "database_connection_limit": snapshot.connection_limit,
        "application_role_can_login": snapshot.application_can_login,
        "prepared_transaction_count": snapshot.prepared_transactions,
        "session_count": len(snapshot.sessions),
        "sessions": summaries,
        "executor_process_exited": bool(executor is not None and executor_exited),
    }


def snapshot_sql(database: str = DATABASE) -> str:
    """Build a bounded read-only query; it deliberately omits query text."""
    _identifier(database)
    return (
        "SELECT json_build_object("
        f"'database','{database}',"
        "'maintenance_database',current_database(),"
        "'maintenance_role',current_user,"
        "'server_version_num',current_setting('server_version_num')::integer,"
        f"'connection_limit',(SELECT datconnlimit FROM pg_database WHERE datname='{database}'),"
        f"'application_can_login',(SELECT rolcanlogin FROM pg_roles WHERE rolname='{APPLICATION_ROLE}'),"
        f"'prepared_transactions',(SELECT count(*)::integer FROM pg_prepared_xacts WHERE database='{database}'),"
        "'sessions',(SELECT coalesce(json_agg(json_build_object("
        "'pid',pid,'role',usename,'backend_type',backend_type,'state',state,"
        "'application_name',application_name) ORDER BY pid),'[]'::json) "
        f"FROM pg_stat_activity WHERE datname='{database}' AND pid<>pg_backend_pid())"
        ");"
    )


def _run(args: list[str], *, timeout: int = 45, check: bool = True):
    result = subprocess.run(
        docker_command(args), env=docker_env(), capture_output=True, text=True,
        timeout=timeout, check=False,
    )
    if check and result.returncode:
        raise DiagnosticError(f"isolated PG15 command returned {result.returncode}")
    return result


def docker_command(args: list[str]) -> list[str]:
    return ["docker", "--host", DOCKER_SOCKET, *args]


def docker_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in tuple(env):
        if key.startswith("DOCKER_"):
            env.pop(key)
    return env


def validate_container_id(value: str) -> str:
    container_id = value.strip()
    if not CONTAINER_ID.fullmatch(container_id):
        raise DiagnosticError("Docker did not return a full container identity")
    return container_id


def _inspect_fields(payload: str, container_id: str, owner_label: str) -> tuple[dict, dict, dict]:
    validate_container_id(container_id)
    if not OWNER_LABEL.fullmatch(owner_label):
        raise DiagnosticError("unsafe diagnostic owner label")
    try:
        rows = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        raise DiagnosticError("Docker container inspection is invalid") from None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise DiagnosticError("Docker container inspection is ambiguous")
    row = rows[0]
    config = row.get("Config")
    host = row.get("HostConfig")
    labels = config.get("Labels") if isinstance(config, dict) else None
    if (row.get("Id") != container_id or not isinstance(labels, dict)
            or labels.get("medievol.g5.session-drain") != owner_label):
        raise DiagnosticError("Docker container ownership identity changed")
    if not isinstance(host, dict):
        raise DiagnosticError("Docker container isolation evidence is missing")
    return row, host, labels


def validate_container_inspect(payload: str, container_id: str, owner_label: str) -> None:
    _, host, _ = _inspect_fields(payload, container_id, owner_label)
    if host.get("NetworkMode") != "none":
        raise DiagnosticError("diagnostic container is not isolated from networks")
    if host.get("PortBindings") not in (None, {}):
        raise DiagnosticError("diagnostic container has published ports")


def cleanup_owned_container(container_id: str, owner_label: str) -> bool:
    """Remove only the exact pinned container with its original unique label."""
    validate_container_id(container_id)
    if not OWNER_LABEL.fullmatch(owner_label):
        raise DiagnosticError("unsafe diagnostic owner label")
    inspected = _run(["inspect", "--type", "container", container_id], check=False)
    if inspected.returncode != 0:
        return False
    try:
        _inspect_fields(inspected.stdout, container_id, owner_label)
    except DiagnosticError:
        return False
    removed = _run(["rm", "-f", container_id], check=False)
    return removed.returncode == 0


class IsolatedAdmin:
    def __init__(self, container: str):
        if not CONTAINER_ID.fullmatch(container):
            raise DiagnosticError("unsafe pinned container identity")
        self.container = container

    def sql(self, statement: str, database: str = "postgres") -> str:
        return _run([
            "exec", self.container, "psql", "-X", "-v", "ON_ERROR_STOP=1",
            "-U", MAINTENANCE_ROLE, "-d", database, "-Atqc", statement,
        ]).stdout.strip()

    def snapshot(self) -> Snapshot:
        return parse_snapshot(self.sql(snapshot_sql()), DATABASE)


def _wait_for_postmaster(admin: IsolatedAdmin) -> None:
    for _ in range(80):
        ready = _run(
            ["exec", admin.container, "pg_isready", "-U", MAINTENANCE_ROLE],
            check=False,
        )
        final = _run([
            "exec", admin.container, "psql", "-X", "-U", MAINTENANCE_ROLE,
            "-d", "postgres", "-Atqc", "SHOW listen_addresses;",
        ], check=False) if ready.returncode == 0 else None
        if final is not None and final.returncode == 0 and final.stdout.strip() == "*":
            return
        time.sleep(0.25)
    raise DiagnosticError("isolated PG15 final postmaster did not become ready")


def _pin_executor(snapshot: Snapshot, app_name: str) -> ExecutorPin:
    matches = [
        session for session in snapshot.sessions
        if session.application_name == app_name
    ]
    if (len(matches) != 1 or matches[0].role != MAINTENANCE_ROLE
            or matches[0].backend_type != "client backend"):
        raise DiagnosticError("maintenance executor session could not be pinned exactly")
    return ExecutorPin(matches[0].pid, DATABASE, MAINTENANCE_ROLE, app_name)


def observe_owned_executor(admin: IsolatedAdmin, app_name: str):
    """Keep the owned psql session open until its live identity is observed."""
    if not re.fullmatch(r"g5_drain_diag_[0-9a-f]{32}", app_name):
        raise DiagnosticError("invalid executor application identity")
    statement = (
        f"SELECT set_config('application_name','{app_name}',false);"
        "CREATE TABLE public.drain_probe(id integer PRIMARY KEY);"
        "INSERT INTO public.drain_probe VALUES (1);"
        "SELECT pg_backend_pid();"
    )
    process = subprocess.Popen(
        docker_command([
            "exec", "-i", admin.container, "psql", "-X", "-v", "ON_ERROR_STOP=1",
            "-U", MAINTENANCE_ROLE, "-d", DATABASE, "-Atq",
        ]),
        env=docker_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    active_snapshot = None
    pin = None
    try:
        process.stdin.write(statement + "\\n")
        process.stdin.flush()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise DiagnosticError("maintenance executor exited before observation")
            candidate = admin.snapshot()
            if any(row.application_name == app_name for row in candidate.sessions):
                active_snapshot = candidate
                pin = _pin_executor(candidate, app_name)
                break
            time.sleep(0.05)
        if pin is None:
            raise DiagnosticError("maintenance executor observation timed out")
        # The session is held by the open pipe, not a fixed SQL sleep.
        stdout, _ = process.communicate(input="\\\\q\\n", timeout=15)
        if process.returncode != 0:
            raise DiagnosticError("synthetic maintenance executor failed")
        pids = [int(line) for line in stdout.splitlines() if line.isdecimal()]
        if pids != [pin.pid]:
            raise DiagnosticError("maintenance executor pid evidence is ambiguous")
        return active_snapshot, pin
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DiagnosticError("synthetic maintenance executor handshake failed") from None
    finally:
        if process.poll() is None:
            # Only terminate the Popen process we own; the isolated fixture is
            # removed by its exact pinned identity in rehearse's finalizer.
            process.kill()
            process.communicate()


def rehearse() -> dict:
    """Run synthetic DDL and adversarial observations in isolated PG15."""
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("CI") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise DiagnosticError("PG15 session diagnostics require GitHub-hosted CI")
    project = "bm-g5-session-drain-" + uuid4().hex
    owner_label = project
    container_id = None
    try:
        launched = _run([
            "run", "--rm", "-d", "--network", "none",
            "--label", "medievol.g5.session-drain=" + owner_label,
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            "postgres:15-alpine", "-c", "max_prepared_transactions=4",
        ], timeout=90)
        container_id = validate_container_id(launched.stdout)
        inspected = _run(["inspect", "--type", "container", container_id])
        validate_container_inspect(inspected.stdout, container_id, owner_label)
        admin = IsolatedAdmin(container_id)
        _wait_for_postmaster(admin)
        admin.sql(f"CREATE ROLE {APPLICATION_ROLE} LOGIN NOINHERIT;")
        admin.sql(f"CREATE DATABASE {DATABASE};")
        admin.sql(f"ALTER DATABASE {DATABASE} CONNECTION LIMIT 0;")
        admin.sql(f"ALTER ROLE {APPLICATION_ROLE} NOLOGIN;")
        baseline = diagnose(admin.snapshot())
        if baseline["status"] != "observed_clear":
            raise DiagnosticError("fenced baseline contains an unexpected blocker")

        app_name = "g5_drain_diag_" + uuid4().hex
        active_snapshot, pin = observe_owned_executor(admin, app_name)
        live = diagnose(active_snapshot, executor=pin)

        after_exit = []
        for _ in range(4):
            observed = diagnose(admin.snapshot(), executor=pin, executor_exited=True)
            after_exit.append(observed)
            if observed["session_count"] == 0:
                break
            time.sleep(0.025)

        prepared_id = "g5diag_" + uuid4().hex[:20]
        admin.sql(
            "BEGIN; INSERT INTO public.drain_probe VALUES (2); "
            f"PREPARE TRANSACTION '{prepared_id}';",
            DATABASE,
        )
        prepared = diagnose(admin.snapshot(), executor=pin, executor_exited=True)
        admin.sql(f"ROLLBACK PREPARED '{prepared_id}';", DATABASE)

        admin.sql(f"ALTER ROLE {APPLICATION_ROLE} LOGIN;")
        role_drift = diagnose(admin.snapshot(), executor=pin, executor_exited=True)
        admin.sql(f"ALTER ROLE {APPLICATION_ROLE} NOLOGIN;")
        admin.sql(f"ALTER DATABASE {DATABASE} CONNECTION LIMIT -1;")
        limit_drift = diagnose(admin.snapshot(), executor=pin, executor_exited=True)
        admin.sql(f"ALTER DATABASE {DATABASE} CONNECTION LIMIT 0;")

        if live is None or live["status"] != "blocked":
            raise DiagnosticError("active executor was not observed as a blocker")
        if "prepared_transactions_remain" not in prepared["blockers"]:
            raise DiagnosticError("prepared transaction was not identified")
        if "application_role_can_login" not in role_drift["blockers"]:
            raise DiagnosticError("application role drift was not identified")
        if "database_connection_limit_not_zero" not in limit_drift["blockers"]:
            raise DiagnosticError("database connection-limit drift was not identified")
        final_snapshot = admin.snapshot()
        final = diagnose(final_snapshot)
        return {
            "server_version_num": final_snapshot.server_version_num,
            "baseline": baseline,
            "live_executor": live,
            "after_executor_exit": after_exit,
            "prepared_transaction": prepared,
            "role_drift": role_drift,
            "database_limit_drift": limit_drift,
            "final": final,
            "strict_fence_changed": False,
        }
    finally:
        if container_id is not None:
            cleanup_owned_container(container_id, owner_label)


def main() -> int:
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("CI") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        print("PG15 session diagnostics require GitHub-hosted CI", file=sys.stderr)
        return 2
    try:
        print(json.dumps(rehearse(), sort_keys=True))
    except (DiagnosticError, subprocess.TimeoutExpired):
        print("isolated PG15 session diagnostics failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
