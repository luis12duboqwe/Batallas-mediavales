"""Hosted PG15 exact same-source recovery rehearsal; never authorizes production."""
from __future__ import annotations

import argparse
import ast
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from ops.ci_g5_actual_multiwriter import run_case
from ops.ci_g5_actual_migration import APP, DATABASE
from ops.ci_g5_full_schema_restore import DB as WITNESS_DB, Fixture, RehearsalError, canonical_schema
from ops.ci_g5_integrated_runtime import binary, docker_command, docker_env
from ops.ci_g5_multiwriter_source_restore import SourceRestorePort, quote
from ops.ci_g5_catalog_equivalence import index_metadata, extension_inventory
from ops.ci_g5_logical_clone import identity as witness_identity
from ops.g5_adoption_observer import _schema_fingerprint
from ops.g5_catalog_equivalence import _canonical, _query, _valid_evidence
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
MIGRATION_EMITTED = (
    "CREATE UNIQUE INDEX uq_support_privacy_active_user_subject ON support_cases "
    "(requester_id, subject) WHERE " + PREDICATE
).encode("utf-8")
LITERAL_GROUPS = (
    ("open", "in_progress"),
    (
        "[PRIVACY] Solicitud de eliminación de cuenta",
        "[PRIVACY] Solicitud de corrección de datos",
        "[PRIVACY] Consulta sobre retención de datos",
        "[PRIVACY] Consulta sobre privacidad",
    ),
)
LIVE_SCENARIOS = {
    "success", "restore-transaction-failure", "postcommit-mismatch",
    "fd-mismatch", "wrong-predicate", "wrong-ddl",
}
RESTORED_SCENARIOS = {"success", "wrong-predicate", "wrong-ddl"}


def _require(condition, message):
    if not condition:
        raise StateError(message)


@contextmanager
def _expect_state_error(message):
    try:
        yield
    except StateError as error:
        _require(message in str(error), "unexpected adversarial rejection")
    else:
        raise StateError("adversarial evidence was accepted")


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
    expected = f"CREATE UNIQUE INDEX {INDEX} ON support_cases "
    expected += f"(requester_id, subject) WHERE {PREDICATE}"
    _require(MIGRATION_EMITTED == expected.encode("utf-8"),
             "approved migration-emitted SQL changed")
    return MIGRATION_EMITTED.decode("utf-8")


def _datum(word):
    raw = word.encode("utf-8")
    value = ((len(raw) + 4) << 2).to_bytes(4, "little") + raw
    return tuple(n if n < 128 else n - 256 for n in value)


def typed_evidence(scalar):
    try:
        evidence = json.loads(scalar(_query(SCHEMA, INDEX)))
    except (TypeError, ValueError):
        raise StateError("typed predicate evidence unavailable") from None
    _require(_valid_evidence(evidence)
             and (evidence["index"]["table_schema"],
                  evidence["index"]["table_name"]) == (SCHEMA, "support_cases"),
             "typed predicate evidence unsupported")
    return evidence


def typed_compare(source, target, target_form):
    """Validate source/catalog forms against the fixed migration literals."""
    if target_form not in {"migration", "casts"}:
        return False
    if not _valid_evidence(source) or not _valid_evidence(target):
        return False
    if any(source[key] != target[key]
           for key in ("version", "builtin_owner", "encoding", "database_collation")):
        return False
    source_index, target_index = source["index"], target["index"]
    if ((source_index["table_schema"], source_index["table_name"])
            != (target_index["table_schema"], target_index["table_name"])
            or (source_index["table_schema"], source_index["table_name"])
            != (SCHEMA, "support_cases")):
        return False
    try:
        left = _canonical(source_index["predicate"], source_index["attributes"], True)
        right = _canonical(target_index["predicate"], target_index["attributes"],
                           target_form == "migration")
        expected = tuple(
            (name, typmod, tuple(_datum(word) for word in words))
            for (name, typmod, _values), words in zip(left, LITERAL_GROUPS)
        )
    except (ValueError, TypeError, KeyError, IndexError, RecursionError, UnicodeError):
        return False
    return left == expected and right == expected


def _migration_rebuild_sql():
    sql = approved_index_ddl()
    _require(sql.encode("utf-8") == MIGRATION_EMITTED,
             "migration-emitted index SQL is not exact")
    return (
        "SET LOCAL search_path = public, pg_catalog; "
        f"DROP INDEX public.{quote(INDEX)}; {sql};"
    )


def _migration_transaction():
    return "BEGIN; " + _migration_rebuild_sql() + " COMMIT;"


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
WHERE (d.classid='pg_class'::regclass
       AND d.objid='public.{INDEX}'::regclass)
   OR (d.refclassid='pg_class'::regclass
       AND d.refobjid='public.{INDEX}'::regclass);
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
        typed = typed_evidence(scalar)
        metadata = index_metadata(fixture)
        extensions = extension_inventory(fixture)
        dependencies = dependency_evidence(scalar)
    except (KeyError, TypeError, ValueError, RehearsalError):
        raise StateError("complete index evidence unavailable") from None
    return {
        "typed": typed,
        "metadata": metadata,
        "extensions": extensions,
        "dependencies": dependencies,
    }


def verify_index_evidence(source, restored, *, target_form="casts", checker=typed_compare):
    _require(isinstance(source, dict) and isinstance(restored, dict)
             and set(source) == set(restored) == {
                 "typed", "metadata", "extensions", "dependencies"
             }, "incomplete index evidence")
    _require(source["metadata"] and source["metadata"] == restored["metadata"],
             "target index metadata changed or unavailable")
    _require(source["extensions"] and source["extensions"] == restored["extensions"],
             "extension inventory changed")
    _require(source["dependencies"] and source["dependencies"] == restored["dependencies"],
             "target index dependency changed or unavailable")
    _require(checker(source["typed"], restored["typed"], target_form) is True,
             "target index predicate unsupported or changed")


def assert_pre_rebuild_catalog(source, restored, source_evidence, restored_evidence,
                               *, checker=typed_compare):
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
    verify_index_evidence(source_evidence, restored_evidence,
                          target_form="casts", checker=checker)


def _split_catalog(catalog):
    from ops.ci_g5_catalog_equivalence import split_catalog
    try:
        return split_catalog(catalog)
    except RehearsalError as error:
        raise StateError(str(error)) from None


def assert_exact_post_restore(source, restored, source_evidence, restored_evidence,
                              *, checker=typed_compare, source_shape=False):
    _require(set(source) == set(restored) == {
        "catalog", "hash", "rows", "sequences", "database", "namespace"
    }, "incomplete post-restore inventory")
    _require(source == restored, "post-commit exact source fingerprint mismatch")
    # PG15 parser source locations can differ after replaying the exact
    # migration DDL. Full catalog and planner hash above remain exact;
    # validate both typed trees and fixed literals rather than raw node bytes.
    _require(source_shape, "post-restore index must have original migration shape")
    verify_index_evidence(source_evidence, restored_evidence,
                          target_form="migration" if source_shape else "casts",
                          checker=checker)


def assert_archive_catalog(source_catalog, archive_catalog):
    _require(source_catalog and archive_catalog == source_catalog,
             "archive schema differs from captured source")
    _split_catalog(archive_catalog)


def assert_role_identity(expected, observed, *, same_source=True):
    try:
        expected_value = json.loads(expected)
        observed_value = json.loads(observed)
    except (TypeError, ValueError):
        raise StateError("application role identity unavailable") from None
    _require(isinstance(expected_value, dict) and expected_value
             and isinstance(observed_value, dict), "application role identity unavailable")
    if not same_source:
        expected_value.pop("oid", None)
        observed_value.pop("oid", None)
    _require(observed_value == expected_value, "application role identity changed")


class InjectedRestoreFailure(StateError):
    """The intended SQL fault was observed after the reconstruction statement."""


def execute_restore_transaction(database_id, payload, *, inject_failure=False):
    args = ["exec", "-i", database_id, "psql", "-X", "-v", "ON_ERROR_STOP=1",
            "-v", "VERBOSITY=verbose", "-U", "postgres", "-d", DATABASE]
    if not inject_failure:
        binary(args, input=payload)
        return
    marker = b"G5_RECONSTRUCTION_REACHED_INJECTION"
    _require(payload.endswith(b"\\echo G5_RECONSTRUCTION_REACHED_INJECTION\nSELECT 1/0;\n"),
             "missing deliberate restore failure marker")
    result = subprocess.run(docker_command(args), env=docker_env(), input=payload,
                            capture_output=True, timeout=45, check=False)
    errors = [line for line in result.stderr.splitlines() if b"ERROR:" in line]
    _require(result.returncode == 3 and marker in result.stdout.splitlines()
             and len(errors) == 1
             and re.search(rb"ERROR:\s+22012:\s+division by zero", errors[0]),
             "restore failure was not the intended SQL injection")
    raise InjectedRestoreFailure("verified reconstruction transaction rejected by injected division by zero")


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

    def __init__(self, preparation, message_id, flight, scenario="success"):
        super().__init__(preparation, message_id, flight)
        _require(scenario in LIVE_SCENARIOS, "unsupported recovery adversary")
        self.scenario = scenario
        self.source_evidence = None
        self.source_role = None
        self.witness_result = None

    def role_evidence(self):
        return self._role_evidence(self.sql)

    def check_source(self):
        super().check_source()
        if self.source_role is not None:
            _require(self.role_evidence() == self.source_role,
                     "same-source application role identity changed")

    def predicate_evidence(self):
        evidence = super().predicate_evidence()
        dependencies = dependency_evidence(self.sql)
        role = self.role_evidence()
        _require(role, "application role identity unavailable")
        typed = typed_evidence(self.sql)
        current = {
            "typed": typed,
            "metadata": evidence[1],
            "extensions": evidence[2],
            "dependencies": dependencies,
        }
        if self.source_evidence is None:
            self.source_evidence = current
            self.source_role = role
        else:
            verify_index_evidence(
                self.source_evidence, current, target_form="migration"
            )
            if self.restored is None:
                _require(typed == self.source_evidence["typed"],
                         "source raw typed index evidence changed")
            _require(role == self.source_role,
                     "same-source application role identity changed")
        return evidence

    def capture_snapshot(self):
        receipt = super().capture_snapshot()
        self.witness_result = self._verify_disposable_witness()
        self.assert_source_unchanged()
        return receipt

    def assert_source_unchanged(self):
        self.check_source()
        _require(self.inventory() == self.baseline,
                 "source catalog or data changed during witness verification")
        self.predicate_evidence()
        self.check_source()

    @staticmethod
    def _role_semantics(role):
        _require(isinstance(role, dict) and role.get("name") == APP,
                 "application role evidence unavailable")
        return {key: value for key, value in role.items() if key != "oid"}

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
                 "--exit-on-error", "-U", "postgres", "-d", WITNESS_DB],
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
            restored["database"] = self._database_metadata(witness.admin.scalar, WITNESS_DB)
            restored["namespace"] = witness.admin.scalar(
                "SELECT jsonb_build_object('owner',pg_get_userbyid(nspowner),'acl',nspacl) "
                "FROM pg_namespace WHERE nspname='public';"
            )
            witness_role = self._role_evidence(witness.admin.scalar)
            _require(self._role_semantics(witness_role)
                     == self._role_semantics(self.source_role),
                     "witness application role configuration differs")
            restored_evidence = collect_index_evidence(witness.admin.scalar)
            assert_pre_rebuild_catalog(self.baseline, restored,
                                       self.source_evidence, restored_evidence)
            self.assert_source_unchanged()
            if self.scenario in {"wrong-predicate", "wrong-ddl"}:
                self._verify_wrong_index_rejected(witness)
            witness.admin.sql(_migration_transaction())
            _require(witness_identity(witness) == witness_identity_before,
                     "disposable witness identity changed during reconstruction")
            witness.closed()
            witness.scope()
            exact = witness.inventory()
            exact["hash"] = _schema_fingerprint(
                witness.dump("--schema-only", "--no-owner", "--no-privileges").decode("utf-8")
            )
            exact["database"] = self._database_metadata(witness.admin.scalar, WITNESS_DB)
            exact["namespace"] = witness.admin.scalar(
                "SELECT jsonb_build_object('owner',pg_get_userbyid(nspowner),'acl',nspacl) "
                "FROM pg_namespace WHERE nspname='public';"
            )
            exact_evidence = collect_index_evidence(witness.admin.scalar)
            assert_exact_post_restore(
                self.baseline, exact, self.source_evidence, exact_evidence,
                source_shape=True,
            )
            self.assert_source_unchanged()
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

    def _verify_wrong_index_rejected(self, witness):
        if self.scenario == "wrong-predicate":
            changed_sql = (
                "CREATE UNIQUE INDEX " + INDEX + " ON support_cases "
                "(requester_id, subject) WHERE false"
            )
        else:
            changed_sql = (
                "CREATE UNIQUE INDEX " + INDEX + " ON support_cases "
                f"(subject, requester_id) WHERE {PREDICATE}"
            )
        witness.admin.sql(
            "BEGIN; SET LOCAL search_path = public, pg_catalog; "
            f"DROP INDEX public.{quote(INDEX)}; {changed_sql}; COMMIT;"
        )
        changed = collect_index_evidence(witness.admin.scalar)
        if self.scenario == "wrong-predicate":
            _require(not typed_compare(
                self.source_evidence["typed"], changed["typed"], "migration"
            ), "wrong PG15 predicate was accepted")
        else:
            with _expect_state_error("target index metadata"):
                verify_index_evidence(
                    self.source_evidence, changed, target_form="migration"
                )
        witness.admin.sql(_migration_transaction())
        witness.closed()
        witness.scope()
        self.assert_source_unchanged()

    @staticmethod
    def _database_metadata(scalar, database):
        _require(database in {DATABASE, WITNESS_DB}, "unsupported recovery database")
        return scalar(
            "SELECT jsonb_build_object('owner',datdba,'acl',datacl,'encoding',encoding,"
            "'collate',datcollate,'ctype',datctype,'limit',datconnlimit,"
            f"'allow',datallowconn) FROM pg_database WHERE datname='{database}';",
            "postgres",
        )

    @staticmethod
    def _role_evidence(scalar):
        try:
            result = json.loads(scalar(
            "SELECT jsonb_build_object('oid',oid,'name',rolname,'login',rolcanlogin,"
            "'superuser',rolsuper,'createdb',rolcreatedb,'createrole',rolcreaterole,"
            "'replication',rolreplication,'bypassrls',rolbypassrls,'config',rolconfig,"
            "'granted_roles',(SELECT coalesce(jsonb_agg(pg_get_userbyid(roleid) "
            "ORDER BY pg_get_userbyid(roleid)),'[]'::jsonb) FROM pg_auth_members "
            "WHERE member=pg_roles.oid))::text "
            f"FROM pg_roles WHERE rolname='{APP}';",
            "postgres",
            ))
        except (TypeError, ValueError):
            raise StateError("application role identity unavailable") from None
        _require(isinstance(result, dict) and result.get("name") == APP,
                 "application role identity unavailable")
        return result

    def restore_previous(self, identity, verified_fd):
        self.verify_continuity(identity)
        _require(self.rejected and self.candidate is not None,
                 "no positively classified candidate rejection")
        self.pin.verify(identity, verified_fd)
        _require(self.inventory() == self.candidate, "candidate source drift")
        if self.scenario == "fd-mismatch":
            # A linked, nonempty, private file reaches the exact inode check
            # rather than being rejected earlier as an unsafe descriptor.
            with tempfile.TemporaryDirectory(dir=self.request.backup_root) as private:
                wrong_path = Path(private) / "wrong.dump"
                fd = os.open(wrong_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    os.write(fd, b"PGDMPwrong-descriptor")
                    self.pin.verify(identity, fd)
                finally:
                    os.close(fd)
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
            + b"\n" + _migration_rebuild_sql().encode("utf-8")
            + (
                b"\n\\echo G5_RECONSTRUCTION_REACHED_INJECTION\nSELECT 1/0;\n"
                if self.scenario == "restore-transaction-failure" else b"\nCOMMIT;\n"
            ))
        execute_restore_transaction(self.prep.database, transaction,
                                    inject_failure=self.scenario == "restore-transaction-failure")
        if self.scenario == "postcommit-mismatch":
            self.sql(f'UPDATE messages SET "read"=false WHERE id={self.message_id};')
        self.verify_continuity(identity)
        self.pin.verify(identity, verified_fd)
        self.restored = True

    def verify_previous_readonly(self, identity):
        self.verify_continuity(identity)
        _require(self.restored, "source restore transaction did not complete")
        self.restored = self.inventory()
        restored_evidence = self.predicate_evidence()
        evidence = {
            "typed": typed_evidence(self.sql),
            "metadata": restored_evidence[1],
            "extensions": restored_evidence[2],
            "dependencies": dependency_evidence(self.sql),
        }
        assert_exact_post_restore(self.baseline, self.restored,
                                  self.source_evidence, evidence, source_shape=True)
        _require(self.sql(f'SELECT "read" FROM messages WHERE id={self.message_id};') == "t",
                 "confirmed GET not recovered")
        _require(self.flight.state() == self.flight_result["state"],
                 "confirmed worker queue not recovered")
        self.outcome = "exact_source_restore_verified"
        self.verify_continuity(identity)
        return True


def rehearse_exact_source_recovery(preparation, message_id, flight, scenario="success"):
    port = ExactSourceRecoveryPort(preparation, message_id, flight, scenario)
    if scenario in {"wrong-predicate", "wrong-ddl"}:
        pass
    elif scenario not in {
        "success", "restore-transaction-failure", "postcommit-mismatch", "fd-mismatch",
    }:
        raise StateError("unsupported recovery adversary")
    try:
        try:
            G5Lifecycle().execute(port.request, port)
        except RecoveryRequired as error:
            _require(scenario in RESTORED_SCENARIOS
                     and str(error) == (
                         "migration rejected; previous data restored, writers remain closed"
                     ), "unexpected lifecycle recovery result")
        except Exception as error:
            expected = {
                "restore-transaction-failure": "verified reconstruction transaction rejected by injected division by zero",
                "postcommit-mismatch": "post-commit exact source fingerprint mismatch",
                "fd-mismatch": "backup descriptor identity changed",
            }.get(scenario)
            if expected is None or expected not in str(error):
                raise
            if scenario == "restore-transaction-failure":
                _require(type(error) is InjectedRestoreFailure,
                         "restore failure not positively classified")
            if scenario == "restore-transaction-failure":
                _require(port.inventory() == port.candidate,
                         "failed restore transaction did not retain the candidate")
            elif scenario == "postcommit-mismatch":
                _require(port.restored != port.baseline,
                         "post-commit mismatch was not observed")
            else:
                _require(port.candidate is not None and port.inventory() == port.candidate,
                         "FD mismatch mutated the candidate source")
        else:
            raise StateError("source rejection did not remain closed")
        _require(CutoverStore(port.request.host_root).show().phase is Phase.RECOVERY_REQUIRED,
                 "source recovery phase missing")
        _require(port.verify_drain() is True, "writers reopened after recovery outcome")
        if scenario in RESTORED_SCENARIOS:
            _require(port.outcome == "exact_source_restore_verified",
                     "post-commit exact source verification failed")
        port.check_source()
        print(json.dumps({
            "outcome": port.outcome or scenario,
            "source_catalog_sha256": port.baseline["hash"],
            "restored_catalog_sha256": (
                port.restored["hash"] if isinstance(port.restored, dict) else None
            ),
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
    parser.add_argument("--scenario", choices=sorted(LIVE_SCENARIOS), default="success")
    args = parser.parse_args(argv)
    try:
        run_case(args.workspace, in_flight=True, source_restore=True,
                 exact_source_recovery=True, exact_recovery_scenario=args.scenario)
    except Exception as error:
        print(f"exact source recovery failed closed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
