"""Offline descriptor binding tests, not a shared Docker fixture rehearsal."""
from dataclasses import replace
from copy import deepcopy
import hashlib
import os

import pytest

from ops.ci_g5_multiwriter_lifecycle import (
    PinnedBackup, assert_same_source, observe_source, source_identity,
)
from ops.g5_cutover_prepare import BackupReceipt, PreparationRequest
from ops.g5_cutover_state import CutoverStore, Identity, Phase, StateError


@pytest.fixture
def capture(tmp_path):
    host = tmp_path / "host"
    host.mkdir(mode=0o700)
    (host / ".ops-state").mkdir(mode=0o700)
    backup = tmp_path / "backups"
    backup.mkdir(mode=0o700)
    request = PreparationRequest(str(host), str(backup), "ci-binding", "a" * 40,
                                 "b" * 40, "ci_fixture", "game_migration_ci")
    path = backup / "cutover.dump"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    payload = b"PGDMP committed source fixture"
    os.write(fd, payload)
    os.fsync(fd)
    receipt = BackupReceipt(str(path), hashlib.sha256(payload).hexdigest())
    identity = Identity(request.operation_id, request.previous_sha, request.candidate_sha,
                        receipt.sha256, receipt.path, request.compose_project, request.postgres_db)
    pin = PinnedBackup(request, receipt, fd)
    try:
        yield request, path, fd, receipt, identity, pin
    finally:
        pin.close()
        os.close(fd)


def test_real_store_verified_fd_binds_to_original_capture_without_moving_offset(capture):
    request, _, fd, _, identity, pin = capture
    store = CutoverStore(request.host_root)
    store.prepare(identity, request.backup_root)
    with store.verify_restore_allowed(identity, request.backup_root,
                                      expected_phase=Phase.PREPARED) as verified_fd:
        os.lseek(verified_fd, 3, os.SEEK_SET)
        original_offset = os.lseek(fd, 0, os.SEEK_CUR)
        assert pin.verify(identity, verified_fd) is None
        assert os.lseek(verified_fd, 0, os.SEEK_CUR) == 3
        assert os.lseek(fd, 0, os.SEEK_CUR) == original_offset


@pytest.mark.parametrize("field,value", [
    ("operation_id", "other"),
    ("previous_sha", "c" * 40),
    ("candidate_sha", "d" * 40),
    ("compose_project", "other"),
    ("postgres_db", "g5_full_schema"),
    ("backup_path", "/other/backup"),
    ("backup_sha256", "e" * 64),
])
def test_changed_lifecycle_identity_refused(capture, field, value):
    _, _, fd, _, identity, pin = capture
    with pytest.raises(StateError, match="identity changed"):
        pin.verify(replace(identity, **{field: value}), fd)


def test_identical_contents_from_another_inode_refused(capture):
    _, path, _, _, identity, pin = capture
    other = path.with_name("other.dump")
    other.write_bytes(path.read_bytes())
    other.chmod(0o600)
    with other.open("rb") as stream, pytest.raises(StateError, match="identity changed"):
        pin.verify(identity, stream.fileno())


@pytest.mark.parametrize("attack", ["replace", "modify", "hardlink", "chmod"])
def test_capture_tampering_refused(capture, attack):
    _, path, fd, _, identity, pin = capture
    if attack == "replace":
        replacement = path.with_name("replacement.dump")
        replacement.write_bytes(path.read_bytes())
        replacement.chmod(0o600)
        os.replace(replacement, path)
    elif attack == "modify":
        os.pwrite(fd, b"tamper", 0)
    elif attack == "hardlink":
        os.link(path, path.with_name("hardlink"))
    else:
        os.chmod(path, 0o644)
    with path.open("rb") as current, pytest.raises(StateError):
        pin.verify(identity, current.fileno())


def test_bad_initial_checksum_and_closed_pin_fail(capture):
    request, _, fd, receipt, identity, pin = capture
    with pytest.raises(StateError, match="checksum"):
        PinnedBackup(request, replace(receipt, sha256="0" * 64), fd)
    pin.close()
    with pytest.raises(StateError, match="closed"):
        pin.verify(identity, fd)


def test_modified_during_read_is_rejected(capture, monkeypatch):
    from ops import ci_g5_multiwriter_lifecycle as module

    _, _, fd, _, identity, pin = capture
    pread = os.pread

    def mutate(*args):
        result = pread(*args)
        os.pwrite(fd, b"X", 0)
        return result

    monkeypatch.setattr(module.os, "pread", mutate)
    with pytest.raises(StateError, match="changed during verification"):
        pin.verify(identity, fd)


@pytest.mark.parametrize("fd", [-1, None, True, 987654321])
def test_bad_fd_fails_closed(capture, fd):
    request, _, _, receipt, identity, pin = capture
    with pytest.raises(StateError):
        PinnedBackup(request, receipt, fd)
    with pytest.raises(StateError):
        pin.verify(identity, fd)


@pytest.fixture
def source_evidence():
    project = "bm-g5-edge-" + "a" * 32
    network_id, database_id, edge_id, stopped_id = [c * 64 for c in "1234"]
    volume = "5" * 64

    def row(cid, service, running):
        return {
            "Id": cid,
            "Config": {"Labels": {"com.docker.compose.project": project,
                                  "medievol.g5.edge-fixture": project,
                                  "com.docker.compose.service": service}},
            "HostConfig": {"PortBindings": {}},
            "State": {"Running": running},
            "NetworkSettings": {"Networks": {project: {"NetworkID": network_id}}},
            "Mounts": [],
        }

    database = row(database_id, "database", True)
    database["Mounts"] = [{"Type": "volume", "Destination": "/var/lib/postgresql/data",
                           "Name": volume, "Source": "/docker/volume"}]
    return {
        "project": project, "network_id": network_id, "database_id": database_id,
        "expected_ids": {database_id, edge_id, stopped_id}, "expected_db_oid": 16384,
        "containers": [database, row(edge_id, "nginx", True), row(stopped_id, "backend", False)],
        "network": {"Id": network_id, "Name": project, "Internal": True,
                    "Labels": {"medievol.g5.edge-fixture": project},
                    "Containers": {database_id: {}, edge_id: {}}},
        "volume": {"Name": volume, "Driver": "local", "Mountpoint": "/docker/volume"},
        "system_identifier": "7341234567890123456", "database_row": "game_migration_ci|16384|10",
    }


def test_source_identity_accepts_exact_multi_member_fixture(source_evidence):
    observed = source_identity(**source_evidence)
    assert observed.container == source_evidence["database_id"]
    assert observed.network == source_evidence["network_id"]
    assert observed.database == "game_migration_ci"
    assert observed.database_oid == 16384
    assert observed.database_owner_oid == 10
    assert observed.volume == source_evidence["volume"]["Name"]


@pytest.mark.parametrize("attack", [
    "extra_member", "missing_member", "started_writer", "lost_container", "other_network",
    "public_network", "project_label", "published_port", "database_service", "volume",
    "mountpoint", "database_name", "database_oid", "system_id",
])
def test_source_identity_rejects_drift(source_evidence, attack):
    e = deepcopy(source_evidence)
    if attack == "extra_member":
        e["network"]["Containers"]["f" * 64] = {}
    elif attack == "missing_member":
        e["network"]["Containers"].pop(e["database_id"])
    elif attack == "started_writer":
        e["containers"][2]["State"]["Running"] = True
    elif attack == "lost_container":
        e["containers"].pop()
    elif attack == "other_network":
        e["containers"][0]["NetworkSettings"]["Networks"]["other"] = {}
    elif attack == "public_network":
        e["network"]["Internal"] = False
    elif attack == "project_label":
        e["containers"][0]["Config"]["Labels"]["medievol.g5.edge-fixture"] = "other"
    elif attack == "published_port":
        e["containers"][0]["HostConfig"]["PortBindings"] = {"5432/tcp": [{}]}
    elif attack == "database_service":
        e["containers"][0]["Config"]["Labels"]["com.docker.compose.service"] = "backend"
    elif attack == "volume":
        e["volume"]["Name"] = "6" * 64
    elif attack == "mountpoint":
        e["volume"]["Mountpoint"] = "/other/volume"
    elif attack == "database_name":
        e["database_row"] = "g5_full_schema|16384|10"
    elif attack == "database_oid":
        e["database_row"] = "game_migration_ci|16385|10"
    elif attack == "system_id":
        e["system_identifier"] = str(2**64)
    with pytest.raises(StateError):
        source_identity(**e)


@pytest.mark.parametrize("field,value", [
    ("system_identifier", "7341234567890123457"),
    ("database_row", "game_migration_ci|16384|11"),
])
def test_reobserved_postgres_identity_differs(source_evidence, field, value):
    original = source_identity(**source_evidence)
    source_evidence[field] = value
    with pytest.raises(StateError, match="source identity changed"):
        assert_same_source(original, source_identity(**source_evidence))


def test_source_comparison_requires_exact_validated_type(source_evidence):
    observed = source_identity(**source_evidence)
    assert_same_source(observed, observed)
    with pytest.raises(StateError):
        assert_same_source(observed, dict(vars(observed)))


def test_source_observer_refuses_non_hosted_and_wrong_adapter(monkeypatch):
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    with pytest.raises(StateError, match="hosted CI"):
        observe_source(object())
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(StateError, match="original multiwriter source"):
        observe_source(object())


@pytest.mark.parametrize("after,expected", [
    ({"level": 2, "queue": {"id": 5, "target_level": 3, "paid_cost": {"wood": 4}}},
     "uncommitted job rolled back; queued request retained"),
    ({"level": 3, "queue": None}, "job completed atomically before drain"),
    ({"level": 2, "queue": None}, None),
    ({"level": 3, "queue": {"id": 5, "target_level": 3, "paid_cost": {"wood": 4}}}, None),
    ({"level": 2, "queue": {"id": 5, "target_level": 3, "paid_cost": {"wood": 9}}}, None),
    ({"level": 4, "queue": None}, None),
    ({"level": None, "queue": None}, None),
])
def test_inflight_queue_outcomes_are_atomic_and_preserve_exact_request(after, expected):
    from ops.ci_g5_multiwriter_lifecycle import classify_building_result
    before = {"level": 2, "queue": {"id": 5, "target_level": 3, "paid_cost": {"wood": 4}}}
    if expected is None:
        with pytest.raises(StateError, match="partial or unexpected"):
            classify_building_result(before, after, 2, 3)
    else:
        assert classify_building_result(before, after, 2, 3) == expected


@pytest.mark.parametrize("field", ["rows", "sequences", "database", "namespace", "hash"])
def test_source_restore_refuses_missing_or_different_evidence(field):
    from ops.ci_g5_multiwriter_source_restore import classify_restored
    before = {"rows": {"a": "confirmed"}, "sequences": {"s": "1:t"},
              "database": "db", "namespace": "acl", "catalog": ("schema",), "hash": "a"*64}
    after = deepcopy(before)
    assert classify_restored(before, after) == "exact_source_restore_verified"
    after[field] = None
    with pytest.raises(StateError):
        classify_restored(before, after)


@pytest.mark.parametrize("mutation", ["none", "false", "operator", "missing", "metadata", "non_target"])
def test_source_restore_known_index_difference_requires_typed_evidence(mutation, monkeypatch):
    import json
    import ops.ci_g5_multiwriter_source_restore as restore
    from pathlib import Path
    import runpy
    helpers = runpy.run_path(str(Path(__file__).with_name("test_g5_catalog_equivalence_predicate.py")))
    source, target = helpers["_evidence"](True), helpers["_evidence"](False)
    before = {"rows": {"a": "confirmed"}, "sequences": {"s": "1:t"},
              "database": "db", "namespace": "acl", "catalog": ("source",), "hash": "a"*64}
    after = deepcopy(before)
    after.update(catalog=("restored",), hash="b"*64)
    # Isolate the typed comparison; existing split_catalog has its own tests.
    monkeypatch.setattr(restore, "split_catalog", lambda blocks: "different" if mutation == "non_target" and blocks == after["catalog"] else "same")
    metadata, restored_metadata = {"unique": True}, {"unique": True}
    if mutation == "false":
        target["index"]["predicate"] = "false"
    elif mutation == "operator":
        target["index"]["predicate"] = target["index"]["predicate"].replace(":opno 98", ":opno 99", 1)
    elif mutation == "metadata":
        restored_metadata["unique"] = False
    kwargs = dict(source_predicate=json.dumps(source),
                  restored_predicate=None if mutation == "missing" else json.dumps(target),
                  source_index=metadata, restored_index=restored_metadata)
    if mutation == "none":
        assert restore.classify_restored(before, after, **kwargs) == "source_restored_exact_catalog_barrier_pending"
    else:
        with pytest.raises(StateError):
            restore.classify_restored(before, after, **kwargs)
