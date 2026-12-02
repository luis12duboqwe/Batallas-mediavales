"""Same-source PG15 rollback experiment for the isolated multiwriter fixture only.

The maintenance mutation is synthetic, not an actual Alembic release. No
production adapter, privileged-host exclusion, commit/reopen or RPO claim.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys

from ops.ci_g5_actual_migration import ADMIN, DATABASE
from ops.ci_g5_actual_multiwriter import Preparation, probe
from ops.ci_g5_full_schema_restore import canonical_schema
from ops.ci_g5_catalog_equivalence import split_catalog, index_metadata, extension_inventory
from ops.g5_catalog_equivalence import _query, compare_predicates
from types import SimpleNamespace
from ops.ci_g5_integrated_runtime import binary
from ops.ci_g5_multiwriter_lifecycle import (
    PinnedBackup, observe_source, assert_same_source, require_hosted,
)
from ops.g5_adoption_observer import _schema_fingerprint
from ops.g5_cutover_lifecycle import G5Lifecycle, MigrationRejected, RecoveryRequired
from ops.g5_cutover_prepare import BackupReceipt
from ops.g5_cutover_state import CutoverStore, Phase, StateError
from ops.g5_pg15_writer_fence import FenceError
from ops.ci_g5_session_drain_diagnostics import diagnose, parse_snapshot, snapshot_sql


def expect(ok, message):
    if not ok:
        raise StateError(message)


def quote(name):
    expect(isinstance(name, str) and name and "\x00" not in name, "invalid catalog name")
    return '"' + name.replace('"', '""') + '"'


def classify_restored(before, after, *, source_predicate=None, restored_predicate=None,
                      source_index=None, restored_index=None):
    """Report exact recovery or only the already-known catalog discrepancy.

    Even the known mismatch is NEVER accepted by verify_previous_readonly.
    """
    expect(set(before) == set(after) == {"catalog", "hash", "rows", "sequences", "database", "namespace"},
           "incomplete source inventory")
    expect(all(before[k] == after[k] for k in ("rows", "sequences", "database", "namespace")),
           "source data, sequences or metadata mismatch")
    expect(all(isinstance(v["hash"], str) and re.fullmatch(r"[0-9a-f]{64}", v["hash"])
               for v in (before, after)), "source catalog hash unavailable")
    if before["catalog"] == after["catalog"] and before["hash"] == after["hash"]:
        return "exact_source_restore_verified"
    expect(before["hash"] != after["hash"]
           and before["catalog"] != after["catalog"], "inconsistent catalog evidence")
    expect(split_catalog(before["catalog"]) == split_catalog(after["catalog"]),
           "unrecognized catalog drift after source restore")
    expect(source_index is not None and source_index == restored_index,
           "target index metadata changed or unavailable")
    expect(isinstance(source_predicate, str) and isinstance(restored_predicate, str)
           and compare_predicates(lambda _: source_predicate, lambda _: restored_predicate,
                                  schema="public", index_name="uq_support_privacy_active_user_subject") is True,
           "target predicate unsupported or changed")
    return "source_restored_exact_catalog_barrier_pending"


class _ObservedFenceSession:
    """Capture the rejected gate and diagnostic in the same SQL statement.

    Fixture only. Return the unchanged exact gate result; never retry, suppress
    a blocker or terminate a session based on this diagnostic.
    """
    def __init__(self, original, target):
        self.original = original
        database, app = target.database, target.application_role
        self.statement = (
            "SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_database "
            f"WHERE datname='{database}' AND datconnlimit=0) "
            "AND EXISTS (SELECT 1 FROM pg_roles "
            f"WHERE rolname='{app}' AND NOT rolcanlogin) "
            "AND NOT EXISTS (SELECT 1 FROM pg_stat_activity "
            f"WHERE datname='{database}') "
            "AND NOT EXISTS (SELECT 1 FROM pg_prepared_xacts "
            f"WHERE database='{database}') "
            "THEN 1 ELSE 0 END;"
        )
        self.database = database

    def query_fresh(self, statement):
        if statement != self.statement:
            return self.original.query_fresh(statement)
        # Preserve the original CASE expression verbatim. PostgreSQL uses
        # the same transaction statistics snapshot for both subqueries.
        combined = (
            "SELECT json_build_object('gate',(" + statement.rstrip(";")
            + "), 'snapshot',(" + snapshot_sql(self.database).rstrip(";") + "));"
        )
        result = json.loads(self.original.query_fresh(combined))
        if (not isinstance(result, dict) or set(result) != {"gate", "snapshot"}
                or type(result["gate"]) is not int or result["gate"] not in (0, 1)):
            raise FenceError("same-statement fence evidence is ambiguous")
        if result["gate"] == 0:
            try:
                observation = diagnose(parse_snapshot(json.dumps(result["snapshot"]),
                                                      self.database))
            except Exception:
                observation = {"status": "unavailable",
                               "blockers": ["same_statement_observation_unavailable"]}
            try:
                print("G5 PostgreSQL fence observation (rejected statement): "
                      + json.dumps(observation, sort_keys=True), file=sys.stderr)
            except OSError:
                pass
        return str(result["gate"])

    def execute_committed(self, statement):
        return self.original.execute_committed(statement)


class SourceRestorePort:
    def __init__(self, preparation, message_id, flight):
        require_hosted()
        expect(type(preparation) is Preparation and type(message_id) is int
               and message_id > 0 and flight is not None, "not an owned multiwriter fixture")
        self.prep, self.request = preparation, preparation.request
        preparation.sql.session = _ObservedFenceSession(preparation.sql.session, preparation.sql.target)
        self.message_id, self.flight = message_id, flight
        self.source = self.pin = self.baseline = self.candidate = None
        self.restored = self.outcome = self.flight_result = None
        self.rejected = False
        self.source_predicate = self.source_index = self.source_extensions = None

    def close_admission(self):
        self.prep.close_admission()

    def fence_database_writes(self):
        self.prep.fence_database_writes()

    def stop_writers(self):
        self.prep.stop_writers()

    def _observe_fence_failure(self):
        # Diagnostic only: a fresh observation may differ from the original
        # failed sample. Never retry or authorize continuation on its result.
        try:
            observation = diagnose(parse_snapshot(
                self.prep.admin.sql(snapshot_sql(DATABASE)), DATABASE,
            ))
        except Exception:
            observation = {
                "status": "unavailable",
                "blockers": ["read_only_observation_unavailable"],
            }
        try:
            print("G5 PostgreSQL fence observation (after failure): "
                  + json.dumps(observation, sort_keys=True), file=sys.stderr)
        except OSError:
            pass

    def verify_drain(self):
        try:
            return self.prep.verify_drain()
        except FenceError:
            self._observe_fence_failure()
            raise

    def check_source(self):
        try:
            observed = observe_source(self.prep)
        except FenceError:
            self._observe_fence_failure()
            raise
        if self.source is None:
            self.source = observed
        else:
            assert_same_source(self.source, observed)

    def sql(self, statement, database=DATABASE):
        return self.prep.admin.sql(statement, database)

    def dump(self, *args):
        return binary(["exec", self.prep.database, "pg_dump", "-U", ADMIN, "-d", DATABASE, *args])

    def scope(self):
        expect(self.sql("SELECT count(*) FROM pg_namespace WHERE nspname NOT IN "
                        "('public','pg_catalog','information_schema','pg_toast');") == "0",
               "object outside source fixture scope")
        expect(self.sql("SELECT count(*) FROM pg_depend d "
                        "CROSS JOIN LATERAL pg_identify_object(d.classid,d.objid,d.objsubid) obj "
                        "CROSS JOIN LATERAL pg_identify_object(d.refclassid,d.refobjid,d.refobjsubid) ref "
                        "WHERE ref.schema='public' AND obj.schema IS NOT NULL "
                        "AND obj.schema NOT IN ('public','pg_toast');") == "0",
               "external dependency outside source fixture scope")

    def inventory(self):
        self.check_source()
        self.scope()
        tables = json.loads(self.sql(
            "SELECT coalesce(json_agg(c.relname ORDER BY c.relname),'[]') "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p');"))
        sequences = json.loads(self.sql(
            "SELECT coalesce(json_agg(c.relname ORDER BY c.relname),'[]') "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind='S';"))
        expect(tables and sequences and len(tables)==len(set(tables))
               and len(sequences)==len(set(sequences)), "incomplete source table/sequence inventory")
        rows = {n: self.sql("SELECT coalesce(jsonb_agg(j ORDER BY j::text),'[]') FROM "
                            f"(SELECT to_jsonb(t) AS j FROM public.{quote(n)} t) s;") for n in tables}
        states = {n: self.sql(f"SELECT last_value||':'||is_called FROM public.{quote(n)};")
                  for n in sequences}
        catalog = canonical_schema(self.dump("--schema-only"))
        exact = _schema_fingerprint(self.dump("--schema-only", "--no-owner", "--no-privileges").decode())
        db = self.sql("SELECT jsonb_build_object('owner',datdba,'acl',datacl,'encoding',encoding,"
                      "'collate',datcollate,'ctype',datctype,'limit',datconnlimit,"
                      f"'allow',datallowconn) FROM pg_database WHERE datname='{DATABASE}';", "postgres")
        namespace = self.sql("SELECT jsonb_build_object('owner',pg_get_userbyid(nspowner),'acl',nspacl) "
                             "FROM pg_namespace WHERE nspname='public';")
        expect(catalog and db and namespace, "source inventory unavailable")
        self.check_source()
        return {"catalog": catalog, "hash": exact, "rows": rows, "sequences": states,
                "database": db, "namespace": namespace}

    def predicate_evidence(self):
        self.check_source()
        # Capture live source evidence before mutation, not from the restored DB.
        fixture = SimpleNamespace(admin=SimpleNamespace(scalar=self.sql))
        predicate = self.sql(_query("public", "uq_support_privacy_active_user_subject"))
        metadata = index_metadata(fixture)
        extensions = extension_inventory(fixture)
        self.check_source()
        return predicate, metadata, extensions

    def capture_snapshot(self):
        self.check_source()
        self.flight_result = self.flight.closed_result()
        self.baseline = self.inventory()
        self.source_predicate, self.source_index, self.source_extensions = self.predicate_evidence()
        expect(self.sql(f'SELECT "read" FROM messages WHERE id={self.message_id};') == "t",
               "confirmed GET missing before snapshot")
        payload = self.dump("-Fc")
        expect(payload.startswith(b"PGDMP"), "source snapshot missing")
        path = Path(self.request.backup_root) / "cutover.dump"
        receipt = BackupReceipt(str(path), hashlib.sha256(payload).hexdigest())
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(os.dup(fd), "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            self.pin = PinnedBackup(self.request, receipt, fd)
        finally:
            os.close(fd)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        expect(self.inventory() == self.baseline, "source changed during snapshot")
        expect(self.predicate_evidence() == (self.source_predicate, self.source_index, self.source_extensions),
               "source predicate evidence changed during snapshot")
        return receipt

    def verify_continuity(self, identity):
        self.check_source()
        expect(self.pin is not None, "source snapshot pin missing")
        self.pin.verify(identity, self.pin._fd)
        return True

    def migrate(self, identity):
        self.verify_continuity(identity)
        expect(self.inventory() == self.baseline, "source changed before maintenance")
        self.sql("CREATE TABLE public.g5_fixture_candidate_only (id integer PRIMARY KEY);"
                 "INSERT INTO public.g5_fixture_candidate_only VALUES (1);"
                 f'UPDATE messages SET "read"=false WHERE id={self.message_id};')
        self.candidate = self.inventory()
        expect(self.candidate != self.baseline
               and self.sql(f'SELECT "read" FROM messages WHERE id={self.message_id};') == "f",
               "synthetic maintenance mutation missing")
        code, _, stderr = probe(["exec", self.prep.database, "psql", "-X", "-v", "ON_ERROR_STOP=1",
                                "-U", ADMIN, "-d", DATABASE, "-Atqc", "SELECT 1/0;"])
        expect(code == 1 and "division by zero" in stderr, "migration rejection not classified")
        self.verify_continuity(identity)
        self.rejected = True
        raise MigrationRejected("known synthetic SQL rejection; executor exited")

    def restore_previous(self, identity, verified_fd):
        self.verify_continuity(identity)
        expect(self.rejected and self.candidate is not None, "no confirmed rejection")
        self.pin.verify(identity, verified_fd)
        expect(self.inventory() == self.candidate, "candidate source drift")
        self.pin.verify(identity, verified_fd)
        # Read exclusively from the descriptor supplied under CutoverStore's lock.
        with os.fdopen(os.dup(verified_fd), "rb") as stream:
            stream.seek(0)
            payload = stream.read()
        expect(hashlib.sha256(payload).hexdigest() == identity.backup_sha256, "source snapshot digest changed")
        sql = binary(["exec", "-i", self.prep.database, "pg_restore", "--exit-on-error", "--file=-"],
                     input=payload)
        expect(b"CREATE DATABASE" not in sql and b"\\connect" not in sql,
               "archive may not replace source database")
        bootstrap = (b"" if re.search(rb"(?m)^CREATE SCHEMA public;", sql) else
                     b"CREATE SCHEMA public AUTHORIZATION pg_database_owner;\n"
                     b"GRANT USAGE ON SCHEMA public TO PUBLIC;\n"
                     b"COMMENT ON SCHEMA public IS 'standard public schema';\n")
        self.verify_continuity(identity)
        self.pin.verify(identity, verified_fd)
        binary(["exec", "-i", self.prep.database, "psql", "-X", "-v", "ON_ERROR_STOP=1",
                "-U", ADMIN, "-d", DATABASE],
               input=b"BEGIN;\nDROP SCHEMA public CASCADE;\n"+bootstrap+sql+b"\nCOMMIT;\n")
        self.verify_continuity(identity)
        self.pin.verify(identity, verified_fd)

    def verify_previous_readonly(self, identity):
        self.verify_continuity(identity)
        self.restored = self.inventory()
        restored_predicate, restored_index, restored_extensions = self.predicate_evidence()
        expect(restored_extensions == self.source_extensions, "extension inventory changed")
        expect(restored_index == self.source_index, "target index metadata changed")
        self.outcome = classify_restored(self.baseline, self.restored,
                                         source_predicate=self.source_predicate,
                                         restored_predicate=restored_predicate,
                                         source_index=self.source_index, restored_index=restored_index)
        expect(self.sql(f'SELECT "read" FROM messages WHERE id={self.message_id};') == "t",
               "confirmed GET not recovered")
        expect(self.flight.state() == self.flight_result["state"], "confirmed worker queue not recovered")
        self.verify_continuity(identity)
        return self.outcome == "exact_source_restore_verified"

    def verify_candidate_readonly(self, identity):
        raise StateError("source rejection fixture cannot verify candidate")

    def publish_candidate(self, identity):
        raise StateError("source rejection fixture cannot publish")

    def reopen_writers(self, identity):
        raise StateError("source rejection fixture cannot reopen")

    def close(self):
        if self.pin is not None:
            self.pin.close()


def rehearse_source_restore(preparation, message_id, flight):
    port = SourceRestorePort(preparation, message_id, flight)
    try:
        try:
            G5Lifecycle().execute(port.request, port)
        except RecoveryRequired as error:
            expect(str(error) == "migration rejected; previous data restored, writers remain closed"
                   and port.outcome == "exact_source_restore_verified", "unexpected recovery outcome")
        except StateError as error:
            expect(str(error) == "previous release recovery could not be verified"
                   and port.outcome == "source_restored_exact_catalog_barrier_pending",
                   "source restore failed or unexpected recovery outcome")
        else:
            raise StateError("unexpected successful lifecycle completion")
        expect(CutoverStore(port.request.host_root).show().phase is Phase.RECOVERY_REQUIRED,
               "source recovery phase missing")
        port.check_source()
        print(json.dumps({"outcome": port.outcome, "source_catalog_sha256": port.baseline["hash"],
                          "restored_catalog_sha256": port.restored["hash"],
                          "same_source": True, "writers_closed": True, "production_authorized": False,
                          "worker_outcome": port.flight_result["outcome"]}, sort_keys=True))
    finally:
        port.close()
