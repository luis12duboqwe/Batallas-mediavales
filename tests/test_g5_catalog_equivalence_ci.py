"""Fail-closed catalog comparisons and an explicitly opted-in hosted PG15 drill."""
from copy import deepcopy
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops import ci_g5_catalog_equivalence as ci
from ops.ci_g5_full_schema_restore import RehearsalError, Snapshot, canonical_schema
from ops.ci_g5_logical_clone import identity, require_distinct, restore_empty


def block(predicate="(a = 1)", prefix="CREATE UNIQUE INDEX x ON public.t (a)"):
    return (f"{ci.INDEX}; Type: INDEX; Schema: public; Owner: postgres\n--\n\n"
            f"{prefix} WHERE {predicate};")


def inventory(index=None):
    return {"rows": {"t": "[]"}, "sequences": {"s": "1:t"},
            "database": "db", "namespace": "public",
            "catalog": ("t; Type: TABLE; Schema: public; Owner: postgres\n--\n\nCREATE TABLE t();",
                        index or block())}


class FixtureStub:
    class Admin:
        def scalar(self, sql):
            return '[["plpgsql","1.0"]]'
    admin = Admin()


def compare_offline(monkeypatch, source, witness, clone, checker=lambda *a, **k: True):
    monkeypatch.setattr(ci, "index_metadata", lambda fixture: {"fixed": True})
    return ci.compare(source, witness, clone, FixtureStub(), FixtureStub(),
                      FixtureStub(), checker)


def test_only_predicate_may_differ_and_hashes_remain_actual(monkeypatch):
    source = inventory()
    restored = inventory(block("(a = 1::integer)"))
    result = compare_offline(monkeypatch, source, restored, deepcopy(restored))
    assert result["source_catalog_sha256"] != result["witness_catalog_sha256"]
    assert result["witness_catalog_sha256"] == result["clone_catalog_sha256"]
    assert result["target_predicate_typed_validation"] is True
    assert "equivalent_catalog_sha256" not in result


def test_image_provenance_is_explicitly_unverified(monkeypatch):
    source = inventory()
    result = compare_offline(monkeypatch, source, deepcopy(source), deepcopy(source))
    assert result["backend_image_provenance_verified"] is False
    assert "backend image provenance and its relationship to checkout HEAD are unverified" in result["blockers"]


@pytest.mark.parametrize("checker", [lambda *a, **k: False, lambda *a, **k: None,
                                      lambda *a, **k: 1])
def test_checker_must_explicitly_accept(monkeypatch, checker):
    with pytest.raises(RehearsalError, match="predicate"):
        compare_offline(monkeypatch, inventory(), inventory(), inventory(), checker)


def test_checker_must_validate_both_restores(monkeypatch):
    calls = []

    def checker(*args, **kwargs):
        calls.append(kwargs)
        return len(calls) == 1

    with pytest.raises(RehearsalError, match="predicate"):
        compare_offline(monkeypatch, inventory(), inventory(), inventory(), checker)
    assert len(calls) == 2
    assert calls[0] == {"schema": "public", "index_name": ci.INDEX}


@pytest.mark.parametrize("variant", [
    (), (block(), block()), (block().replace("Type: INDEX", "Type: TABLE"),),
    (block().replace("Owner: postgres", "Owner: postgres; extra"),),
    (block() + "\nDROP TABLE public.t;",),
    (block("(a = 1); SELECT 1"),),
    (block("(a = 1) /* comment */"),),
    (block("(a = 'a\\b')"),),
])
def test_missing_duplicate_or_unrecognized_target_blocks(variant):
    with pytest.raises(RehearsalError):
        ci.split_catalog(variant)


@pytest.mark.parametrize("field", ["rows", "sequences", "database", "namespace", "catalog"])
def test_any_other_drift_blocks(monkeypatch, field):
    source = inventory()
    clone = deepcopy(source)
    clone[field] = "changed"
    with pytest.raises(RehearsalError):
        compare_offline(monkeypatch, source, deepcopy(source), clone)


def test_nonpredicate_index_sql_and_metadata_are_checked(monkeypatch):
    source = inventory()
    altered = inventory(block(prefix="CREATE UNIQUE INDEX x ON public.t (a DESC)"))
    with pytest.raises(RehearsalError, match="non-predicate SQL"):
        compare_offline(monkeypatch, source, altered, deepcopy(altered))
    values = iter([{"key": "x"}, {"key": "y"}, {"key": "y"}])
    monkeypatch.setattr(ci, "index_metadata", lambda fixture: next(values))
    with pytest.raises(RehearsalError, match="metadata"):
        ci.compare(source, source, source, FixtureStub(), FixtureStub(), FixtureStub(),
                   lambda *a, **k: True)


def test_unhosted_entrypoint_never_accesses_docker(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setattr(ci, "docker", lambda *a, **k: pytest.fail("Docker accessed"))
    assert ci.main() == 2
    with pytest.raises(RehearsalError, match="hosted CI"):
        ci.rehearse("unused", Path("unused"), lambda *a, **k: True)


def test_extension_inventory_refuses_unknown_and_malformed_evidence():
    fixture = FixtureStub()
    fixture.admin = FixtureStub.Admin()
    fixture.admin.scalar = lambda sql: '[["plpgsql","1.0"],["pgcrypto","1.3"]]'
    with pytest.raises(RehearsalError, match="unsupported extensions"):
        ci.extension_inventory(fixture)
    fixture.admin.scalar = lambda sql: "{}"
    with pytest.raises(RehearsalError, match="unsupported extensions"):
        ci.extension_inventory(fixture)


@pytest.mark.skipif(os.environ.get("G5_CATALOG_LIVE") != "1",
                    reason="explicit hosted PG15 opt-in required")
def test_hosted_live_catalog_mutations():
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("CI") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    from ops.g5_catalog_equivalence import compare_predicates

    sha = ci.command(["git", "-C", str(ci.ROOT), "rev-parse", "HEAD"]).stdout.decode().strip()
    tag = "bm-g5-full-schema-head:" + sha
    image = ci._single(ci.docker(["image", "inspect", tag]).stdout)["Id"]
    fixtures = tuple(ci.Fixture(image) for _ in range(3))
    source, witness, clone = fixtures
    path = ci.ROOT / (".g5-catalog-test-" + uuid4().hex + ".dump")
    fd = None
    try:
        source.start()
        source.migrate(ci.PREVIOUS)
        source.seed()
        source.admin.sql("CREATE FUNCTION public.g5_ci_mutation() RETURNS integer "
                         "LANGUAGE sql AS 'SELECT 1';")
        source.fence().engage()
        source.closed()
        source.scope()
        source_id = identity(source)
        baseline = source.inventory()
        receipt = Snapshot.capture(path, source.dump("--format=custom"))
        fd = receipt.open_verified()
        for item in (witness, clone):
            item.start()
            item.fence().engage()
            item.closed()
        ids = [source_id, identity(witness), identity(clone)]
        require_distinct(*ids)
        witness_inventory = restore_empty(witness, ids[1], receipt, fd)
        clone_inventory = restore_empty(clone, ids[2], receipt, fd)
        ci.compare(baseline, witness_inventory, clone_inventory, *fixtures, compare_predicates)

        def catalog_after_ddl(item):
            # Each adversary below changes schema only. Full row/sequence
            # inventories are checked after every undo and at the end.
            return dict(witness_inventory, catalog=canonical_schema(item.dump("--schema-only")))

        # Mutate both restored predicates so witness equality cannot mask the error.
        original_defs = [item.admin.scalar(
            "SELECT pg_get_indexdef('public.uq_support_privacy_active_user_subject'::regclass);")
                         for item in (witness, clone)]
        for item in (witness, clone):
            item.admin.sql(f"DROP INDEX public.{ci.INDEX}; "
                           f"CREATE UNIQUE INDEX {ci.INDEX} ON public.support_cases "
                           "USING btree (requester_id, subject) WHERE status <> 'open';")
        assert compare_predicates(source.admin.scalar, witness.admin.scalar,
                                  schema=ci.SCHEMA, index_name=ci.INDEX) is False
        with pytest.raises(RehearsalError, match="target predicate"):
            ci.compare(baseline, catalog_after_ddl(witness), catalog_after_ddl(clone), *fixtures,
                       compare_predicates)
        for item, definition in zip((witness, clone), original_defs):
            item.admin.sql(f"DROP INDEX public.{ci.INDEX}; {definition};")
        witness_inventory = witness.inventory()
        assert witness_inventory == clone.inventory()
        print("predicate/operator mutation rejected and restored")

        for item, definition in zip((witness, clone), original_defs):
            altered = definition.replace("(requester_id, subject)",
                                         "(requester_id DESC, subject)")
            assert altered != definition
            item.admin.sql(f"DROP INDEX public.{ci.INDEX}; {altered};")
        assert ci.index_metadata(source) != ci.index_metadata(witness)
        with pytest.raises(RehearsalError, match="non-predicate SQL"):
            ci.compare(baseline, catalog_after_ddl(witness), catalog_after_ddl(clone), *fixtures,
                       compare_predicates)
        for item, definition in zip((witness, clone), original_defs):
            item.admin.sql(f"DROP INDEX public.{ci.INDEX}; {definition};")
            assert item.inventory() == witness_inventory
        print("index key metadata mutation rejected and restored")

        mutations = [
            ("constraint", "ALTER TABLE public.worlds ADD CONSTRAINT g5_ci_check CHECK (id > 0)",
             "ALTER TABLE public.worlds DROP CONSTRAINT g5_ci_check"),
            ("grant", "GRANT INSERT ON public.worlds TO game_app",
             "REVOKE INSERT ON public.worlds FROM game_app"),
            ("owner", "ALTER TABLE public.worlds OWNER TO fixture_owner",
             "ALTER TABLE public.worlds OWNER TO postgres"),
            ("default", "ALTER TABLE public.worlds ALTER COLUMN name SET DEFAULT 'drift'",
             "ALTER TABLE public.worlds ALTER COLUMN name DROP DEFAULT"),
            ("function", "CREATE OR REPLACE FUNCTION public.g5_ci_mutation() RETURNS integer "
             "LANGUAGE sql AS 'SELECT 2'",
             "CREATE OR REPLACE FUNCTION public.g5_ci_mutation() RETURNS integer "
             "LANGUAGE sql AS 'SELECT 1'"),
            ("missing", f"DROP INDEX public.{ci.INDEX}", original_defs[1]),
        ]
        for label, change, undo in mutations:
            for item in (witness, clone):
                item.admin.sql(change + ";")
            expected = "target index missing" if label == "missing" else "non-target catalog"
            with pytest.raises(RehearsalError, match=expected):
                ci.compare(baseline, catalog_after_ddl(witness), catalog_after_ddl(clone), *fixtures,
                           compare_predicates)
            for item in (witness, clone):
                item.admin.sql(undo + ";")
                assert item.inventory() == witness_inventory, label
            print(f"{label} mutation rejected and restored")
        if witness.admin.scalar(
                "SELECT count(*) FROM pg_available_extensions WHERE name='pgcrypto';") == "1":
            for item in (witness, clone):
                item.admin.sql("CREATE EXTENSION pgcrypto;")
                with pytest.raises(RehearsalError, match="unsupported extensions"):
                    ci.extension_inventory(item)
            with pytest.raises(RehearsalError):
                ci.compare(baseline, catalog_after_ddl(witness), catalog_after_ddl(clone), *fixtures,
                           compare_predicates)
            for item in (witness, clone):
                item.admin.sql("DROP EXTENSION pgcrypto;")
                assert item.inventory() == witness_inventory
            print("extension mutation rejected and restored")
        else:
            print("pgcrypto extension not available for live mutation")

        # A numeric OID is not cross-cluster identity. These changes affect
        # only the disposable clone's builtin catalog and are always reversed.
        for table, field, oid, original in (
                ("pg_operator", "oprname", 98, "="),
                ("pg_language", "lanname", 12, "internal")):
            changed = clone.admin.sql(
                f"UPDATE pg_catalog.{table} SET {field}='g5_ci_alias' WHERE oid={oid} "
                "RETURNING oid;", check=False)
            if changed.returncode == 0:
                try:
                    assert changed.stdout.strip() == str(oid).encode()
                    assert compare_predicates(source.admin.scalar, clone.admin.scalar,
                                              schema=ci.SCHEMA, index_name=ci.INDEX) is False
                finally:
                    clone.admin.sql(
                        f"UPDATE pg_catalog.{table} SET {field}='{original}' WHERE oid={oid};")
                assert clone.admin.scalar(
                    f"SELECT {field} FROM pg_catalog.{table} WHERE oid={oid};") == original
                assert clone.inventory() == witness_inventory
                print(f"{table} OID alias rejected and restored")
            else:
                print(f"{table} OID alias mutation unsupported by disposable server")
        for fixture, expected, inv in zip(fixtures, ids, (baseline, witness_inventory,
                                                            witness_inventory)):
            fixture.closed()
            assert identity(fixture) == expected
            assert fixture.inventory() == inv
        require_distinct(*(identity(item) for item in fixtures))
        receipt.read_verified(fd)
    finally:
        if fd is not None:
            os.close(fd)
        for item in reversed(fixtures):
            item.cleanup()
        if path.exists():
            path.unlink()
