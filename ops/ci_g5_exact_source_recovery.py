"""Hosted PG15 exact same-source recovery rehearsal; never authorizes production."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from types import SimpleNamespace

from ops.ci_g5_actual_multiwriter import run_case
from ops.ci_g5_actual_migration import APP, DATABASE
from ops.ci_g5_full_schema_restore import Fixture, RehearsalError, canonical_schema
from ops.ci_g5_integrated_runtime import binary
from ops.ci_g5_multiwriter_source_restore import SourceRestorePort, quote
from ops.ci_g5_catalog_equivalence import index_metadata, extension_inventory
from ops.ci_g5_logical_clone import identity as witness_identity
from ops.g5_adoption_observer import _schema_fingerprint
from ops.g5_catalog_equivalence import _query, compare_predicates
from ops.g5_cutover_lifecycle import G5Lifecycle, RecoveryRequired
from ops.g5_cutover_state import CutoverStore, Phase, StateError


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "batalla_medieval_backend/alembic/versions/0019_privacy_active_case_uniqueness.py"
INDEX = "uq_support_privacy_active_user_subject"
SCHEMA = "public"
PREDICATE = (
    "status IN ('open', 'in_progress') AND subject IN ("
    "'[PRIVACY] Solicitud de eliminación de cuenta', "
    "'[PRIVACY] Solicitud de corrección de datos', "
    "'[PRIVACY] Consulta sobre retención de datos', "
    "'[PRIVACY] Consulta sobre privacidad')"
)


def _require(condition, message):
    if not condition:
        raise StateError(message)


def approved_index_ddl(path=MIGRATION):
    """Derive the one permitted repair from the reviewed 0019 migration shape."""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        constants = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id in {"INDEX_NAME", "PRIVACY_PREDICATE"}:
                    constants[target.id] = ast.literal_eval(node.value)
    except (OSError, SyntaxError, ValueError):
        raise StateError("approved 0019 migration source unavailable") from None
    _require(constants == {"INDEX_NAME": INDEX, "PRIVACY_PREDICATE": PREDICATE},
             "approved 0019 migration constants changed")

    def literal(node):
        if isinstance(node, ast.Name) and node.id in constants:
            return constants[node.id]
        return ast.literal_eval(node)

    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "op"
        and node.func.attr == "create_index"
    ]
    _require(len(calls) == 1, "approved 0019 index operation is ambiguous")
    call = calls[0]
    try:
        args = [literal(item) for item in call.args]
        kwargs = {item.arg: item.value for item in call.keywords}
        keyword_names = [item.arg for item in call.keywords]
        unique = literal(kwargs["unique"])
        sqlite_where = kwargs["sqlite_where"]
        where_call = kwargs["postgresql_where"]
        sqlite_value = literal(sqlite_where.args[0])
        where_value = literal(where_call.args[0])
    except (AttributeError, KeyError, TypeError, ValueError):
        raise StateError("approved 0019 index DDL shape changed") from None
    _require(args == [INDEX, "support_cases", ["requester_id", "subject"]]
             and keyword_names == ["unique", "sqlite_where", "postgresql_where"]
             and unique is True
             and isinstance(sqlite_where, ast.Call)
             and isinstance(sqlite_where.func, ast.Attribute)
             and isinstance(sqlite_where.func.value, ast.Name)
             and sqlite_where.func.value.id == "sa"
             and sqlite_where.func.attr == "text"
             and sqlite_value == PREDICATE
             and isinstance(where_call, ast.Call)
             and isinstance(where_call.func, ast.Attribute)
             and isinstance(where_call.func.value, ast.Name)
             and where_call.func.value.id == "sa"
             and where_call.func.attr == "text"
             and where_value == PREDICATE,
             "approved 0019 index DDL shape changed")
    return (
        f"CREATE UNIQUE INDEX {INDEX} ON public.support_cases "
        f"(requester_id, subject) WHERE {PREDICATE};"
    )


def dependency_evidence(scalar):
    result = scalar(f"""
SELECT coalesce(jsonb_agg(jsonb_build_object(
 'dependent', jsonb_build_object('type', obj.type, 'schema', obj.schema,
                                 'name', obj.name, 'identity', obj.identity),
 'referenced', jsonb_build_object('type', ref.type, 'schema', ref.schema,
                                  'name', ref.name, 'identity', ref.identity),
 'object_subid', d.objsubid, 'referenced_subid', d.refobjsubid, 'kind', d.deptype
) ORDER BY obj.type, obj.schema, obj.name, d.objsubid, ref.type, ref.schema,
           ref.name, d.refobjsubid, d.deptype), '[]'::jsonb)::text
FROM pg_depend d
CROSS JOIN LATERAL pg_identify_object(d.classid,d.objid,d.objsubid) obj
CROSS JOIN LATERAL pg_identify_object(d.refclassid,d.refobjid,d.refobjsubid) ref
WHERE d.classid='pg_class'::regclass
  AND d.objid='public.{INDEX}'::regclass;
""")
    try:
        dependencies = json.loads(result)
    except (TypeError, ValueError):
        raise StateError("index dependency evidence unavailable") from None
    _require(isinstance(dependencies, list) and dependencies,
             "index dependency evidence missing")
    return dependencies


def collect_index_evidence(scalar):
    fixture = SimpleNamespace(admin=SimpleNamespace(scalar=scalar))
    try:
        predicate = scalar(_query(SCHEMA, INDEX))
        metadata = index_metadata(fixture)
        extensions = extension_inventory(fixture)
        dependencies = dependency_evidence(scalar)
    except (KeyError, TypeError, ValueError):
        raise StateError("complete index evidence unavailable") from None
    return {
        "predicate": predicate,
        "metadata": metadata,
        "extensions": extensions,
        "dependencies": dependencies,
    }


def verify_index_evidence(source, restored, *, checker=compare_predicates):
    _require(isinstance(source, dict) and isinstance(restored, dict)
             and set(source) == set(restored) == {
                 "predicate", "metadata", "extensions", "dependencies"
             }, "incomplete index evidence")
    _require(source["metadata"] and source["metadata"] == restored["metadata"],
             "target index metadata changed or unavailable")
    _require(source["extensions"] and source["extensions"] == restored["extensions"],
             "extension inventory changed")
    _require(source["dependencies"] and source["dependencies"] == restored["dependencies"],
             "target index dependency changed or unavailable")
    _require(isinstance(source["predicate"], str) and isinstance(restored["predicate"], str)
             and checker(lambda _: source["predicate"], lambda _: restored["predicate"],
                         schema=SCHEMA, index_name=INDEX) is True,
             "target index predicate unsupported or changed")


def assert_pre_rebuild_catalog(source, restored, source_evidence, restored_evidence,
                               *, checker=compare_predicates):
    for field in ("rows", "sequences", "database", "namespace"):
        _require(source.get(field) == restored.get(field),
                 "source data or metadata changed before index reconstruction")
    _require(source.get("catalog") and restored.get("catalog"),
             "source catalog missing before index reconstruction")
    source_rest, source_index = _split_catalog(source["catalog"])
    restored_rest, restored_index = _split_catalog(restored["catalog"])
    _require(source_rest == restored_rest,
             "unapproved catalog DDL changed before index reconstruction")
    _require(source_index == restored_index,
             "unapproved index DDL changed before index reconstruction")
    verify_index_evidence(source_evidence, restored_evidence, checker=checker)


def _split_catalog(catalog):
    from ops.ci_g5_catalog_equivalence import split_catalog
    try:
        return split_catalog(catalog)
    except RehearsalError as error:
        raise StateError(str(error)) from None


def assert_exact_post_restore(source, restored, source_evidence, restored_evidence,
                              *, checker=compare_predicates):
    _require(set(source) == set(restored) == {
        "catalog", "hash", "rows", "sequences", "database", "namespace"
    }, "incomplete post-restore inventory")
    _require(source == restored, "post-commit exact source fingerprint mismatch")
    verify_index_evidence(source_evidence, restored_evidence, checker=checker)


def assert_archive_catalog(source_catalog, archive_catalog):
    _require(source_catalog and archive_catalog == source_catalog,
             "archive schema differs from captured source")
    _split_catalog(archive_catalog)


def assert_role_identity(expected, observed):
    try:
        expected_value = json.loads(expected)
        observed_value = json.loads(observed)
    except (TypeError, ValueError):
        raise StateError("application role identity unavailable") from None
    _require(isinstance(expected_value, dict) and expected_value
             and observed_value == expected_value,
             "application role identity changed")


def _read_pinned_archive(port):
    _require(port.pin is not None and port.pin._fd is not None,
             "verified source descriptor missing")
    fd = port.pin._fd
    before = os.fstat(fd)
    stamp = lambda info: (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )
    _require(stat.S_ISREG(before.st_mode) and stat.S_IMODE(before.st_mode) == 0o600
             and before.st_uid == os.geteuid() and before.st_nlink == 1
             and stamp(before) == port.pin._stamp,
             "unsafe source snapshot descriptor")
    with os.fdopen(os.dup(fd), "rb") as stream:
        stream.seek(0)
        payload = stream.read()
    after = os.fstat(fd)
    _require(stamp(after) == port.pin._stamp
             and hashlib.sha256(payload).hexdigest() == port.pin.receipt.sha256
             and payload.startswith(b"PGDMP"),
             "verified source snapshot changed")
    return payload


class ExactSourceRecoveryPort(SourceRestorePort):
    """Same-source restore with one migration-derived index reconstruction."""

    def __init__(self, preparation, message_id, flight):
        super().__init__(preparation, message_id, flight)
        self.source_evidence = None
        self.source_role = None
        self.witness_result = None

    def role_evidence(self):
        return self._role_evidence(self.sql)

    def check_source(self):
        super().check_source()
        if self.source_role is not None:
            assert_role_identity(self.source_role, self.role_evidence())

    def predicate_evidence(self):
        evidence = super().predicate_evidence()
        dependencies = dependency_evidence(self.sql)
        role = self.role_evidence()
        _require(role, "application role identity unavailable")
        current = {
            "predicate": evidence[0],
            "metadata": evidence[1],
            "extensions": evidence[2],
            "dependencies": dependencies,
        }
        if self.source_evidence is None:
            self.source_evidence = current
            self.source_role = role
        else:
            verify_index_evidence(self.source_evidence, current)
            assert_role_identity(self.source_role, role)
        return evidence

    def capture_snapshot(self):
        receipt = super().capture_snapshot()
        self.witness_result = self._verify_disposable_witness()
        self.check_source()
        _require(self.inventory() == self.baseline,
                 "source changed during independent witness preflight")
        return receipt

    def _verify_disposable_witness(self):
        witness = Fixture(None)
        witness_identity_before = None
        success = False
        try:
            witness.start()
            witness.fence().engage()
            witness.closed()
            witness.scope()
            witness_identity_before = witness_identity(witness)
            _require(
                witness_identity_before["container"] != self.source.container
                and witness_identity_before["network"] != self.source.network
                and witness_identity_before["volume"] != self.source.volume
                and witness_identity_before["system_identifier"] != self.source.system_identifier,
                "disposable witness aliases the source database",
            )
            payload = _read_pinned_archive(self)
            archive_catalog = binary(
                ["exec", "-i", self.prep.database, "pg_restore", "--schema-only", "--file=-"],
                input=payload,
            )
            assert_archive_catalog(self.baseline["catalog"], canonical_schema(archive_catalog))
            binary(
                ["exec", "-i", witness.name, "pg_restore", "--single-transaction",
                 "--exit-on-error", "-U", "postgres", "-d", DATABASE],
                input=payload,
            )
            _require(witness_identity(witness) == witness_identity_before,
                     "disposable witness identity changed during restore")
            witness.closed()
            witness.scope()
            restored = witness.inventory()
            restored["hash"] = _schema_fingerprint(
                witness.dump("--schema-only", "--no-owner", "--no-privileges").decode("utf-8")
            )
            restored["database"] = self._database_metadata(witness.admin.scalar)
            restored["namespace"] = witness.admin.scalar(
                "SELECT jsonb_build_object('owner',pg_get_userbyid(nspowner),'acl',nspacl) "
                "FROM pg_namespace WHERE nspname='public';"
            )
            assert_role_identity(self.source_role, self._role_evidence(witness.admin.scalar))
            restored_evidence = collect_index_evidence(witness.admin.scalar)
            assert_pre_rebuild_catalog(self.baseline, restored,
                                       self.source_evidence, restored_evidence)
            witness.admin.sql(
                f"BEGIN; DROP INDEX public.{quote(INDEX)}; {approved_index_ddl()}; COMMIT;"
            )
            _require(witness_identity(witness) == witness_identity_before,
                     "disposable witness identity changed during reconstruction")
            witness.closed()
            witness.scope()
            exact = witness.inventory()
            exact["hash"] = _schema_fingerprint(
                witness.dump("--schema-only", "--no-owner", "--no-privileges").decode("utf-8")
            )
            exact["database"] = self._database_metadata(witness.admin.scalar)
            exact["namespace"] = witness.admin.scalar(
                "SELECT jsonb_build_object('owner',pg_get_userbyid(nspowner),'acl',nspacl) "
                "FROM pg_namespace WHERE nspname='public';"
            )
            exact_evidence = collect_index_evidence(witness.admin.scalar)
            assert_exact_post_restore(
                self.baseline, exact, self.source_evidence, exact_evidence
            )
            self.check_source()
            success = True
            return {
                "catalog_sha256": exact["hash"],
                "data_sha256": hashlib.sha256(
                    json.dumps(
                        {"rows": exact["rows"], "sequences": exact["sequences"]},
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
                "independent_pg15": True,
            }
        finally:
            if success and witness_identity_before is not None:
                if witness_identity(witness) == witness_identity_before:
                    witness.cleanup()

    @staticmethod
    def _database_metadata(scalar):
        return scalar(
            "SELECT jsonb_build_object('owner',datdba,'acl',datacl,'encoding',encoding,"
            "'collate',datcollate,'ctype',datctype,'limit',datconnlimit,"
            f"'allow',datallowconn) FROM pg_database WHERE datname='{DATABASE}';",
            "postgres",
        )

    @staticmethod
    def _role_evidence(scalar):
        return scalar(
            "SELECT jsonb_build_object('oid',oid,'name',rolname,'login',rolcanlogin,"
            "'superuser',rolsuper,'createdb',rolcreatedb,'createrole',rolcreaterole,"
            "'replication',rolreplication,'bypassrls',rolbypassrls,'config',rolconfig,"
            "'granted_roles',(SELECT coalesce(jsonb_agg(pg_get_userbyid(roleid) "
            "ORDER BY pg_get_userbyid(roleid)),'[]'::jsonb) FROM pg_auth_members "
            "WHERE member=pg_roles.oid))::text "
            f"FROM pg_roles WHERE rolname='{APP}';",
            "postgres",
        )

    def restore_previous(self, identity, verified_fd):
        self.verify_continuity(identity)
        _require(self.rejected and self.candidate is not None,
                 "no positively classified candidate rejection")
        self.pin.verify(identity, verified_fd)
        _require(self.inventory() == self.candidate, "candidate source drift")
        self.pin.verify(identity, verified_fd)
        with os.fdopen(os.dup(verified_fd), "rb") as stream:
            stream.seek(0)
            payload = stream.read()
        _require(hashlib.sha256(payload).hexdigest() == identity.backup_sha256,
                 "source snapshot digest changed")
        archive_catalog = binary(
            ["exec", "-i", self.prep.database, "pg_restore", "--schema-only", "--file=-"],
            input=payload,
        )
        assert_archive_catalog(self.baseline["catalog"], canonical_schema(archive_catalog))
        sql = binary(
            ["exec", "-i", self.prep.database, "pg_restore", "--exit-on-error", "--file=-"],
            input=payload,
        )
        _require(b"CREATE DATABASE" not in sql and b"\\connect" not in sql,
                 "archive may not replace source database")
        bootstrap = (
            b"" if re.search(rb"(?m)^CREATE SCHEMA public;", sql) else
            b"CREATE SCHEMA public AUTHORIZATION pg_database_owner;\n"
            b"GRANT USAGE ON SCHEMA public TO PUBLIC;\n"
            b"COMMENT ON SCHEMA public IS 'standard public schema';\n"
        )
        self.verify_continuity(identity)
        self.pin.verify(identity, verified_fd)
        transaction = (
            b"BEGIN;\nDROP SCHEMA public CASCADE;\n" + bootstrap + sql
            + f"\nDROP INDEX public.{quote(INDEX)};\n".encode()
            + approved_index_ddl().encode() + b"\nCOMMIT;\n"
        )
        binary(
            ["exec", "-i", self.prep.database, "psql", "-X", "-v", "ON_ERROR_STOP=1",
             "-U", "postgres", "-d", DATABASE],
            input=transaction,
        )
        self.verify_continuity(identity)
        self.pin.verify(identity, verified_fd)
        self.restored = True

    def verify_previous_readonly(self, identity):
        self.verify_continuity(identity)
        _require(self.restored, "source restore transaction did not complete")
        self.restored = self.inventory()
        restored_evidence = self.predicate_evidence()
        evidence = {
            "predicate": restored_evidence[0],
            "metadata": restored_evidence[1],
            "extensions": restored_evidence[2],
            "dependencies": dependency_evidence(self.sql),
        }
        assert_exact_post_restore(self.baseline, self.restored,
                                  self.source_evidence, evidence)
        _require(self.sql(f'SELECT "read" FROM messages WHERE id={self.message_id};') == "t",
                 "confirmed GET not recovered")
        _require(self.flight.state() == self.flight_result["state"],
                 "confirmed worker queue not recovered")
        self.outcome = "exact_source_restore_verified"
        self.verify_continuity(identity)
        return True


def rehearse_exact_source_recovery(preparation, message_id, flight):
    port = ExactSourceRecoveryPort(preparation, message_id, flight)
    try:
        try:
            G5Lifecycle().execute(port.request, port)
        except RecoveryRequired as error:
            _require(str(error) == (
                "migration rejected; previous data restored, writers remain closed"
            ), "unexpected lifecycle recovery result")
        else:
            raise StateError("source rejection did not remain closed")
        _require(port.outcome == "exact_source_restore_verified",
                 "post-commit exact source verification failed")
        _require(CutoverStore(port.request.host_root).show().phase is Phase.RECOVERY_REQUIRED,
                 "source recovery phase missing")
        port.check_source()
        print(json.dumps({
            "outcome": port.outcome,
            "source_catalog_sha256": port.baseline["hash"],
            "restored_catalog_sha256": port.restored["hash"],
            "same_source": True,
            "same_container_volume_role": True,
            "independent_witness": port.witness_result,
            "writers_closed": True,
            "production_authorized": False,
            "decision": "NO-GO",
            "worker_outcome": port.flight_result["outcome"],
        }, sort_keys=True))
    finally:
        port.close()


def main(argv=None):
    if (os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("CI") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        return 2
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace")
    args = parser.parse_args(argv)
    try:
        run_case(args.workspace, in_flight=True, source_restore=True,
                 recovery_rehearsal=rehearse_exact_source_recovery)
    except Exception as error:
        print(f"exact source recovery failed closed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
