"""Disposable hosted PG15 reconstruction experiment; never a recovery adapter.

Local Docker prerequisite (pull separately, before the experiment):
docker --host unix:///var/run/docker.sock pull postgres@sha256:71280c83ff4f237f613c69f706729310e1ab65f70f6c06824bc53ba6b7480875

Archives are anonymous and vanish when their FD closes. The empty private
workspace directory is retained; no directory pathname is deleted.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from ops.ci_g5_catalog_equivalence import (
    INDEX, SCHEMA, extension_inventory, index_metadata, is_hosted_ci, split_catalog,
)
from ops.ci_g5_full_schema_restore import (
    APP, CANDIDATE, DB, PASSWORD, PREVIOUS, ROOT, Fixture, RehearsalError, Snapshot,
    command, docker, require,
)
from ops.ci_g5_logical_clone import (
    _single, assert_same_data, digest, identity, require_distinct, restore_empty,
)
from ops.ci_g5_verified_restore_bridge import catalog_hash, cleanup
from ops.g5_catalog_equivalence import _canonical, _query, _valid_evidence


# Fixed SQL only: never execute catalog or archive text as reconstruction SQL.
_PREDICATE = (
    "status IN ('open', 'in_progress') AND subject IN ("
    "'[PRIVACY] Solicitud de eliminación de cuenta', "
    "'[PRIVACY] Solicitud de corrección de datos', "
    "'[PRIVACY] Consulta sobre retención de datos', "
    "'[PRIVACY] Consulta sobre privacidad')"
)
_CAST_PREDICATE = (
    "status::text = ANY (ARRAY['open'::varchar::text, 'in_progress'::varchar::text]) "
    "AND subject::text = ANY (ARRAY["
    "'[PRIVACY] Solicitud de eliminación de cuenta'::varchar::text, "
    "'[PRIVACY] Solicitud de corrección de datos'::varchar::text, "
    "'[PRIVACY] Consulta sobre retención de datos'::varchar::text, "
    "'[PRIVACY] Consulta sobre privacidad'::varchar::text])"
)
_PREFIX = (
    "BEGIN; DROP INDEX public.uq_support_privacy_active_user_subject; "
    "CREATE UNIQUE INDEX uq_support_privacy_active_user_subject "
    "ON public.support_cases (requester_id, subject) WHERE "
)
_MIGRATION_EMITTED = (
    "CREATE UNIQUE INDEX uq_support_privacy_active_user_subject ON support_cases "
    "(requester_id, subject) WHERE " + _PREDICATE
).encode("utf-8")
TRANSACTIONS = {
    "migration": ("BEGIN; SET LOCAL search_path = public, pg_catalog; "
                  "DROP INDEX public.uq_support_privacy_active_user_subject; "
                  + _MIGRATION_EMITTED.decode("utf-8") + "; COMMIT;"),
    "casts": _PREFIX + _CAST_PREDICATE + "; COMMIT;",
    "rollback_probe": ("BEGIN; SET LOCAL search_path = public, pg_catalog; "
                       "DROP INDEX public.uq_support_privacy_active_user_subject; "
                       + _MIGRATION_EMITTED.decode("utf-8") + "; SELECT 1/0; COMMIT;"),
}
_WORDS = (
    ("open", "in_progress"),
    ("[PRIVACY] Solicitud de eliminación de cuenta",
     "[PRIVACY] Solicitud de corrección de datos",
     "[PRIVACY] Consulta sobre retención de datos",
     "[PRIVACY] Consulta sobre privacidad"),
)
PG_IMAGE = "postgres@sha256:71280c83ff4f237f613c69f706729310e1ab65f70f6c06824bc53ba6b7480875"
WORKSPACE = ".g5-exact-private"


def anonymous_snapshot(payload):
    """Keep the archive unnamed; no pathname can be swapped before deletion."""
    require(isinstance(payload, bytes) and payload.startswith(b"PGDMP"),
            "snapshot is not a custom archive")
    root = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    directory = fd = None
    try:
        info = os.fstat(root)
        require(info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode)
                and not (info.st_mode & 0o022), "workspace parent is not private to owner")
        try:
            os.mkdir(WORKSPACE, 0o700, dir_fd=root)
        except FileExistsError:
            pass
        directory = os.open(WORKSPACE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        info = os.fstat(directory)
        require(info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode)
                and stat.S_IMODE(info.st_mode) == 0o700,
                "private workspace ownership or mode invalid")
        fd = os.open(".", os.O_TMPFILE | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=directory)
        with os.fdopen(os.dup(fd), "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        info = os.fstat(fd)
        require(info.st_nlink == 0, "archive unexpectedly has a pathname")
        receipt = Snapshot(Path("<anonymous>"), hashlib.sha256(payload).hexdigest(),
                           info.st_dev, info.st_ino, info.st_size)
        receipt.read_verified(fd)
        result, fd = fd, None
        return receipt, result
    finally:
        if fd is not None:
            os.close(fd)
        if directory is not None:
            os.close(directory)
        os.close(root)


def _created_id(result, kind):
    value = result.stdout.decode().strip()
    require(result.returncode == 0 and re.fullmatch(r"[0-9a-f]{64}", value),
            kind + " creation acknowledgement uncertain")
    return value


def _owned_network(fixture, network_id):
    network = _single(docker(["network", "inspect", network_id]).stdout)
    key, value = fixture.label.split("=", 1)
    require(network.get("Id") == network_id and network.get("Name") == fixture.network
            and network.get("Internal") is True
            and network.get("Labels", {}).get(key) == value,
            "fixture network identity or isolation uncertain")
    return network


def _owned_container(fixture, container_id, network_id, image_id, *, running):
    row = _single(docker(["inspect", "--type", "container", container_id]).stdout)
    key, value = fixture.label.split("=", 1)
    state = row.get("State")
    require(row.get("Id") == container_id and row.get("Image") == image_id
            and row.get("Config", {}).get("Labels", {}).get(key) == value
            and row.get("HostConfig", {}).get("PortBindings") in (None, {})
            and row.get("HostConfig", {}).get("NetworkMode") == network_id
            and isinstance(state, dict) and state.get("Running") is running,
            "fixture container identity or isolation uncertain")
    networks = row.get("NetworkSettings", {}).get("Networks")
    require(isinstance(networks, dict) and set(networks) == {fixture.network}
            and networks[fixture.network].get("NetworkID") in
            ((network_id,) if running else ("", network_id)),
            "unexpected fixture container network")
    mounts = row.get("Mounts")
    require(isinstance(mounts, list) and len(mounts) == 1
            and mounts[0].get("Type") == "volume"
            and mounts[0].get("Destination") == "/var/lib/postgresql/data",
            "unexpected fixture database mount")
    volume = mounts[0].get("Name")
    require(isinstance(volume, str) and re.fullmatch(r"[0-9a-f]{64}", volume),
            "fixture volume identity unavailable")
    info = _single(docker(["volume", "inspect", volume]).stdout)
    require(info.get("Name") == volume and info.get("Driver") == "local"
            and info.get("Mountpoint") == mounts[0].get("Source"),
            "fixture volume identity uncertain")
    return row


def start_owned(fixture):
    """Create and verify disposable infrastructure by ID before any SQL."""
    require(is_hosted_ci() and type(fixture) is Fixture, "owned hosted fixture required")
    image = _single(docker(["image", "inspect", PG_IMAGE]).stdout)
    image_id = image.get("Id")
    require(isinstance(image_id, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
            and PG_IMAGE in (image.get("RepoDigests") or []),
            "pinned local PG15 fixture image unavailable; see module prerequisite")
    network_id = container_id = None
    try:
        # A failed or lost create acknowledgement can still leave resources.
        fixture.resources.append(("unidentified", fixture.network))
        network_id = _created_id(docker([
            "network", "create", "--internal", "--label", fixture.label, fixture.network,
        ], check=False), "network")
        require(not (_owned_network(fixture, network_id).get("Containers") or {}),
                "new fixture network is not empty")
        container_id = _created_id(docker([
            "create", "--label", fixture.label, "--name", fixture.name,
            "--network", network_id, "-e", "POSTGRES_PASSWORD=" + PASSWORD, image_id,
        ], check=False), "container")
        _owned_container(fixture, container_id, network_id, image_id, running=False)
        require(not (_owned_network(fixture, network_id).get("Containers") or {}),
                "fixture network attached before start")
        fixture.name = container_id
        fixture.admin.container = container_id
        docker(["start", container_id])
        _owned_container(fixture, container_id, network_id, image_id, running=True)
        network = _owned_network(fixture, network_id)
        require(set(network.get("Containers") or {}) == {container_id},
                "unexpected fixture network members")
        for _ in range(100):
            ready = fixture.admin.sql("SHOW listen_addresses;", "postgres", check=False)
            if ready.returncode == 0 and ready.stdout.strip() == b"*":
                break
            time.sleep(0.2)
        else:
            raise RehearsalError("PG15 final postmaster unavailable")
        fixture.admin.sql(f"CREATE ROLE {APP} LOGIN PASSWORD '{PASSWORD}';", "postgres")
        fixture.admin.sql("CREATE ROLE fixture_owner NOLOGIN;", "postgres")
        fixture.admin.sql(f"CREATE DATABASE {DB};", "postgres")
        fixture.identity = fixture.database_identity()
        require(fixture.admin.scalar("SHOW server_version_num;")[:2] == "15",
                "fixture must use PG15")
        observed = identity(fixture)
        require(observed["container"] == container_id and observed["network"] == network_id,
                "fixture identity changed during initialization")
        return observed
    except BaseException:
        if fixture.resources:
            print(f"partial fixture retained; network_id={network_id or 'unknown'} "
                  f"container_id={container_id or 'unknown'}", file=sys.stderr)
        raise


def require_bound(fixture, expected):
    require(isinstance(expected, dict) and
            isinstance(expected.get("container"), str) and
            re.fullmatch(r"[0-9a-f]{64}", expected["container"]) and
            fixture.name == expected["container"] and
            fixture.admin.container == expected["container"],
            "fixture operations are not pinned to container identity")


def _executor_inspect(fixture, expected, executor):
    row = _single(docker(["inspect", "--type", "container", executor]).stdout)
    key, value = fixture.label.split("=", 1)
    state = row.get("State")
    require(row.get("Id") == executor and row.get("Image") == fixture.image
            and row.get("Config", {}).get("Labels", {}).get(key) == value
            and row.get("HostConfig", {}).get("NetworkMode") == "container:" + expected["container"]
            and isinstance(state, dict) and type(state.get("Running")) is bool,
            "executor identity or ownership uncertain")
    return state


def migrate_owned(fixture, expected, revision):
    """Run and reconcile an executor using only its full immutable ID."""
    require(is_hosted_ci() and type(fixture) is Fixture, "owned hosted fixture required")
    require_bound(fixture, expected)
    require(revision in (PREVIOUS, CANDIDATE), "unsupported migration revision")
    require(identity(fixture) == expected, "source identity drift before migration")
    fixture.executor_uncertain = True
    executor = None
    result = None
    try:
        created = docker([
            "create", "--label", fixture.label, "--name", fixture.executor,
            "--network", "container:" + expected["container"],
            "-e", "APP_ENV=test", "-e",
            f"DATABASE_URL=postgresql+psycopg://postgres:{PASSWORD}@127.0.0.1:5432/{DB}",
            fixture.image, "alembic", "-c", "alembic.ini", "upgrade", revision,
        ], timeout=180, check=False)
        candidate = created.stdout.decode().strip()
        if re.fullmatch(r"[0-9a-f]{64}", candidate):
            executor = candidate
        require(created.returncode == 0 and executor is not None,
                "executor creation acknowledgement uncertain")
        require(_executor_inspect(fixture, expected, executor)["Running"] is False,
                "executor unexpectedly running before migration")
        result = docker(["start", "--attach", executor], timeout=180, check=False)
    finally:
        if executor is not None:
            try:
                state = _executor_inspect(fixture, expected, executor)
                require(state["Running"] is False, "executor still running")
                docker(["rm", executor])
                fixture.executor_uncertain = False
            except Exception as exc:
                raise RehearsalError(
                    "executor cleanup uncertain; source fixture retained") from exc
    require(result is not None and result.returncode == 0, "real Alembic migration failed")
    require_bound(fixture, expected)
    require(identity(fixture) == expected, "source identity drift during migration")
    require(fixture.admin.scalar("SELECT version_num FROM alembic_version;") == revision,
            "Alembic ledger mismatch")


def _datum(word):
    raw = word.encode("utf-8")
    # PG15 hosted fixture is little-endian; unsupported representations fail closed.
    value = ((len(raw) + 4) << 2).to_bytes(4, "little") + raw
    return tuple(n if n < 128 else n - 256 for n in value)


def typed_evidence(fixture):
    try:
        evidence = json.loads(fixture.admin.scalar(_query(SCHEMA, INDEX)))
        require(_valid_evidence(evidence), "invalid typed catalog metadata")
        index = evidence["index"]
        require((index["table_schema"], index["table_name"]) ==
                ("public", "support_cases"), "unexpected indexed table")
        return evidence
    except (ValueError, TypeError, KeyError) as exc:
        raise RehearsalError("invalid typed catalog metadata") from exc


def typed_compare(source, target, target_form):
    """Validate both known PG15 trees, including exact migration literals."""
    require(target_form in ("migration", "casts"), "unsupported tree form")
    require(_valid_evidence(source) and _valid_evidence(target),
            "invalid typed catalog metadata")
    for key in ("version", "builtin_owner", "encoding", "database_collation"):
        require(source[key] == target[key], "typed environment differs")
    si, ti = source["index"], target["index"]
    require((si["table_schema"], si["table_name"]) ==
            (ti["table_schema"], ti["table_name"]) == ("public", "support_cases"),
            "unexpected indexed table")
    try:
        a = _canonical(si["predicate"], si["attributes"], True)
        b = _canonical(ti["predicate"], ti["attributes"], target_form == "migration")
        expected = tuple((name, typmod, tuple(_datum(w) for w in words))
                         for (name, typmod, _), words in zip(a, _WORDS))
        require(a == expected and b == expected, "typed predicate differs from migration")
    except (ValueError, TypeError, KeyError, IndexError, RecursionError, UnicodeError) as exc:
        raise RehearsalError("unsupported typed predicate") from exc
    return True


def predicate_node_hash(evidence):
    require(_valid_evidence(evidence), "invalid typed catalog metadata")
    return hashlib.sha256(evidence["index"]["predicate"].encode("utf-8")).hexdigest()


def metadata(fixture):
    item = index_metadata(fixture)
    require(item.get("table_schema") == SCHEMA and item.get("table") == "support_cases"
            and item.get("method") == "btree" and item.get("unique") is True
            and item.get("primary") is False and item.get("exclusion") is False
            and item.get("valid") is True and item.get("ready") is True
            and item.get("live") is True and item.get("nkeys") == 2
            and item.get("natts") == 2 and isinstance(item.get("keys"), list)
            and len(item["keys"]) == 2
            and all(isinstance(k, dict) and isinstance(k.get("definition"), str)
                    and k["definition"] for k in item["keys"]),
            "unsupported index metadata")
    require([k["definition"] for k in item["keys"]] == ["requester_id", "subject"]
            and all(type(k.get("attnum")) is int and k["attnum"] > 0
                    and type(k.get("option")) is int and k["option"] == 0
                    and k.get("opclass_schema") == "pg_catalog" for k in item["keys"])
            and [k.get("opclass") for k in item["keys"]] == ["int4_ops", "text_ops"]
            and item.get("relkind") == "i" and item.get("persistence") == "p"
            and isinstance(item.get("owner"), str) and item["owner"]
            and item.get("immediate") is True
            and all(item.get(k) is False for k in
                    ("shared", "clustered", "checkxmin",
                     "replica_identity", "nulls_not_distinct")),
            "invalid index metadata")
    return item


def dependencies(fixture):
    try:
        rows = json.loads(fixture.admin.scalar(
            "SELECT coalesce(json_agg(json_build_array(d.deptype, ref.type, ref.schema, "
            "ref.name, ref.identity) ORDER BY d.deptype, ref.identity), '[]'::json) "
            "FROM pg_catalog.pg_depend d "
            "CROSS JOIN LATERAL pg_catalog.pg_identify_object("
            "d.refclassid,d.refobjid,d.refobjsubid) ref "
            "WHERE d.classid='pg_catalog.pg_class'::regclass "
            "AND d.objid='public.uq_support_privacy_active_user_subject'::regclass;"))
    except (ValueError, TypeError):
        raise RehearsalError("invalid index dependency evidence") from None
    expected = [["a", "table column", "public", "support_cases",
                 "public.support_cases." + name]
                for name in ("requester_id", "status", "subject", "subject")]
    require(rows == expected, "unsupported index dependencies")
    return rows


def observe(fixture):
    fixture.closed()
    fixture.scope()
    inventory = fixture.inventory()
    require(set(inventory) == {"catalog", "rows", "sequences", "database", "namespace"}
            and isinstance(inventory["rows"], dict) and inventory["rows"]
            and isinstance(inventory["sequences"], dict) and inventory["sequences"],
            "incomplete inventory")
    try:
        database = json.loads(inventory["database"])
        namespace = json.loads(inventory["namespace"])
        require(all(isinstance(json.loads(v), list) for v in inventory["rows"].values())
                and all(isinstance(v, str) and re.fullmatch(r"-?\d+:(?:true|false)", v)
                        for v in inventory["sequences"].values())
                and isinstance(database, dict) and set(database) ==
                {"owner", "acl", "encoding", "collate", "ctype",
                 "connection_limit", "allow_connections"}
                and isinstance(namespace, dict) and set(namespace) == {"owner", "acl"}
                and isinstance(database.get("owner"), str) and database["owner"]
                and type(database.get("encoding")) is int and database["encoding"] == 6
                and all(isinstance(database.get(k), str) and database[k]
                        for k in ("collate", "ctype"))
                and type(database.get("connection_limit")) is int
                and database["connection_limit"] == 0 and database.get("allow_connections") is True
                and isinstance(namespace.get("owner"), str) and namespace["owner"]
                and all(v is None or isinstance(v, list)
                        for v in (database.get("acl"), namespace.get("acl"))),
                "invalid inventory metadata")
    except (ValueError, TypeError):
        raise RehearsalError("invalid inventory metadata") from None
    split_catalog(inventory["catalog"])
    fingerprint = catalog_hash(fixture)
    require(isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint),
            "invalid planner fingerprint")
    return {"inventory": inventory, "fingerprint": fingerprint,
            "index": metadata(fixture), "extensions": extension_inventory(fixture),
            "dependencies": dependencies(fixture), "typed": typed_evidence(fixture)}


def check_stable(fixture, expected_id, expected):
    require_bound(fixture, expected_id)
    require(identity(fixture) == expected_id, "fixture identity drift")
    require(observe(fixture) == expected, "fixture evidence drift")
    require(identity(fixture) == expected_id, "fixture identity drift")


def reconstruct(source, target, source_id, target_id, baseline, before, form):
    require(is_hosted_ci() and type(source) is Fixture and type(target) is Fixture,
            "owned hosted fixtures required")
    require(form in TRANSACTIONS, "unsupported reconstruction")
    require_distinct(source_id, target_id)
    require_bound(source, source_id)
    require_bound(target, target_id)
    check_stable(source, source_id, baseline)
    check_stable(target, target_id, before)
    assert_same_data(baseline["inventory"], before["inventory"])
    require(split_catalog(baseline["inventory"]["catalog"]) ==
            split_catalog(before["inventory"]["catalog"]), "restore catalog differs")
    require(baseline["index"] == before["index"]
            and baseline["extensions"] == before["extensions"]
            and baseline["dependencies"] == before["dependencies"], "restore metadata differs")
    typed_compare(baseline["typed"], before["typed"], "casts")
    for fixture in (source, target):
        require(fixture.admin.scalar(
            "SELECT count(*) FROM pg_catalog.pg_depend WHERE "
            "refclassid='pg_catalog.pg_class'::regclass AND "
            "refobjid='public.uq_support_privacy_active_user_subject'::regclass;") == "0",
            "index has dependents")
    # DROP without CASCADE; a failed psql session rolls back the transaction.
    target.admin.sql(TRANSACTIONS[form])
    check_stable(source, source_id, baseline)
    require(identity(target) == target_id, "destination identity drift")
    return observe(target)


def compare(baseline, restored, form):
    assert_same_data(baseline["inventory"], restored["inventory"])
    require(baseline["index"] == restored["index"], "index metadata differs")
    require(baseline["extensions"] == restored["extensions"], "extensions differ")
    require(baseline["dependencies"] == restored["dependencies"], "index dependencies differ")
    typed_compare(baseline["typed"], restored["typed"], form)
    # Ordering and dump headers are intentional parts of the planner fingerprint.
    return (baseline["inventory"]["catalog"] == restored["inventory"]["catalog"]
            and baseline["fingerprint"] == restored["fingerprint"])


def migration_ddl_capture(fixture, expected):
    """Compare server-logged migration statement to a fixed approved byte string."""
    require_bound(fixture, expected)
    logs = docker(["logs", expected["container"]]).stderr
    matches = re.findall(
        rb"LOG:  statement: (CREATE UNIQUE INDEX uq_support_privacy_active_user_subject[^\r\n]*)",
        logs)
    return len(matches) == 1 and matches[0] == _MIGRATION_EMITTED


def rehearse(image, revision=PREVIOUS):
    require(is_hosted_ci(), "hosted CI required")
    require(revision in (PREVIOUS, CANDIDATE), "unsupported revision")
    source = Fixture(image)
    source_id = None
    fd = None
    receipt = None
    try:
        source_id = start_owned(source)
        source.admin.sql(
            f"ALTER DATABASE {DB} SET log_statement = 'ddl';", "postgres")
        log_setting = source.admin.scalar("SHOW log_statement;")
        server_version = source.admin.scalar("SHOW server_version_num;")
        require(log_setting == "ddl" and re.fullmatch(r"15[0-9]{4}", server_version),
                "migration logging or PG15 version unavailable")
        migrate_owned(source, source_id, PREVIOUS)
        captured = migration_ddl_capture(source, source_id)
        require(captured, "migration DDL byte capture did not match approved SQL")
        if revision == CANDIDATE:
            migrate_owned(source, source_id, CANDIDATE)
        source.admin.sql(f"ALTER DATABASE {DB} RESET log_statement;", "postgres")
        source.seed()
        source.fence().engage()
        require(identity(source) == source_id, "source identity drift")
        baseline = observe(source)
        require(source.admin.scalar("SELECT name FROM worlds;") == "app-confirmed",
                "committed source data absent")
        receipt, fd = anonymous_snapshot(source.dump("--format=custom"))
        check_stable(source, source_id, baseline)
        require_bound(source, source_id)
        docker(["exec", "-i", source_id["container"], "pg_restore", "--list"],
               input=receipt.read_verified(fd))
        results = {}
        for form in ("migration", "casts"):
            target = Fixture(image)
            target_id = None
            try:
                target_id = start_owned(target)
                target.fence().engage()
                require_distinct(source_id, target_id)
                target.scope()
                empty_fingerprint = catalog_hash(target)
                require_bound(target, target_id)
                restore_empty(target, target_id, receipt, fd)
                before = observe(target)
                assert_same_data(baseline["inventory"], before["inventory"])
                require(split_catalog(baseline["inventory"]["catalog"]) ==
                        split_catalog(before["inventory"]["catalog"]), "restore catalog differs")
                require(baseline["index"] == before["index"]
                        and baseline["extensions"] == before["extensions"]
                        and baseline["dependencies"] == before["dependencies"], "restore metadata differs")
                typed_compare(baseline["typed"], before["typed"], "casts")
                check_stable(source, source_id, baseline)
                after = reconstruct(source, target, source_id, target_id, baseline, before, form)
                exact = compare(baseline, after, form)
                source_block = [b for b in baseline["inventory"]["catalog"]
                                if b.startswith(INDEX + ";")]
                after_block = [b for b in after["inventory"]["catalog"]
                               if b.startswith(INDEX + ";")]
                results[form] = {
                    "pre_restore_fingerprint": empty_fingerprint,
                    "pre_reconstruction_fingerprint": before["fingerprint"],
                    "restored_predicate_node_sha256": predicate_node_hash(before["typed"]),
                    "recreated_predicate_node_sha256": predicate_node_hash(after["typed"]),
                    "planner_fingerprint": after["fingerprint"],
                    "canonical_schema_exact": baseline["inventory"]["catalog"] == after["inventory"]["catalog"],
                    "target_index_dump_exact": source_block == after_block,
                    "planner_fingerprint_exact": baseline["fingerprint"] == after["fingerprint"],
                    "table_count": len(after["inventory"]["rows"]),
                    "sequence_count": len(after["inventory"]["sequences"]),
                    "exact_verified": exact and captured,
                }
                check_stable(target, target_id, after)
            except Exception as exc:
                # Discard this destination; fallback starts from a fresh restore.
                results[form] = {"exact_verified": False, "error_type": type(exc).__name__,
                                 "error": str(exc)}
                check_stable(source, source_id, baseline)
            finally:
                if target_id is not None:
                    cleanup(target, target_id)
                elif target.resources:
                    raise RehearsalError(
                        "unidentified destination retained; cleanup uncertain; no fallback")
        check_stable(source, source_id, baseline)
        receipt.read_verified(fd)
        return {"source_fingerprint": baseline["fingerprint"],
                "source_predicate_node_sha256": predicate_node_hash(baseline["typed"]),
                "source_catalog_sha256": digest(baseline["inventory"]["catalog"]),
                "revision": revision, "migration_ddl_bytes_match_approved": captured,
                "migration_log_statement": log_setting, "server_version_num": server_version,
                "table_count": len(baseline["inventory"]["rows"]),
                "sequence_count": len(baseline["inventory"]["sequences"]),
                "snapshot_sha256": receipt.sha256, "attempts": results,
                "production_authorized": False, "decision": "NO-GO",
                "limitations": ["DDL is reconstructed from fixed SQL; server log verifies emitted statement bytes only",
                                "raw predicate hashes are diagnostic only; nodes include parse locations and cluster-local OIDs",
                                "isolated fixture only", "backend image provenance unverified",
                                "external backup and production conditions not verified",
                                "not full semantic equivalence of PostgreSQL catalogs"]}
    finally:
        try:
            if fd is not None:
                try:
                    receipt.read_verified(fd)
                finally:
                    os.close(fd)
        finally:
            if getattr(source, "executor_uncertain", False):
                raise RehearsalError("executor cleanup uncertain; source fixture retained")
            if source_id is not None:
                cleanup(source, source_id)
            elif source.resources:
                raise RehearsalError("unidentified source retained; cleanup uncertain")


def exact_gate(results):
    """Each revision needs at least one exact attempt; this never grants GO."""
    if not isinstance(results, list) or len(results) != 2:
        return False
    try:
        return (set(r["revision"] for r in results) == {PREVIOUS, CANDIDATE}
                and all(set(r["attempts"]) == {"migration", "casts"}
                        and any(r["attempts"][name]["exact_verified"] is True
                                for name in ("migration", "casts")) for r in results))
    except (TypeError, KeyError):
        return False


def main():
    if not is_hosted_ci():
        return 2
    try:
        sha = command(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).stdout.decode().strip()
        require(re.fullmatch(r"[0-9a-f]{40}", sha), "checkout identity unavailable")
        dirty = bool(command(["git", "-C", str(ROOT), "status", "--porcelain=v1",
                              "--untracked-files=all"]).stdout)
        tag = "bm-g5-full-schema-head:" + sha
        row = _single(docker(["image", "inspect", tag]).stdout)
        image = row.get("Id")
        require(isinstance(image, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image)
                and tag in (row.get("RepoTags") or []), "backend image unavailable")
        results = []
        for revision in (PREVIOUS, CANDIDATE):
            result = rehearse(image, revision)
            results.append(result)
            print(json.dumps(result | {"head": sha, "checkout_dirty": dirty,
                                       "image_id": image}, sort_keys=True), flush=True)
        return 0 if exact_gate(results) else 1
    except Exception as exc:
        print(f"reconstruction blocked: {type(exc).__name__}: {exc}; NO-GO", file=sys.stderr)
        return 1
if __name__ == "__main__":
    raise SystemExit(main())
