"""Hosted-only, isolated PG15 catalog experiment. Never authorizes production.

The only permitted catalog difference is the predicate of the named 0019
index, and only after the independent typed checker accepts both restores.
All other dump blocks and the remainder of that index block stay exact.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from uuid import uuid4

from ops.ci_g5_full_schema_restore import (
    ROOT, PREVIOUS, Fixture, RehearsalError, Snapshot, command, docker, require,
)
from ops.ci_g5_logical_clone import (
    _single, assert_same_data, digest, identity, require_distinct, restore_empty,
)

SCHEMA = "public"
INDEX = "uq_support_privacy_active_user_subject"


def is_hosted_ci():
    return (os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("CI") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted")


def _index_block_parts(block):
    """Keep the complete block except a single top-level WHERE expression."""
    header, separator, sql = block.partition("\n--\n\n")
    require(separator and re.fullmatch(
        re.escape(INDEX) + r"; Type: INDEX; Schema: public; Owner: [^\n;]+",
        header) is not None, "unrecognized target index header")
    require(sql.startswith("CREATE UNIQUE INDEX ") and sql.endswith(";"),
            "unrecognized target index SQL")
    depth = 0
    quote = None
    where = []
    terminators = []
    i = 0
    while i < len(sql):
        ch = sql[i]
        if quote:
            if ch == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            elif ch == "\\":
                # The supported dump uses standard-conforming strings.
                raise RehearsalError("unsupported index SQL escape")
        elif sql.startswith("--", i) or sql.startswith("/*", i) or ch == "$":
            raise RehearsalError("unsupported index SQL construct")
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            require(depth >= 0, "unbalanced index SQL")
        elif ch == ";":
            terminators.append(i)
        elif depth == 0 and sql.startswith(" WHERE ", i):
            where.append(i)
        i += 1
    require(quote is None and depth == 0 and len(where) == 1
            and terminators == [len(sql) - 1]
            and where[0] + len(" WHERE ") < len(sql) - 1,
            "ambiguous target index SQL")
    return header, sql[:where[0] + len(" WHERE ")], sql[-1:]


def split_catalog(catalog):
    require(isinstance(catalog, (tuple, list)) and catalog, "catalog missing")
    target, rest = [], []
    for block in catalog:
        require(isinstance(block, str), "invalid catalog block")
        if block.startswith(INDEX + ";"):
            target.append(block)
        else:
            rest.append(block)
    require(len(target) == 1, "target index missing or duplicated")
    return tuple(sorted(rest)), _index_block_parts(target[0])


def index_metadata(fixture):
    # Resolve OIDs to catalog names and preserve key ordering. Predicates are
    # deliberately excluded; only the separate typed checker can accept them.
    sql = """
SELECT jsonb_build_object(
 'schema', ns.nspname, 'index', c.relname, 'table_schema', tn.nspname,
 'table', t.relname, 'owner', pg_get_userbyid(c.relowner),
 'acl', c.relacl, 'relkind', c.relkind, 'persistence', c.relpersistence,
 'shared', c.relisshared, 'replica_setting', c.relreplident, 'options', c.reloptions,
 'tablespace', COALESCE(ts.spcname, ''), 'method', am.amname,
 'unique', i.indisunique, 'primary', i.indisprimary,
 'exclusion', i.indisexclusion, 'immediate', i.indimmediate,
 'clustered', i.indisclustered, 'valid', i.indisvalid,
 'checkxmin', i.indcheckxmin, 'ready', i.indisready, 'live', i.indislive,
 'replica_identity', i.indisreplident, 'nulls_not_distinct', i.indnullsnotdistinct,
 'nkeys', i.indnkeyatts, 'natts', i.indnatts,
 'keys', (SELECT jsonb_agg(jsonb_build_object(
    'definition', pg_get_indexdef(i.indexrelid, k.n, false),
    'attnum', i.indkey[k.n-1], 'option', i.indoption[k.n-1],
    'opclass_schema', ocn.nspname, 'opclass', oc.opcname,
    'collation_schema', cn.nspname, 'collation', co.collname) ORDER BY k.n)
   FROM generate_series(1, i.indnatts) k(n)
   LEFT JOIN pg_opclass oc ON oc.oid=i.indclass[k.n-1]
   LEFT JOIN pg_namespace ocn ON ocn.oid=oc.opcnamespace
   LEFT JOIN pg_collation co ON co.oid=i.indcollation[k.n-1]
   LEFT JOIN pg_namespace cn ON cn.oid=co.collnamespace))
FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
JOIN pg_namespace ns ON ns.oid=c.relnamespace
JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace tn ON tn.oid=t.relnamespace
JOIN pg_am am ON am.oid=c.relam LEFT JOIN pg_tablespace ts ON ts.oid=c.reltablespace
WHERE ns.nspname='public' AND c.relname='uq_support_privacy_active_user_subject';
"""
    try:
        result = json.loads(fixture.admin.scalar(sql))
    except (ValueError, TypeError):
        raise RehearsalError("index metadata unavailable or ambiguous") from None
    require(isinstance(result, dict) and result.get("index") == INDEX
            and result.get("schema") == SCHEMA and result.get("keys"),
            "index metadata missing")
    return result


def extension_inventory(fixture):
    try:
        extensions = json.loads(fixture.admin.scalar(
            "SELECT coalesce(json_agg(json_build_array(extname, extversion) "
            "ORDER BY extname), '[]'::json) FROM pg_catalog.pg_extension;"))
    except (ValueError, TypeError):
        raise RehearsalError("extension inventory unavailable") from None
    require(isinstance(extensions, list) and len(extensions) == 1
            and isinstance(extensions[0], list) and len(extensions[0]) == 2
            and extensions[0][0] == "plpgsql"
            and isinstance(extensions[0][1], str) and extensions[0][1],
            "unsupported extensions")
    return extensions


def compare(source, witness, clone, source_fixture, witness_fixture, clone_fixture,
            predicate_checker):
    for restored in (witness, clone):
        assert_same_data(source, restored)
    require(witness.get("catalog") and witness["catalog"] == clone.get("catalog"),
            "witness and clone catalog differ")
    source_rest, source_index = split_catalog(source.get("catalog"))
    witness_rest, witness_index = split_catalog(witness.get("catalog"))
    clone_rest, clone_index = split_catalog(clone.get("catalog"))
    require(source_rest == witness_rest == clone_rest, "non-target catalog differs")
    require(source_index == witness_index == clone_index,
            "target index non-predicate SQL differs")
    extensions = [extension_inventory(item) for item in
                  (source_fixture, witness_fixture, clone_fixture)]
    require(extensions[0] == extensions[1] == extensions[2], "extension metadata differs")
    metadata = [index_metadata(item) for item in
                (source_fixture, witness_fixture, clone_fixture)]
    require(metadata[0] == metadata[1] == metadata[2],
            "target index non-predicate metadata differs")
    for restored in (witness_fixture, clone_fixture):
        require(predicate_checker(
            source_fixture.admin.scalar, restored.admin.scalar,
            schema=SCHEMA, index_name=INDEX) is True,
            "target predicate unsupported or different")
    return {
        "source_catalog_sha256": digest(source["catalog"]),
        "witness_catalog_sha256": digest(witness["catalog"]),
        "clone_catalog_sha256": digest(clone["catalog"]),
        "data_sha256": digest({"rows": source["rows"], "sequences": source["sequences"]}),
        "target_predicate_typed_validation": True,
        "non_target_dump_blocks_exact": True,
        "target_index_nonpredicate_sql_and_metadata_exact": True,
        "backend_image_provenance_verified": False,
        "blockers": [
            "backend image provenance and its relationship to checkout HEAD are unverified",
            "full semantic catalog equivalence is not established",
            "unexported internal object metadata and dependencies are not fully covered",
            "user-defined type, operator, and function implementations are not semantically validated",
            "extension contents are not validated; extensions other than plpgsql are rejected",
            "global roles and settings are not fully verified",
            "OID-bearing literals and data are not interpreted",
            "collation and runtime external environment are not fully verified",
            "external backup and production conditions are not verified",
        ],
    }


def rehearse(image, archive_path, predicate_checker):
    require(is_hosted_ci(), "hosted CI required")
    source, witness, clone = fixtures = tuple(Fixture(image) for _ in range(3))
    fd = None
    success = False
    try:
        source.start()
        source.migrate(PREVIOUS)
        source.seed()
        source.fence().engage()
        source.closed()
        source.scope()
        before = identity(source)
        baseline = source.inventory()
        require(baseline["rows"] and baseline["sequences"]
                and source.admin.scalar("SELECT name FROM worlds;") == "app-confirmed",
                "committed source data absent")
        receipt = Snapshot.capture(archive_path, source.dump("--format=custom"))
        fd = receipt.open_verified()
        source.closed()
        require(identity(source) == before and source.inventory() == baseline,
                "source changed during snapshot")
        for target in (witness, clone):
            target.start()
            target.fence().engage()
            target.closed()
            target.scope()
        identities = [before, identity(witness), identity(clone)]
        require_distinct(*identities)
        docker(["exec", "-i", source.name, "pg_restore", "--list"],
               input=receipt.read_verified(fd))
        inventories = []
        for target, expected in zip((witness, clone), identities[1:]):
            inventories.append(restore_empty(target, expected, receipt, fd))
            source.closed()
            require(identity(source) == before and source.inventory() == baseline,
                    "source changed during restore")
        evidence = compare(baseline, *inventories, *fixtures, predicate_checker)
        for fixture, expected, inventory in zip(fixtures, identities, (baseline, *inventories)):
            fixture.closed()
            fixture.scope()
            require(identity(fixture) == expected and fixture.inventory() == inventory,
                    "identity or inventory drift during comparison")
        require_distinct(*(identity(item) for item in fixtures))
        receipt.read_verified(fd)
        success = True
        return evidence | {
            "snapshot_sha256": receipt.sha256, "snapshot_size": receipt.size,
            "snapshot_device": receipt.device, "snapshot_inode": receipt.inode,
            "source": before,
            "independent_witness": identities[1], "clone": identities[2],
            "table_count": len(baseline["rows"]), "sequence_count": len(baseline["sequences"]),
            "production_authorized": False, "external_backup_verified": False,
            "decision": "NO-GO",
        }
    finally:
        if fd is not None:
            os.close(fd)
        if success:
            for fixture in reversed(fixtures):
                fixture.cleanup()
        else:
            # Never mutate a possibly replaced target after an identity failure.
            print("catalog rehearsal failed; fixtures retained; fence state not guaranteed; NO-GO",
                  file=sys.stderr)


def main():
    if not is_hosted_ci():
        return 2
    archive_path = ROOT / (".g5-catalog-" + uuid4().hex + ".dump")
    try:
        from ops.g5_catalog_equivalence import compare_predicates

        sha = command(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).stdout.decode().strip()
        require(re.fullmatch(r"[0-9a-f]{40}", sha), "checkout identity unavailable")
        tag = "bm-g5-full-schema-head:" + sha
        row = _single(docker(["image", "inspect", tag]).stdout)
        image = row.get("Id")
        require(isinstance(image, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image)
                and tag in (row.get("RepoTags") or []), "requested backend image tag missing")
        result = rehearse(image, archive_path, compare_predicates)
        archive_path.unlink()
        print(json.dumps(result | {"head": sha, "image_id": image}, sort_keys=True))
        return 0
    except Exception:
        print("catalog rehearsal blocked; NO-GO", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
