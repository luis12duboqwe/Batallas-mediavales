"""Adversarial checks for the disposable exact-catalog experiment."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import ci_g5_exact_catalog_reconstruction as ci
from ops import ci_g5_full_schema_restore as full
from ops.ci_g5_full_schema_restore import RehearsalError
from ops.ci_g5_logical_clone import require_distinct, restore_empty
from ops.g5_adoption_observer import _schema_fingerprint
from test_g5_catalog_equivalence_predicate import _array, _const, _evidence, _relabel


def evidence(source=True):
    result = _evidence(source)
    clauses = []
    for attnum, typmod, words in zip((7, 4), (28, 259), ci._WORDS):
        var = (f"{{VAR :varno 1 :varattno {attnum} :vartype 1043 :vartypmod {typmod} "
               f":varcollid 100 :varlevelsup 0 :varnosyn 1 :varattnosyn {attnum} :location 1}}")
        clauses.append(
            "{SCALARARRAYOPEXPR :opno 98 :opfuncid 67 :hashfuncid 0 :negfuncid 0 "
            f":useOr true :inputcollid 100 :args ({_relabel(var, 2 if source else 1)} "
            f"{_array(words, source)}) :location 5" + "}")
    result["index"]["predicate"] = (
        f"{{BOOLEXPR :boolop and :args ({' '.join(clauses)}) :location -1}}")
    return result


def test_both_supported_forms_and_exact_expected_values():
    original, cast = evidence(), evidence(False)
    assert ci.typed_compare(original, deepcopy(original), "migration")
    assert ci.typed_compare(original, cast, "casts")
    with pytest.raises(RehearsalError):
        ci.typed_compare(original, cast, "migration")
    with pytest.raises(RehearsalError):
        ci.typed_compare(original, original, "casts")
    # Identical attacker-chosen literals on both sides are not sufficient.
    changed = deepcopy(original)
    tree = changed["index"]["predicate"]
    changed["index"]["predicate"] = tree.replace("111 112 101 110", "111 112 101 111", 1)
    assert changed["index"]["predicate"] != tree
    with pytest.raises(RehearsalError, match="migration"):
        ci.typed_compare(changed, deepcopy(changed), "migration")


def test_raw_node_hash_is_diagnostic_and_requires_valid_evidence():
    original = evidence()
    changed = deepcopy(original)
    changed["index"]["predicate"] = changed["index"]["predicate"].replace(":location 1", ":location 2", 1)
    assert ci.typed_compare(original, changed, "migration")
    assert ci.predicate_node_hash(original) != ci.predicate_node_hash(changed)
    changed["builtin_ok"] = False
    with pytest.raises(RehearsalError):
        ci.predicate_node_hash(changed)


@pytest.mark.parametrize("old,new", [
    ("open", "nope"),
    ("[PRIVACY] Consulta sobre privacidad", "[PRIVACY] Consulta sobre privacidaz"),
])
def test_wrong_status_or_subject_rejected_even_when_both_agree(old, new):
    source = evidence()
    tree = source["index"]["predicate"]
    source["index"]["predicate"] = tree.replace(_const(old), _const(new), 1)
    assert source["index"]["predicate"] != tree
    with pytest.raises(RehearsalError):
        ci.typed_compare(source, deepcopy(source), "migration")


def test_false_predicate_and_missing_index_rejected():
    source, target = evidence(), evidence()
    target["index"]["predicate"] = "false"
    with pytest.raises(RehearsalError):
        ci.typed_compare(source, target, "migration")
    target["index"] = None
    with pytest.raises(RehearsalError):
        ci.typed_compare(source, target, "migration")
    with pytest.raises(RehearsalError):
        ci.split_catalog(("unrelated; Type: TABLE; Schema: public; Owner: postgres",))


def test_invalid_unique_index_metadata_rejected(monkeypatch):
    monkeypatch.setattr(ci, "index_metadata", lambda fixture: {
        "table_schema": "public", "table": "support_cases", "method": "btree",
        "unique": False, "primary": False, "exclusion": False, "valid": True,
        "ready": True, "live": True, "nkeys": 2, "natts": 2,
        "keys": [{"definition": "requester_id"}, {"definition": "subject"}],
    })
    with pytest.raises(RehearsalError, match="index metadata"):
        ci.metadata(None)


def test_outgoing_dependency_whitelist_rejects_missing_extra_or_altered():
    expected = [["a", "table column", "public", "support_cases",
                 "public.support_cases." + name]
                for name in ("requester_id", "status", "subject", "subject")]
    fixture = SimpleNamespace(admin=SimpleNamespace(scalar=lambda sql: json.dumps(expected)))
    assert ci.dependencies(fixture) == expected
    for changed in (expected[:-1], expected + [expected[0]],
                    [["n", *expected[0][1:]]] + expected[1:], "invalid"):
        fixture.admin.scalar = lambda sql, value=changed: json.dumps(value)
        with pytest.raises(RehearsalError):
            ci.dependencies(fixture)


def test_exact_gate_accepts_verified_fallback_but_not_partial_or_truthy_evidence():
    def result(revision, migration, casts):
        return {"revision": revision, "attempts": {
            "migration": {"exact_verified": migration}, "casts": {"exact_verified": casts}}}

    results = [result(ci.PREVIOUS, False, True), result(ci.CANDIDATE, True, False)]
    assert ci.exact_gate(results)
    assert not ci.exact_gate(results[:1])
    assert not ci.exact_gate([results[0], results[0]])
    assert not ci.exact_gate([result(ci.PREVIOUS, 1, False), results[1]])
    assert not ci.exact_gate([result(ci.PREVIOUS, False, False), results[1]])
    results[0]["attempts"].pop("casts")
    assert not ci.exact_gate(results)


@pytest.mark.parametrize("problem", [None, "parent_mode", "workspace_mode",
                                     "workspace_owner", "workspace_symlink", "linked"])
def test_anonymous_snapshot_requires_private_directory_and_never_unlinks(monkeypatch, problem):
    class Stream(io.BytesIO):
        def fileno(self):
            return 44

    calls = []

    class FakeOS:
        O_RDONLY = os.O_RDONLY
        O_DIRECTORY = os.O_DIRECTORY
        O_NOFOLLOW = os.O_NOFOLLOW
        O_TMPFILE = os.O_TMPFILE
        O_EXCL = os.O_EXCL
        O_RDWR = os.O_RDWR

        def open(self, path, flags, mode=0o777, *, dir_fd=None):
            calls.append(("open", path, flags, mode, dir_fd))
            if dir_fd is None:
                return 10
            if dir_fd == 10:
                if problem == "workspace_symlink":
                    raise OSError("symlink refused")
                return 11
            assert path == "." and dir_fd == 11
            assert flags & self.O_TMPFILE == self.O_TMPFILE
            assert flags & self.O_EXCL and mode == 0o600
            return 12

        def mkdir(self, path, mode, *, dir_fd):
            calls.append(("mkdir", path, mode, dir_fd))

        def fstat(self, fd):
            if fd == 10:
                return SimpleNamespace(st_uid=42, st_mode=0o40775 if problem == "parent_mode" else 0o40755)
            if fd == 11:
                return SimpleNamespace(st_uid=43 if problem == "workspace_owner" else 42,
                                       st_mode=0o40755 if problem == "workspace_mode" else 0o40700)
            return SimpleNamespace(st_nlink=1 if problem == "linked" else 0,
                                   st_dev=1, st_ino=2, st_size=5)

        def getuid(self):
            return 42

        def dup(self, fd):
            assert fd == 12
            return 13

        def fdopen(self, fd, mode):
            assert (fd, mode) == (13, "wb")
            return Stream()

        def fsync(self, fd):
            assert fd == 44

        def close(self, fd):
            calls.append(("close", fd))

    class Receipt:
        def __init__(self, *args):
            self.path = args[0]

        def read_verified(self, fd):
            assert fd == 12

    monkeypatch.setattr(ci, "os", FakeOS())
    monkeypatch.setattr(ci, "Snapshot", Receipt)
    if problem is None:
        receipt, fd = ci.anonymous_snapshot(b"PGDMP")
        assert fd == 12 and str(receipt.path) == "<anonymous>"
        assert ("close", 10) in calls and ("close", 11) in calls
        assert ("close", 12) not in calls
    else:
        with pytest.raises((RehearsalError, OSError)):
            ci.anonymous_snapshot(b"PGDMP")
        assert ("close", 10) in calls
        if problem == "linked":
            assert ("close", 12) in calls
    assert not any(call[0] in ("unlink", "rmdir") for call in calls)


def test_rehearsal_refuses_caller_selected_archive(monkeypatch):
    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", lambda *args: pytest.fail("fixture created"))
    with pytest.raises(RehearsalError, match="unsupported revision"):
        ci.rehearse("image", Path("attacker-selected"))


@pytest.mark.parametrize("change", [
    lambda e: e.update(builtin_ok=False),
    lambda e: e.update(version=160000),
    lambda e: e.update(database_collation=[]),
    lambda e: e["index"].update(table_name="other"),
    lambda e: e["index"].update(predicate=e["index"]["predicate"].replace(":opno 98", ":opno 99", 1)),
    lambda e: e["index"].update(predicate=e["index"]["predicate"] + " garbage"),
    lambda e: e["index"].update(attributes=[]),
])
def test_typed_metadata_and_tree_mutations_fail(change):
    original, target = evidence(), evidence()
    change(target)
    with pytest.raises(RehearsalError):
        ci.typed_compare(original, target, "migration")


def test_fixed_transactions_have_no_cascade_or_external_input():
    assert set(ci.TRANSACTIONS) == {"migration", "casts", "rollback_probe"}
    for sql in ci.TRANSACTIONS.values():
        assert sql.startswith("BEGIN; ")
        assert "DROP INDEX public.uq_support_privacy_active_user_subject;" in sql
        assert sql.endswith("COMMIT;")
        assert "CASCADE" not in sql
        assert sql.count("CREATE UNIQUE INDEX") == 1
    assert "SELECT 1/0" in ci.TRANSACTIONS["rollback_probe"]
    assert ci._MIGRATION_EMITTED.decode() in ci.TRANSACTIONS["migration"]
    assert "::varchar::text" in ci.TRANSACTIONS["casts"]


@pytest.mark.parametrize("logs,expected", [
    (b"LOG:  statement: " + ci._MIGRATION_EMITTED + b"\n", True),
    (b"LOG:  statement: " + ci._MIGRATION_EMITTED + b";\n", False),
    (b"", False),
    ((b"LOG:  statement: " + ci._MIGRATION_EMITTED + b"\n") * 2, False),
])
def test_capture_requires_one_exact_emitted_statement(monkeypatch, logs, expected):
    container = "a" * 64
    monkeypatch.setattr(ci, "docker", lambda args: SimpleNamespace(stderr=logs))
    fixture = SimpleNamespace(name=container, admin=SimpleNamespace(container=container))
    assert ci.migration_ddl_capture(fixture, {"container": container}) is expected


def _startup_simulator(monkeypatch, fault=None):
    cid, nid, volume = "a" * 64, "b" * 64, "c" * 64
    image = "sha256:" + "d" * 64
    commands, sql = [], []
    started = False

    class Admin:
        container = "replaceable-container"

        def sql(self, statement, *args, **kwargs):
            sql.append((self.container, statement))
            return SimpleNamespace(returncode=0, stdout=b"*\n")

        def scalar(self, statement):
            sql.append((self.container, statement))
            return "150020"

    class Fixture:
        def __init__(self):
            self.name = "replaceable-container"
            self.network = "replaceable-network"
            self.label = "bm.g5.full-schema=owned"
            self.resources = []
            self.admin = Admin()

        def database_identity(self):
            sql.append((self.admin.container, "database identity"))
            return "db"

    fixture = Fixture()

    def docker(args, **kwargs):
        nonlocal started
        commands.append(args)
        if args[:2] == ["image", "inspect"]:
            assert args[2] == ci.PG_IMAGE
            value = [{"Id": image, "RepoDigests": [] if fault == "image" else [ci.PG_IMAGE]}]
        elif args[:2] == ["network", "create"]:
            return SimpleNamespace(returncode=0, stdout=(nid if fault != "network_ack" else "").encode())
        elif args[:2] == ["network", "inspect"]:
            assert args[2] == nid
            members = {cid: {}} if started else {}
            if fault == "extra_member" and started:
                members["e" * 64] = {}
            value = [{"Id": nid, "Name": fixture.network, "Internal": fault != "external",
                      "Labels": {"bm.g5.full-schema": "owned"}, "Containers": members}]
        elif args[0] == "create":
            assert args[args.index("--network") + 1] == nid
            assert args[-1] == image
            return SimpleNamespace(returncode=0, stdout=(cid if fault != "container_ack" else "").encode())
        elif args[:3] == ["inspect", "--type", "container"]:
            assert args[3] == cid
            value = [{"Id": cid, "Image": image, "State": {"Running": started},
                      "Config": {"Labels": {"bm.g5.full-schema":
                                            "replacement" if fault == "label" else "owned"}},
                      "HostConfig": {"NetworkMode": nid,
                                     "PortBindings": {"5432/tcp": []} if fault == "port" else None},
                      "NetworkSettings": {"Networks": {fixture.network: {
                          "NetworkID": "e" * 64 if fault == "network" else (nid if started else "")}}},
                      "Mounts": [{"Type": "volume", "Destination": "/var/lib/postgresql/data",
                                  "Name": volume, "Source": "/owned-volume"}]}]
        elif args[:2] == ["volume", "inspect"]:
            assert args[2] == volume
            value = [{"Name": volume, "Driver": "local", "Mountpoint": "/owned-volume"}]
        elif args[0] == "start":
            assert args == ["start", cid]
            started = True
            if fault == "start_ack":
                raise TimeoutError("start acknowledgement lost")
            return SimpleNamespace(returncode=0, stdout=b"")
        else:
            pytest.fail(f"unexpected Docker operation: {args}")
        return SimpleNamespace(returncode=0, stdout=json.dumps(value).encode())

    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", Fixture)
    monkeypatch.setattr(ci, "docker", docker)
    monkeypatch.setattr(ci, "identity", lambda _: {"container": cid, "network": nid})
    return fixture, cid, nid, commands, sql


def test_owned_start_binds_ids_before_any_database_commands(monkeypatch):
    fixture, cid, nid, commands, sql = _startup_simulator(monkeypatch)
    assert ci.start_owned(fixture) == {"container": cid, "network": nid}
    assert fixture.name == fixture.admin.container == cid
    assert sql and all(container == cid for container, _ in sql)
    assert ["start", cid] in commands
    assert all(call[-1] != "replaceable-container" for call in commands if call[0] in ("start", "exec"))


def test_missing_pinned_pg_image_blocks_before_creating_resources(monkeypatch):
    fixture, _, _, commands, sql = _startup_simulator(monkeypatch, "image")
    with pytest.raises(RehearsalError, match="pinned local PG15"):
        ci.start_owned(fixture)
    assert not sql and not fixture.resources
    assert commands == [["image", "inspect", ci.PG_IMAGE]]


@pytest.mark.parametrize("fault", [
    "network_ack", "container_ack", "external", "extra_member", "label", "port", "network",
    "start_ack",
])
def test_owned_start_refuses_uncertain_infrastructure_before_sql(monkeypatch, fault):
    fixture, _, _, commands, sql = _startup_simulator(monkeypatch, fault)
    with pytest.raises((RehearsalError, TimeoutError)):
        ci.start_owned(fixture)
    assert not sql
    assert fixture.resources
    assert not any(call[0] in ("rm",) or call[:2] == ["network", "rm"] for call in commands)


def _migration_simulator(monkeypatch, *, start_code=0, running=False,
                         label_ok=True, create_id=True):
    source_id, executor_id = "a" * 64, "b" * 64
    expected = {"container": source_id}
    fixture = SimpleNamespace(
        name=source_id, admin=SimpleNamespace(container=source_id, scalar=lambda _: ci.PREVIOUS),
        label="bm.g5.full-schema=owned", executor="mutable-executor-name",
        image="sha256:" + "c" * 64)
    row = {"Id": executor_id, "Image": fixture.image,
           "Config": {"Labels": {"bm.g5.full-schema": "owned" if label_ok else "replacement"}},
           "HostConfig": {"NetworkMode": "container:" + source_id},
           "State": {"Running": running}}
    calls = []

    def docker(args, **kwargs):
        calls.append(args)
        if args[0] == "create":
            return SimpleNamespace(returncode=0, stdout=(executor_id if create_id else "").encode())
        if args[0] == "inspect":
            assert args[-1] == executor_id
            return SimpleNamespace(stdout=json.dumps([row]).encode())
        if args[0] == "start":
            assert args == ["start", "--attach", executor_id]
            return SimpleNamespace(returncode=start_code)
        if args[0] == "rm":
            assert args == ["rm", executor_id]
            return SimpleNamespace(returncode=0)
        pytest.fail(f"unexpected Docker operation: {args}")

    monkeypatch.setattr(ci, "identity", lambda _: expected)
    monkeypatch.setattr(ci, "docker", docker)
    monkeypatch.setattr(ci, "Fixture", SimpleNamespace)
    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    return fixture, expected, calls, executor_id


@pytest.mark.parametrize("start_code", [0, 1])
def test_executor_success_and_migration_failure_remove_only_verified_id(monkeypatch, start_code):
    fixture, expected, calls, executor = _migration_simulator(monkeypatch, start_code=start_code)
    if start_code:
        with pytest.raises(RehearsalError, match="migration failed"):
            ci.migrate_owned(fixture, expected, ci.PREVIOUS)
    else:
        ci.migrate_owned(fixture, expected, ci.PREVIOUS)
    create = calls[0]
    assert create[create.index("--network") + 1] == "container:" + expected["container"]
    assert calls[-1] == ["rm", executor]
    assert fixture.executor_uncertain is False


@pytest.mark.parametrize("running,label_ok,create_id", [
    (True, True, True), (False, False, True), (False, True, False),
])
def test_uncertain_executor_is_never_removed(monkeypatch, running, label_ok, create_id):
    fixture, expected, calls, _ = _migration_simulator(
        monkeypatch, running=running, label_ok=label_ok, create_id=create_id)
    with pytest.raises(RehearsalError):
        ci.migrate_owned(fixture, expected, ci.PREVIOUS)
    assert fixture.executor_uncertain is True
    assert not any(call[0] == "rm" for call in calls)


def test_name_replacement_after_check_cannot_target_replacement(monkeypatch):
    fixture, expected, calls, _ = _migration_simulator(monkeypatch)
    fixture.name = "replacement-by-name"
    with pytest.raises(RehearsalError, match="not pinned"):
        ci.migrate_owned(fixture, expected, ci.PREVIOUS)
    assert calls == []


def test_reconstruction_executes_by_pinned_id_after_name_replacement(monkeypatch):
    source_id = {"container": "a" * 64, "network": "b", "volume": "c", "system_identifier": "d"}
    target_id = {"container": "e" * 64, "network": "f", "volume": "g", "system_identifier": "h"}
    commands, replaced = [], []

    class Owned:
        def __init__(self, container):
            self.name = container
            self.admin = full.Admin(container)

    source, target = Owned(source_id["container"]), Owned(target_id["container"])
    observed = {"inventory": {"catalog": "ok"}, "index": "ok",
                "extensions": "ok", "dependencies": "ok", "typed": "ok"}

    def docker(args, **kwargs):
        commands.append(args)
        assert args[0] == "exec"
        assert args[1] in (source_id["container"], target_id["container"])
        return SimpleNamespace(stdout=b"0")

    def stable(*args):
        replaced.append("docker name now points elsewhere")

    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", Owned)
    monkeypatch.setattr(ci, "check_stable", stable)
    monkeypatch.setattr(ci, "identity", lambda fixture: target_id)
    monkeypatch.setattr(ci, "observe", lambda fixture: observed)
    monkeypatch.setattr(ci, "assert_same_data", lambda *args: None)
    monkeypatch.setattr(ci, "split_catalog", lambda catalog: catalog)
    monkeypatch.setattr(ci, "typed_compare", lambda *args: True)
    monkeypatch.setattr(full, "docker", docker)
    assert ci.reconstruct(source, target, source_id, target_id, observed, observed, "migration") == observed
    assert replaced and commands[-1][1] == target_id["container"]
    assert commands[-1][-1] == ci.TRANSACTIONS["migration"]


def test_executor_timeout_retains_running_verified_executor(monkeypatch):
    fixture, expected, calls, executor = _migration_simulator(monkeypatch)
    original = ci.docker
    inspect_count = 0

    def docker(args, **kwargs):
        nonlocal inspect_count
        if args[0] == "inspect":
            inspect_count += 1
            result = original(args, **kwargs)
            row = json.loads(result.stdout)
            if inspect_count > 1:
                row[0]["State"]["Running"] = True
            return SimpleNamespace(stdout=json.dumps(row).encode())
        if args[0] == "start":
            calls.append(args)
            raise TimeoutError("lost acknowledgement")
        return original(args, **kwargs)

    monkeypatch.setattr(ci, "docker", docker)
    with pytest.raises(RehearsalError, match="executor cleanup uncertain"):
        ci.migrate_owned(fixture, expected, ci.PREVIOUS)
    assert ["start", "--attach", executor] in calls
    assert not any(call[0] == "rm" for call in calls)
    assert fixture.executor_uncertain is True


def test_executor_identity_drift_after_start_prevents_cleanup(monkeypatch):
    fixture, expected, calls, _ = _migration_simulator(monkeypatch)
    original = ci.docker
    inspect_count = 0

    def docker(args, **kwargs):
        nonlocal inspect_count
        result = original(args, **kwargs)
        if args[0] == "inspect":
            inspect_count += 1
            row = json.loads(result.stdout)
            if inspect_count > 1:
                row[0]["Config"]["Labels"]["bm.g5.full-schema"] = "replacement"
            return SimpleNamespace(stdout=json.dumps(row).encode())
        return result

    monkeypatch.setattr(ci, "docker", docker)
    with pytest.raises(RehearsalError, match="executor cleanup uncertain"):
        ci.migrate_owned(fixture, expected, ci.PREVIOUS)
    assert not any(call[0] == "rm" for call in calls)
    assert fixture.executor_uncertain is True


class FixtureStub:
    def __init__(self):
        self.statements = []
        self.dependencies = "0"
        self.admin = self

    def scalar(self, sql):
        assert "pg_catalog.pg_depend" in sql
        return self.dependencies

    def sql(self, sql):
        self.statements.append(sql)


def test_reconstruction_refuses_drift_alias_dependencies_and_arbitrary_sql(monkeypatch):
    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", FixtureStub)
    checks = []
    monkeypatch.setattr(ci, "check_stable", lambda fixture, ident, expected: checks.append(fixture))
    monkeypatch.setattr(ci, "identity", lambda fixture: target_id)
    monkeypatch.setattr(ci, "observe", lambda fixture: {"observed": True})
    monkeypatch.setattr(ci, "assert_same_data", lambda *args: None)
    monkeypatch.setattr(ci, "split_catalog", lambda catalog: catalog)
    monkeypatch.setattr(ci, "typed_compare", lambda *args: True)
    observed = {"inventory": {"catalog": "ok"}, "index": "ok",
                "extensions": "ok", "dependencies": "ok", "typed": "ok"}
    source_id = {"container": "a" * 64, "network": "b", "volume": "c", "system_identifier": "d"}
    target_id = {"container": "e" * 64, "network": "f", "volume": "g", "system_identifier": "h"}
    source, target = FixtureStub(), FixtureStub()
    source.name = source.container = source_id["container"]
    target.name = target.container = target_id["container"]
    with pytest.raises(RehearsalError):
        ci.reconstruct(source, target, source_id, target_id, observed, observed, "DROP TABLE worlds")
    with pytest.raises(RehearsalError):
        ci.reconstruct(source, target, source_id, source_id, observed, observed, "migration")
    altered = deepcopy(observed)
    altered["index"] = "attacker index"
    with pytest.raises(RehearsalError, match="metadata"):
        ci.reconstruct(source, target, source_id, target_id, observed, altered, "migration")
    source.dependencies = "1"
    with pytest.raises(RehearsalError, match="dependents"):
        ci.reconstruct(source, target, source_id, target_id, observed, observed, "migration")
    source.dependencies = "0"
    target.dependencies = "1"
    with pytest.raises(RehearsalError, match="dependents"):
        ci.reconstruct(source, target, source_id, target_id, observed, observed, "migration")
    assert target.statements == []
    target.dependencies = "0"
    assert ci.reconstruct(source, target, source_id, target_id, observed, observed, "migration") == {"observed": True}
    assert target.statements == [ci.TRANSACTIONS["migration"]]
    assert checks[-3:] == [source, target, source]


def test_unhosted_never_accesses_docker(monkeypatch):
    monkeypatch.setattr(ci, "is_hosted_ci", lambda: False)
    monkeypatch.setattr(ci, "docker", lambda *a, **k: pytest.fail("Docker accessed"))
    assert ci.main() == 2
    with pytest.raises(RehearsalError, match="hosted"):
        ci.rehearse("unused", Path("unused"))


def test_missing_original_ddl_capture_blocks_before_destination(monkeypatch):
    created, cleaned = [], []

    class Source:
        def __init__(self, image):
            self.admin = self
            self.resources = ["owned"]
            created.append(self)

        def start(self):
            pass

        def sql(self, *args):
            pass

        def scalar(self, sql):
            return "ddl" if sql == "SHOW log_statement;" else "150001"

        def migrate(self, revision):
            assert revision == ci.PREVIOUS

    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", Source)
    monkeypatch.setattr(ci, "identity", lambda fixture: "source-id")
    monkeypatch.setattr(ci, "start_owned", lambda fixture: "source-id")
    monkeypatch.setattr(ci, "migrate_owned", lambda fixture, ident, rev: fixture.migrate(rev))
    monkeypatch.setattr(ci, "migration_ddl_capture", lambda fixture, ident: False)
    monkeypatch.setattr(ci, "cleanup", lambda fixture, ident: cleaned.append((fixture, ident)))
    with pytest.raises(RehearsalError, match="byte capture"):
        ci.rehearse("image")
    assert len(created) == 1
    assert cleaned == [(created[0], "source-id")]


def test_partial_fixture_is_retained_and_stops(monkeypatch):
    class Broken:
        def __init__(self, image):
            self.resources = []

        def start(self):
            self.resources.append(("network", "unknown"))
            raise RuntimeError("lost create acknowledgement")

    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", Broken)
    monkeypatch.setattr(ci, "start_owned", lambda fixture: fixture.start())
    monkeypatch.setattr(ci, "cleanup", lambda *args: pytest.fail("unverified cleanup"))
    with pytest.raises(RehearsalError, match="retained; cleanup uncertain"):
        ci.rehearse("image")


def test_uncertain_executor_also_retains_source(monkeypatch):
    class Source:
        def __init__(self, image):
            self.admin = self
            self.resources = ["owned"]
            self.executor_uncertain = False

        def start(self):
            pass

        def sql(self, *args):
            pass

        def scalar(self, sql):
            return "ddl" if sql == "SHOW log_statement;" else "150001"

    def migrate(fixture, *args):
        fixture.executor_uncertain = True
        raise RehearsalError("executor uncertain")

    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", Source)
    monkeypatch.setattr(ci, "start_owned", lambda fixture: "source-id")
    monkeypatch.setattr(ci, "migrate_owned", migrate)
    monkeypatch.setattr(ci, "cleanup", lambda *args: pytest.fail("unverified cleanup"))
    with pytest.raises(RehearsalError, match="source fixture retained"):
        ci.rehearse("image")


def test_snapshot_verification_failure_still_cleans_source(monkeypatch):
    cleaned, closed = [], []

    class Source:
        def __init__(self, image):
            self.admin = self
            self.resources = ["owned"]
            self.name = "source"

        def start(self):
            pass

        def sql(self, *args):
            pass

        def scalar(self, sql):
            if sql == "SHOW log_statement;":
                return "ddl"
            if sql == "SHOW server_version_num;":
                return "150001"
            return "app-confirmed"

        def migrate(self, revision):
            pass

        def seed(self):
            pass

        def fence(self):
            return self

        def engage(self):
            pass

        def dump(self, *args):
            return b"archive"

    class Receipt:
        def open_verified(self):
            return 37

        def read_verified(self, fd):
            raise RehearsalError("snapshot changed")

    monkeypatch.setattr(ci, "is_hosted_ci", lambda: True)
    monkeypatch.setattr(ci, "Fixture", Source)
    monkeypatch.setattr(ci, "identity", lambda fixture: "source-id")
    monkeypatch.setattr(ci, "start_owned", lambda fixture: "source-id")
    monkeypatch.setattr(ci, "migrate_owned", lambda fixture, ident, rev: fixture.migrate(rev))
    monkeypatch.setattr(ci, "migration_ddl_capture", lambda fixture, ident: True)
    monkeypatch.setattr(ci, "require_bound", lambda *args: None)
    monkeypatch.setattr(ci, "observe", lambda fixture: {})
    monkeypatch.setattr(ci, "check_stable", lambda *args: None)
    monkeypatch.setattr(ci, "anonymous_snapshot", lambda payload: (Receipt(), 37))
    monkeypatch.setattr(ci.os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(ci, "cleanup", lambda fixture, ident: cleaned.append(ident))
    with pytest.raises(RehearsalError, match="snapshot changed"):
        ci.rehearse("image")
    assert closed == [37]
    assert cleaned == ["source-id"]


@pytest.mark.parametrize("field", ["rows", "sequences", "database", "namespace", "catalog"])
def test_complete_inventory_drift_rejected(field, monkeypatch):
    inv = {"rows": {"t": "[]"}, "sequences": {"s": "1:t"},
           "database": "{}", "namespace": "{}", "catalog": ("a",)}
    before = {"inventory": inv, "index": {"x": 1}, "extensions": [], "dependencies": [], "typed": {},
              "fingerprint": "a" * 64}
    after = deepcopy(before)
    after["inventory"][field] = "changed"
    monkeypatch.setattr(ci, "typed_compare", lambda *args: True)
    if field == "catalog":
        assert ci.compare(before, after, "migration") is False
    else:
        with pytest.raises(RehearsalError):
            ci.compare(before, after, "migration")


def test_exact_planner_fingerprint_never_normalizes_order(monkeypatch):
    inv = {"rows": {"t": "[]"}, "sequences": {"s": "1:t"},
           "database": "{}", "namespace": "{}", "catalog": ("a", "b")}
    before = {"inventory": inv, "index": {"x": 1}, "extensions": [], "dependencies": [], "typed": {},
              "fingerprint": "a" * 64}
    after = deepcopy(before)
    after["fingerprint"] = "b" * 64
    monkeypatch.setattr(ci, "typed_compare", lambda *args: True)
    assert ci.compare(before, after, "migration") is False
    after["fingerprint"] = before["fingerprint"]
    assert ci.compare(before, after, "migration") is True
    for field in ("index", "extensions", "dependencies"):
        changed = deepcopy(after)
        changed[field] = "changed"
        with pytest.raises(RehearsalError):
            ci.compare(before, changed, "migration")
    index = "CREATE UNIQUE INDEX fixed ON public.t (id);\n"
    first = index + "CREATE TABLE public.u (id integer);\n"
    second = "CREATE TABLE public.u (id integer);\n" + index
    assert _schema_fingerprint(first) != _schema_fingerprint(second)


def test_duplicate_rows_and_unexpected_constraint_are_not_accepted(monkeypatch):
    inv = {"rows": {"t": '[{"id": 1}]'}, "sequences": {"s": "1:true"},
           "database": "{}", "namespace": "{}", "catalog": ("table",)}
    before = {"inventory": inv, "index": {}, "extensions": [], "dependencies": [], "typed": {},
              "fingerprint": "a" * 64}
    after = deepcopy(before)
    monkeypatch.setattr(ci, "typed_compare", lambda *args: True)
    after["inventory"]["rows"]["t"] = '[{"id": 1}, {"id": 1}]'
    with pytest.raises(RehearsalError, match="rows"):
        ci.compare(before, after, "migration")
    after = deepcopy(before)
    after["inventory"]["catalog"] += ("unexpected CHECK constraint",)
    assert ci.compare(before, after, "migration") is False


@pytest.mark.skipif(os.environ.get("G5_EXACT_LIVE") != "1", reason="hosted PG15 opt-in required")
def test_live_transactional_rollback_and_external_dependency():
    assert ci.is_hosted_ci()
    sha = ci.command(["git", "-C", str(ci.ROOT), "rev-parse", "HEAD"]).stdout.decode().strip()
    image = ci._single(ci.docker(["image", "inspect", "bm-g5-full-schema-head:" + sha]).stdout)["Id"]
    source, target = fixtures = (ci.Fixture(image), ci.Fixture(image))
    ids = [None, None]
    fd = None
    try:
        ids[0] = ci.start_owned(source)
        ci.migrate_owned(source, ids[0], ci.PREVIOUS)
        source.seed()
        source.fence().engage()
        baseline = ci.observe(source)
        receipt, fd = ci.anonymous_snapshot(source.dump("--format=custom"))
        ids[1] = ci.start_owned(target)
        target.fence().engage()
        require_distinct(*ids)
        restore_empty(target, ids[1], receipt, fd)
        before = ci.observe(target)
        with pytest.raises(RehearsalError):
            ci.reconstruct(source, target, ids[0], ids[1], baseline, before, "rollback_probe")
        ci.check_stable(target, ids[1], before)
        ci.check_stable(source, ids[0], baseline)
        target.admin.sql("CREATE SCHEMA g5_outside; "
                         "CREATE VIEW g5_outside.v AS SELECT * FROM public.worlds;")
        with pytest.raises(RehearsalError, match="outside fixture scope"):
            ci.reconstruct(source, target, ids[0], ids[1], baseline, before, "migration")
        target.admin.sql("DROP SCHEMA g5_outside CASCADE;")
        ci.check_stable(target, ids[1], before)
        ci.check_stable(source, ids[0], baseline)
        target.admin.sql(
            "DROP INDEX public.uq_support_privacy_active_user_subject; "
            "CREATE INDEX uq_support_privacy_active_user_subject "
            "ON public.support_cases (requester_id, subject) WHERE false;")
        with pytest.raises(RehearsalError, match="index metadata"):
            ci.metadata(target)
        with pytest.raises(RehearsalError):
            ci.typed_compare(baseline["typed"], ci.typed_evidence(target), "casts")
        # The deliberately damaged destination is discarded, never reused.
        target.admin.sql("CREATE TABLE public.wonder_funding (id integer);")
        with pytest.raises(RehearsalError, match="real Alembic migration failed"):
            ci.migrate_owned(target, ids[1], ci.CANDIDATE)
        assert target.executor_uncertain is False
        listing = ci.docker(["ps", "-a", "--filter", "label=" + target.label,
                             "--format", "{{.ID}}"]).stdout.decode().splitlines()
        assert len(listing) == 1
        assert ids[1]["container"].startswith(listing[0])
        ci.check_stable(source, ids[0], baseline)
        receipt.read_verified(fd)
    finally:
        if fd is not None:
            os.close(fd)
        for fixture, expected in reversed(list(zip(fixtures, ids))):
            if expected is not None:
                assert not getattr(fixture, "executor_uncertain", False), (
                    "executor cleanup uncertain; fixture retained")
                ci.cleanup(fixture, expected)
