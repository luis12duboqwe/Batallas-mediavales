"""Disposable PG15 autovacuum adversary for the unchanged G5 fence.

No live adapter. No retries of a rejected gate, cancellation of autovacuum,
or changes to a real server. Observation after rejection is a distinct,
synthetic maintenance-completion test, not authority to resume a cutover.
"""
from __future__ import annotations

import json
import os
import sys
import time
from uuid import uuid4

from ops.ci_g5_session_drain_diagnostics import (
    APPLICATION_ROLE, DATABASE, MAINTENANCE_ROLE, DiagnosticError,
    IsolatedAdmin, _run, _wait_for_postmaster, cleanup_owned_container,
    diagnose, parse_snapshot, snapshot_sql, validate_container_id,
    validate_container_inspect,
)
from ops.g5_pg15_writer_fence import FenceError, Pg15FenceTarget, Pg15PersistentFence


class ObservedSession:
    """Return the original strict scalar and record its same-statement evidence."""

    def __init__(self, admin):
        self.admin = admin
        self.observation = None

    def query_fresh(self, statement):
        if "AND NOT EXISTS (SELECT 1 FROM pg_stat_activity " not in statement:
            return self.admin.sql(statement)
        if not statement.startswith("SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_database "):
            raise DiagnosticError("unexpected strict gate shape")
        combined = (
            "SELECT json_build_object('gate',(" + statement.rstrip(";")
            + "), 'snapshot',(" + snapshot_sql().rstrip(";") + "));"
        )
        result = json.loads(self.admin.sql(combined))
        if (not isinstance(result, dict) or set(result) != {"gate", "snapshot"}
                or type(result["gate"]) is not int or result["gate"] not in (0, 1)):
            raise DiagnosticError("ambiguous strict gate evidence")
        self.observation = diagnose(parse_snapshot(json.dumps(result["snapshot"])))
        return str(result["gate"])

    def execute_committed(self, statement):
        raise DiagnosticError("observation adapter cannot execute mutations")


def require_autovacuum_rejection(observation, expected_pid):
    """Only a real worker with all other gate predicates closed counts."""
    if not isinstance(observation, dict):
        raise DiagnosticError("same-statement observation missing")
    if (observation.get("status") != "blocked"
            or observation.get("blockers") != ["unattributed_sessions_remain"]
            or observation.get("database_connection_limit") != 0
            or observation.get("application_role_can_login") is not False
            or observation.get("prepared_transaction_count") != 0):
        raise DiagnosticError("rejection not attributable solely to vacuum")
    sessions = observation.get("sessions", [])
    if (type(expected_pid) is not int or expected_pid <= 0
            or len(sessions) != 1 or observation.get("session_count") != 1
            or sessions[0].get("pid") != expected_pid
            or sessions[0].get("backend_type") != "autovacuum worker"
            or sessions[0].get("owner") != "unattributed"):
        raise DiagnosticError("real autovacuum-only rejection not observed")


def _observe_until(probe, label, *, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.1)
    raise DiagnosticError(label + " not observed before deadline")


def rehearse():
    if (os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("CI") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise DiagnosticError("autovacuum rehearsal requires GitHub-hosted CI")
    owner = "bm-g5-session-drain-" + uuid4().hex
    container_id = None
    try:
        launched = _run([
            "run", "--rm", "-d", "--network", "none",
            "--label", "medievol.g5.session-drain=" + owner,
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            "postgres:15-alpine", "-c", "autovacuum=on",
            "-c", "autovacuum_naptime=1s",
            "-c", "autovacuum_max_workers=1",
        ], timeout=90)
        container_id = validate_container_id(launched.stdout)
        inspected = _run(["inspect", "--type", "container", container_id])
        validate_container_inspect(inspected.stdout, container_id, owner)
        admin = IsolatedAdmin(container_id)
        _wait_for_postmaster(admin)
        if admin.sql("SHOW autovacuum;") != "on":
            raise DiagnosticError("real autovacuum must remain enabled")
        admin.sql(f"CREATE ROLE {APPLICATION_ROLE} LOGIN NOINHERIT;")
        admin.sql(f"CREATE DATABASE {DATABASE};")
        # Generate bounded dead tuples with the table's ordinary vacuum held off
        # until the fence predicates are set. Cost throttling makes the real
        # worker observable; no fake PID, sleep query, or backend termination.
        admin.sql(
            "CREATE TABLE public.vacuum_probe(id integer, payload text) WITH ("
            "autovacuum_enabled=false, autovacuum_vacuum_threshold=1, "
            "autovacuum_vacuum_scale_factor=0, autovacuum_vacuum_insert_threshold=-1, "
            "autovacuum_analyze_threshold=1000000, "
            "autovacuum_vacuum_cost_limit=1, autovacuum_vacuum_cost_delay=20);",
            DATABASE,
        )
        admin.sql(
            "INSERT INTO public.vacuum_probe SELECT i, repeat('x',1000) "
            "FROM generate_series(1,4096) AS i;", DATABASE,
        )
        admin.sql("DELETE FROM public.vacuum_probe WHERE id % 2 = 0;", DATABASE)
        table_oid = admin.sql("SELECT 'public.vacuum_probe'::regclass::oid;", DATABASE)
        if not table_oid.isdecimal() or int(table_oid) <= 0:
            raise DiagnosticError("invalid synthetic table identity")
        admin.sql(f"ALTER DATABASE {DATABASE} CONNECTION LIMIT 0;")
        admin.sql(f"ALTER ROLE {APPLICATION_ROLE} NOLOGIN;")
        # Verify a clean fence once before the adversary is introduced.
        first = ObservedSession(admin)
        target = Pg15FenceTarget(DATABASE, APPLICATION_ROLE, MAINTENANCE_ROLE)
        Pg15PersistentFence(target, first).assert_closed()
        admin.sql(
            "ALTER TABLE public.vacuum_probe SET (autovacuum_enabled=true);", DATABASE,
        )
        def real_worker():
            value = admin.sql(
                "SELECT COALESCE(min(p.pid),0) FROM pg_stat_progress_vacuum p "
                "JOIN pg_stat_activity a ON a.pid=p.pid "
                f"WHERE p.datname='{DATABASE}' AND p.relid={table_oid} "
                "AND a.backend_type='autovacuum worker';"
            )
            if not value.isdecimal():
                raise DiagnosticError("invalid worker identity")
            return int(value)
        worker_pid = _observe_until(real_worker, "real autovacuum worker")
        observed = ObservedSession(admin)
        try:
            Pg15PersistentFence(target, observed).assert_closed()
        except FenceError as error:
            if str(error) != "PostgreSQL writer fence is not closed or sessions remain":
                raise DiagnosticError("unexpected fence error") from None
        else:
            raise DiagnosticError("strict fence accepted active autovacuum")
        require_autovacuum_rejection(observed.observation, worker_pid)
        # This is a separate diagnostic phase after the synthetic rejection.
        # Wait only for evidence of completed maintenance, never retry the
        # rejected gate or cancel the worker.
        def completed():
            return admin.sql(
                "SELECT CASE WHEN autovacuum_count > 0 AND n_dead_tup = 0 "
                "THEN 1 ELSE 0 END FROM pg_stat_user_tables "
                "WHERE schemaname='public' AND relname='vacuum_probe';", DATABASE,
            ) == "1"
        _observe_until(completed, "completed ordinary autovacuum")
        _observe_until(
            lambda: diagnose(admin.snapshot())["status"] == "observed_clear",
            "post-maintenance clear observation",
        )
        final = ObservedSession(admin)
        Pg15PersistentFence(target, final).assert_closed()
        if final.observation is None or final.observation["status"] != "observed_clear":
            raise DiagnosticError("final gate lacks clear same-statement evidence")
        return {
            "autovacuum_enabled": True,
            "initial_gate_passed": True,
            "active_worker_gate_rejected": True,
            "rejection": observed.observation,
            "maintenance_completed": True,
            "separate_final_gate_passed": True,
            "production_authorized": False,
        }
    finally:
        if container_id is not None:
            if not cleanup_owned_container(container_id, owner):
                raise DiagnosticError("isolated autovacuum fixture cleanup uncertain")


def main():
    try:
        print(json.dumps(rehearse(), sort_keys=True))
    except (DiagnosticError, FenceError):
        print("isolated autovacuum fence rehearsal failed; no authorization", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
