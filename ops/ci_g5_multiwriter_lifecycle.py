"""Offline building block for a future shared-fixture lifecycle adapter.

This module does not run a fixture, certify writer exclusion, or authorize a
restore. In particular, the existing multiwriter and restore laboratories do
not share a database and the latter requires a sole network member. An adapter
must establish those facts and continuous barriers separately.

PinnedBackup binds a descriptor retained *while the archive is captured* to
the descriptor subsequently supplied by CutoverStore. It is not a substitute
for CutoverStore's path, phase, lock, or archive verification.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass

from ops.ci_g5_actual_multiwriter import Preparation, inspect_container, require_hosted, run
from ops.ci_g5_actual_migration import DATABASE
from ops.g5_cutover_prepare import BackupReceipt, PreparationRequest
from ops.g5_cutover_state import Identity, StateError


_HEX_ID = re.compile(r"[0-9a-f]{64}")
_OID = re.compile(r"[1-9][0-9]{0,19}")


@dataclass(frozen=True)
class SourceIdentity:
    """Observed source identity; equality alone does not establish continuity."""

    container: str
    network: str
    volume: str
    system_identifier: str
    database: str
    database_oid: int
    database_owner_oid: int


def source_identity(*, project, network_id, database_id, expected_ids, expected_db_oid,
                    containers, network, volume, system_identifier, database_row):
    """Validate a multi-member network without substituting a restore witness.

    These are point-in-time observations; callers must retain exclusive
    ownership and independently enforce all writer/privileged barriers.
    """
    def valid_id(value):
        return isinstance(value, str) and _HEX_ID.fullmatch(value) is not None

    if (not isinstance(project, str) or not re.fullmatch(r"bm-g5-edge-[0-9a-f]{32}", project)
            or not valid_id(network_id) or not valid_id(database_id)
            or not isinstance(expected_ids, (set, frozenset))
            or not expected_ids or any(not valid_id(cid) for cid in expected_ids)
            or database_id not in expected_ids or type(expected_db_oid) is not int
            or expected_db_oid <= 0):
        raise StateError("invalid multiwriter source binding")
    if (not isinstance(network, dict) or network.get("Id") != network_id
            or network.get("Name") != project or network.get("Internal") is not True
            or not isinstance(network.get("Labels"), dict)
            or network.get("Labels", {}).get("medievol.g5.edge-fixture") != project
            or not isinstance(network.get("Containers"), dict)):
        raise StateError("multiwriter network identity changed")
    if not isinstance(containers, list):
        raise StateError("multiwriter container evidence unavailable")
    seen = {}
    running = set()
    for row in containers:
        if not isinstance(row, dict):
            raise StateError("invalid multiwriter container evidence")
        cid = row.get("Id")
        config, host, state = row.get("Config"), row.get("HostConfig"), row.get("State")
        settings = row.get("NetworkSettings")
        if (not valid_id(cid) or cid not in expected_ids or cid in seen
                or not isinstance(config, dict) or not isinstance(config.get("Labels"), dict)
                or config["Labels"].get("com.docker.compose.project") != project
                or config["Labels"].get("medievol.g5.edge-fixture") != project
                or not isinstance(host, dict) or host.get("PortBindings") not in (None, {})
                or not isinstance(state, dict) or type(state.get("Running")) is not bool
                or not isinstance(settings, dict) or not isinstance(settings.get("Networks"), dict)
                or set(settings["Networks"]) != {project}
                or not isinstance(settings["Networks"][project], dict)
                or settings["Networks"][project].get("NetworkID") != network_id):
            raise StateError("multiwriter container identity changed")
        if state["Running"]:
            running.add(cid)
        seen[cid] = row
    if set(seen) != expected_ids or set(network["Containers"]) != running or database_id not in running:
        raise StateError("multiwriter network membership changed")
    database = seen[database_id]
    if database["Config"]["Labels"].get("com.docker.compose.service") != "database":
        raise StateError("database container service changed")
    mounts = database.get("Mounts")
    if (not isinstance(mounts, list) or len(mounts) != 1
            or not isinstance(mounts[0], dict) or mounts[0].get("Type") != "volume"
            or mounts[0].get("Destination") != "/var/lib/postgresql/data"
            or not valid_id(mounts[0].get("Name"))):
        raise StateError("database volume identity unavailable")
    name = mounts[0]["Name"]
    if (not isinstance(volume, dict) or volume.get("Name") != name
            or volume.get("Driver") != "local" or not isinstance(volume.get("Mountpoint"), str)
            or not volume["Mountpoint"] or volume["Mountpoint"] != mounts[0].get("Source")):
        raise StateError("database volume identity changed")
    if (not isinstance(system_identifier, str) or not _OID.fullmatch(system_identifier)
            or int(system_identifier) >= 2**64 or not isinstance(database_row, str)):
        raise StateError("PostgreSQL identity unavailable")
    fields = database_row.split("|")
    if (len(fields) != 3 or fields[0] != DATABASE
            or not _OID.fullmatch(fields[1]) or not _OID.fullmatch(fields[2])
            or int(fields[1]) >= 2**32 or int(fields[2]) >= 2**32
            or int(fields[1]) != expected_db_oid):
        raise StateError("source database identity changed")
    return SourceIdentity(database_id, network_id, name, system_identifier,
                          fields[0], int(fields[1]), int(fields[2]))


def assert_same_source(expected, observed):
    """Reject any difference in independently observed source identities."""
    if (type(expected) is not SourceIdentity or type(observed) is not SourceIdentity
            or observed != expected):
        raise StateError("multiwriter source identity changed")


def observe_source(preparation):
    """Observe the actual #239 source, with #239's drain checks on both sides.

    This does not call #241's sole-member identity guard or claim an interval
    of exclusion. It is an input to, not a replacement for, such an adapter.
    """
    require_hosted()
    if (type(preparation) is not Preparation
            or type(preparation.request) is not PreparationRequest
            or preparation.request.postgres_db != DATABASE
            or not re.fullmatch(r"bm-g5-edge-[0-9a-f]{32}", preparation.request.compose_project)
            or not isinstance(preparation.database, str)
            or not _HEX_ID.fullmatch(preparation.database)
            or not isinstance(preparation.network, str)
            or not _HEX_ID.fullmatch(preparation.network)
            or not isinstance(preparation.ids, set)
            or preparation.database not in preparation.ids
            or preparation.original_db.database != DATABASE
            or preparation.admin.container != preparation.database):
        raise StateError("not the original multiwriter source")
    if preparation.verify_drain() is not True:
        raise StateError("multiwriter drain unavailable")
    try:
        containers = [inspect_container(cid) for cid in preparation.ids]
        networks = json.loads(run(["network", "inspect", preparation.network]))
        db_row = next(row for row in containers if row["Id"] == preparation.database)
        mounts = db_row["Mounts"]
        volume_name = mounts[0]["Name"]
        if not isinstance(volume_name, str) or not _HEX_ID.fullmatch(volume_name):
            raise StateError("database volume identity unavailable")
        volumes = json.loads(run(["volume", "inspect", volume_name]))
        if (not isinstance(networks, list) or len(networks) != 1
                or not isinstance(volumes, list) or len(volumes) != 1):
            raise StateError("ambiguous multiwriter identity")
        system_id = preparation.admin.sql("SELECT system_identifier::text FROM pg_control_system();")
        row = preparation.admin.sql(
            "SELECT datname,oid,datdba FROM pg_database "
            f"WHERE datname='{DATABASE}';")
        result = source_identity(
            project=preparation.request.compose_project, network_id=preparation.network,
            database_id=preparation.database, expected_ids=preparation.ids,
            expected_db_oid=preparation.original_db.database_oid, containers=containers,
            network=networks[0], volume=volumes[0], system_identifier=system_id, database_row=row)
    except (KeyError, IndexError, TypeError, StopIteration, ValueError) as exc:
        raise StateError("multiwriter source evidence unavailable") from exc
    if preparation.verify_drain() is not True:
        raise StateError("multiwriter drain changed during observation")
    return result


def _stamp(fd):
    if type(fd) is not int or fd < 0:
        raise StateError("invalid backup descriptor")
    try:
        info = os.fstat(fd)
    except OSError as exc:
        raise StateError("backup descriptor unavailable") from exc
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid() or info.st_nlink != 1
            or info.st_size <= 0):
        raise StateError("unsafe backup descriptor")
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _digest(fd, size):
    digest = hashlib.sha256()
    offset = 0
    try:
        while offset < size:
            block = os.pread(fd, min(1024 * 1024, size - offset), offset)
            if not block:
                raise StateError("backup truncated during verification")
            digest.update(block)
            offset += len(block)
    except OSError as exc:
        raise StateError("backup descriptor unreadable") from exc
    return digest.hexdigest()


class PinnedBackup:
    """Own a duplicate of the original capture FD until explicit close."""

    def __init__(self, request: PreparationRequest, receipt: BackupReceipt, capture_fd: int):
        if type(request) is not PreparationRequest or type(receipt) is not BackupReceipt:
            raise StateError("invalid backup binding")
        self._fd = None
        self.request = request
        self.receipt = receipt
        try:
            if type(capture_fd) is not int or capture_fd < 0:
                raise StateError("invalid backup descriptor")
            self._fd = os.dup(capture_fd)
            self._stamp = _stamp(self._fd)
            if (_digest(self._fd, self._stamp[5]) != receipt.sha256
                    or _stamp(self._fd) != self._stamp):
                raise StateError("captured backup changed or checksum mismatch")
        except OSError as exc:
            self.close()
            raise StateError("backup descriptor unavailable") from exc
        except BaseException:
            self.close()
            raise

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def verify(self, identity: Identity, verified_fd: int):
        """Check exact lifecycle identity and archive; return no restore authority."""
        request, receipt = self.request, self.receipt
        if (type(identity) is not Identity
                or identity.operation_id != request.operation_id
                or identity.previous_sha != request.previous_sha
                or identity.candidate_sha != request.candidate_sha
                or identity.compose_project != request.compose_project
                or identity.postgres_db != request.postgres_db
                or identity.backup_path != receipt.path
                or identity.backup_sha256 != receipt.sha256):
            raise StateError("lifecycle backup identity changed")
        if self._fd is None:
            raise StateError("backup pin is closed")
        if _stamp(self._fd) != self._stamp or _stamp(verified_fd) != self._stamp:
            raise StateError("backup descriptor identity changed")
        if (_digest(verified_fd, self._stamp[5]) != receipt.sha256
                or _stamp(verified_fd) != self._stamp
                or _stamp(self._fd) != self._stamp):
            raise StateError("backup changed during verification")
