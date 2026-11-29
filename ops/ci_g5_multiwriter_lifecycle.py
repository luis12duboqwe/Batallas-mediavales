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


def classify_building_result(before, after, previous_level, target_level):
    """Accept only an atomic completion or retention of the exact committed queue."""
    if (type(previous_level) is not int or type(target_level) is not int
            or previous_level < 0 or target_level != previous_level + 1
            or not isinstance(before, dict) or set(before) != {"level", "queue"}
            or before["level"] != previous_level or not isinstance(before["queue"], dict)
            or before["queue"].get("target_level") != target_level
            or not isinstance(after, dict) or set(after) != {"level", "queue"}):
        raise StateError("invalid in-flight building evidence")
    if after == before:
        return "uncommitted job rolled back; queued request retained"
    if after == {"level": target_level, "queue": None}:
        return "job completed atomically before drain"
    raise StateError("in-flight job left partial or unexpected committed state")


class InFlightBuilding:
    """Hold a fixture-only building row; observe the actual worker ORM transaction.

    The SQL fence may terminate the blocker or the worker first. Both atomic
    outcomes are valid; a half-completed queue or snapshot mismatch is not.
    The caller owns the isolated multiwriter fixture and invokes the real fence.
    """

    def __init__(self, admin, database, city, queue_id, previous_level, target_level, worker_ips):
        import ipaddress
        require_hosted()
        if (admin.container != database or not _HEX_ID.fullmatch(database)
                or any(type(n) is not int or n <= 0 for n in (city, queue_id, target_level))
                or type(previous_level) is not int or previous_level < 0
                or target_level != previous_level + 1 or len(worker_ips) != 2):
            raise StateError("invalid in-flight fixture binding")
        ips = tuple(str(ipaddress.IPv4Address(ip)) for ip in worker_ips)
        if len(set(ips)) != 2 or any(not ipaddress.IPv4Address(ip).is_private for ip in ips):
            raise StateError("invalid worker fixture addresses")
        self.admin, self.database, self.city, self.queue_id = admin, database, city, queue_id
        self.previous_level, self.target_level, self.ips = previous_level, target_level, ips
        self.holder = None
        self.blocker_pid = None
        self.worker_pid = None
        self.before = None

    def state(self, database=DATABASE):
        if database not in (DATABASE, "multiwriter_snapshot_probe"):
            raise StateError("unexpected in-flight evidence database")
        raw = self.admin.sql(
            "SELECT json_build_object('level',(SELECT level FROM buildings "
            f"WHERE city_id={self.city} AND name='warehouse'),"
            "'queue',(SELECT to_jsonb(q) FROM building_queue q "
            f"WHERE q.id={self.queue_id} AND q.city_id={self.city}))::text;",
            database)
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            raise StateError("in-flight queue evidence unavailable") from None

    def _waiting_pid(self):
        if type(self.blocker_pid) is not int or self.blocker_pid <= 0:
            raise StateError("in-flight lock holder unavailable")
        first, second = self.ips
        value = self.admin.sql(
            "SELECT COALESCE(string_agg(pid::text,',' ORDER BY pid),'') "
            "FROM pg_stat_activity WHERE "
            f"datname='{DATABASE}' AND usename='game_app' AND backend_type='client backend' "
            f"AND host(client_addr) IN ('{first}','{second}') "
            "AND state='active' AND xact_start IS NOT NULL AND wait_event_type='Lock' "
            f"AND {self.blocker_pid}=ANY(pg_blocking_pids(pid)) "
            "AND query ~* 'FROM[[:space:]]+buildings' "
            "AND query ~* 'FOR[[:space:]]+UPDATE';")
        if not value:
            return None
        if not re.fullmatch(r"[1-9][0-9]*", value):
            raise StateError("ambiguous in-flight worker transaction")
        return int(value)

    def start(self):
        import select
        import subprocess
        from ops.ci_g5_edge_admission import docker_command, docker_env
        from ops.ci_g5_integrated_runtime import wait_until

        if self.holder is not None:
            raise StateError("in-flight lock already established")
        self.holder = subprocess.Popen(
            docker_command(["exec", "-i", self.database, "psql", "-X", "-Atq",
                            "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", DATABASE]),
            env=docker_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True)
        self.holder.stdin.write(
            "BEGIN;\n"
            "SELECT pg_backend_pid()::text||'|'||id::text FROM buildings "
            f"WHERE city_id={self.city} AND name='warehouse' FOR UPDATE;\n")
        self.holder.stdin.flush()
        ready, _, _ = select.select([self.holder.stdout], [], [], 15)
        line = self.holder.stdout.readline().strip() if ready else ""
        match = re.fullmatch(r"([1-9][0-9]*)\|([1-9][0-9]*)", line)
        if not match:
            raise StateError("fixture building lock unavailable")
        self.blocker_pid = int(match.group(1))
        updated = self.admin.sql(
            "UPDATE building_queue SET finish_time=now()-interval '2 seconds' "
            f"WHERE id={self.queue_id} AND city_id={self.city} "
            f"AND building_type='warehouse' AND target_level={self.target_level} "
            "RETURNING id;", DATABASE)
        if updated != str(self.queue_id):
            raise StateError("in-flight queue not established")
        self.before = self.state()
        classify_building_result(self.before, self.before, self.previous_level, self.target_level)
        wait_until(lambda: self._waiting_pid() is not None,
                   "actual worker did not enter blocked building transaction")
        self.worker_pid = self._waiting_pid()
        self.assert_waiting()

    def assert_waiting(self):
        if (self.worker_pid is None or self._waiting_pid() != self.worker_pid
                or self.state() != self.before):
            raise StateError("actual worker transaction changed before SQL fence")

    def closed_result(self):
        if self.worker_pid is None or self.blocker_pid is None:
            raise StateError("actual worker transaction was never established")
        active = self.admin.sql(
            f"SELECT count(*) FROM pg_stat_activity WHERE datname='{DATABASE}' "
            f"AND pid IN ({self.worker_pid},{self.blocker_pid});")
        if active != "0":
            raise StateError("in-flight transaction survived writer fence")
        after = self.state()
        return {"state": after, "outcome": classify_building_result(
            self.before, after, self.previous_level, self.target_level)}

    def assert_witness(self, result, database):
        if self.state(database) != result["state"]:
            raise StateError("snapshot lost committed in-flight queue or building state")

    def close(self):
        if self.holder is not None:
            try:
                self.holder.stdin.close()
            except (OSError, BrokenPipeError):
                pass
            if self.holder.poll() is None:
                self.holder.kill()
            self.holder.wait(timeout=10)
            self.holder.stdout.close()
            self.holder = None


def main():
    import sys
    from ops.ci_g5_actual_multiwriter import run_case
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--source-restore"):
        print("usage: python -m ops.ci_g5_multiwriter_lifecycle WORKSPACE [--source-restore]", file=sys.stderr)
        return 2
    run_case(sys.argv[1], in_flight=True, source_restore=len(sys.argv) == 3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
