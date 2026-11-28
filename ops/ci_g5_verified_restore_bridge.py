"""Disposable GitHub-hosted PG15 lifecycle experiment; not a deployment adapter."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from ops.ci_g5_full_schema_restore import (
    APP, CANDIDATE, DB, PREVIOUS, ROOT, Fixture, RehearsalError, Snapshot,
    command, docker, require,
)
from ops.ci_g5_logical_clone import _single, identity
from ops.g5_adoption_observer import ObservationError, _schema_fingerprint
from ops.g5_cutover_lifecycle import G5Lifecycle, MigrationRejected, RecoveryRequired
from ops.g5_cutover_prepare import BackupReceipt, PreparationRequest
from ops.g5_cutover_state import CutoverStore, Phase, StateError
from ops.g5_pg15_writer_fence import FenceError


def catalog_hash(fixture):
    return _schema_fingerprint(fixture.dump(
        "--schema-only", "--no-owner", "--no-privileges").decode("utf-8"))


def build_historical_image(sha):
    require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha),
            "checkout identity unavailable")
    archive = command(["git", "-C", str(ROOT), "archive", "--format=tar",
                       sha + ":batalla_medieval_backend"]).stdout
    image = docker(["build", "--quiet", "-"], input=archive, timeout=900).stdout.decode().strip()
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "fixture image build failed")
    return image


class FixtureRestorePort:
    """Single-use bridge for the exclusively owned, disconnected CI fixture."""

    def __init__(self, fixture, request, expected_identity, *, historical=False,
                 restore_failure=False, drift=False):
        require(type(fixture) is Fixture and request.postgres_db == DB
                and request.compose_project == fixture.network,
                "fixture/request mismatch")
        self.fixture = fixture
        self.request = request
        self.expected_identity = expected_identity
        self.restore_failure = restore_failure
        self.historical = historical
        self.drift = drift
        self.receipt = None
        self.snapshot_fd = None
        self.snapshot_stamp = None
        self.baseline = None
        self.candidate = None
        self.role = None
        self.closed_admission = False
        self.stopped = False
        self.restored = False
        self.previous_hash = None
        self.restored_hash = None
        self.previous_data_matches = False
        self.drift_inventory = None

    def check_identity(self):
        require(identity(self.fixture) == self.expected_identity, "fixture identity changed")

    def close_admission(self):
        self.check_identity()
        self.closed_admission = True

    def fence_database_writes(self):
        self.check_identity()
        self.fixture.fence().engage()
        self.role = self.role_identity()

    def stop_writers(self):
        self.check_identity()
        self.stopped = True

    def role_identity(self):
        return self.fixture.admin.scalar(
            "SELECT oid||':'||rolname||':'||rolcanlogin||':'||rolsuper||':'||"
            "rolcreatedb||':'||rolcreaterole||':'||rolreplication||':'||rolbypassrls "
            f"FROM pg_roles WHERE rolname='{APP}';", "postgres")

    def verify_drain(self):
        require(self.closed_admission and self.stopped and self.role,
                "fixture barriers not established")
        self.check_identity()
        self.fixture.closed()
        require(self.role_identity() == self.role, "application role identity changed")
        self.check_identity()
        return True

    def capture_snapshot(self):
        self.verify_drain()
        self.fixture.scope()
        self.baseline = self.fixture.inventory()
        self.previous_hash = catalog_hash(self.fixture)
        payload = self.fixture.dump("--format=custom")
        require(payload.startswith(b"PGDMP"), "snapshot is not a custom archive")
        path = Path(self.request.backup_root) / "previous.dump"
        self.snapshot_fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                   0o600)
        with os.fdopen(os.dup(self.snapshot_fd), "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        info = os.fstat(self.snapshot_fd)
        self.receipt = Snapshot(path, hashlib.sha256(payload).hexdigest(),
                                info.st_dev, info.st_ino, info.st_size)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        self.snapshot_stamp = self.fd_stamp(self.snapshot_fd)
        self.verify_drain()
        require(self.fixture.inventory() == self.baseline
                and catalog_hash(self.fixture) == self.previous_hash,
                "fixture changed during snapshot")
        return BackupReceipt(str(self.receipt.path), self.receipt.sha256)

    @staticmethod
    def fd_stamp(fd):
        info = os.fstat(fd)
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def close(self):
        if self.snapshot_fd is not None:
            os.close(self.snapshot_fd)
            self.snapshot_fd = None

    def verify_continuity(self, current):
        require(current.operation_id == self.request.operation_id
                and current.previous_sha == self.request.previous_sha
                and current.candidate_sha == self.request.candidate_sha
                and current.compose_project == self.request.compose_project
                and current.postgres_db == DB and self.receipt is not None
                and current.backup_path == str(self.receipt.path)
                and current.backup_sha256 == self.receipt.sha256,
                "lifecycle identity changed")
        require(self.snapshot_fd is not None
                and self.fd_stamp(self.snapshot_fd) == self.snapshot_stamp,
                "snapshot identity changed")
        return self.verify_drain()

    def migrate(self, current):
        self.verify_continuity(current)
        self.fixture.scope()
        require(self.fixture.inventory() == self.baseline
                and catalog_hash(self.fixture) == self.previous_hash,
                "baseline catalog/data drift")
        self.fixture.admin.sql(
            "CREATE TABLE public.g5_candidate_only (id integer PRIMARY KEY);"
            "INSERT INTO public.g5_candidate_only VALUES (1);"
            + ("UPDATE public.worlds SET name='candidate';" if self.historical else
               "UPDATE public.fixture_rows SET value='candidate';"))
        self.fixture.scope()
        self.candidate = self.fixture.inventory()
        require(self.candidate != self.baseline, "candidate mutation missing")
        self.fixture.reject_candidate()
        if self.drift:
            self.fixture.admin.sql("CREATE TABLE public.g5_unexpected_drift (id integer);")
            self.drift_inventory = self.fixture.inventory()
        raise MigrationRejected("fixture SQL executor rejected division by zero and exited")

    def restore_previous(self, current, verified_fd):
        self.verify_continuity(current)
        require(self.candidate is not None and self.receipt is not None,
                "missing fixture evidence")
        # Snapshot checks the FD's inode, owner, size and digest; it never opens the path.
        require(self.fd_stamp(verified_fd) == self.snapshot_stamp, "snapshot identity changed")
        self.receipt.read_verified(verified_fd)
        self.fixture.restore(self.receipt, verified_fd, self.candidate,
                             fail=self.restore_failure)
        self.verify_continuity(current)
        if self.restore_failure:
            require(self.fixture.inventory() == self.candidate,
                    "failed transaction changed candidate")
            raise RehearsalError("fixture restore transaction rejected")
        self.restored = True

    def verify_previous_readonly(self, current):
        self.verify_continuity(current)
        require(self.restored, "restore did not complete")
        restored = self.fixture.inventory()
        self.restored_hash = catalog_hash(self.fixture)
        self.previous_data_matches = all(
            restored[field] == self.baseline[field]
            for field in ("rows", "sequences", "database", "namespace"))
        return (self.previous_data_matches and restored["catalog"] == self.baseline["catalog"]
                and self.restored_hash == self.previous_hash)

    def verify_candidate_readonly(self, current):
        raise RehearsalError("fixture must reject migration")

    def publish_candidate(self, current):
        raise RehearsalError("fixture cannot publish")

    def reopen_writers(self, current):
        raise RehearsalError("fixture cannot reopen writers")


def cleanup(fixture, expected):
    # Delete only the immutable IDs observed after creation, never a replacement
    # found by name. Refuse cleanup if the network or volume identity drifted.
    require(identity(fixture) == expected, "fixture cleanup identity changed")
    docker(["rm", "--force", "--volumes", expected["container"]])
    network = _single(docker(["network", "inspect", expected["network"]]).stdout)
    key, value = fixture.label.split("=", 1)
    require(network.get("Id") == expected["network"]
            and network.get("Labels", {}).get(key) == value
            and not network.get("Containers"), "fixture cleanup network changed")
    docker(["network", "rm", expected["network"]])


def seed_synthetic(fixture):
    fixture.admin.sql(
        "CREATE TABLE public.alembic_version (version_num varchar(32) PRIMARY KEY);"
        f"INSERT INTO public.alembic_version VALUES ('{PREVIOUS}');"
        "CREATE TABLE public.fixture_rows (id serial PRIMARY KEY, value text NOT NULL);"
        f"GRANT USAGE ON SCHEMA public TO {APP};"
        f"GRANT INSERT, SELECT ON public.fixture_rows TO {APP};"
        f"GRANT USAGE, SELECT ON SEQUENCE public.fixture_rows_id_seq TO {APP};")
    result = fixture.app("INSERT INTO public.fixture_rows(value) VALUES ('confirmed') RETURNING id;")
    require(result.returncode == 0 and result.stdout.strip() == b"1",
            "application write not confirmed")


def classify_outcome(scenario, port, error):
    """Bind each injected scenario to its own observed outcome, not merely a closed phase."""
    if isinstance(error, RecoveryRequired):
        require(scenario in {"synthetic", "historical"}
                and str(error) == "migration rejected; previous data restored, writers remain closed"
                and port.restored and port.previous_data_matches
                and port.previous_hash is not None
                and port.restored_hash == port.previous_hash
                and port.fixture.inventory() == port.baseline,
                "unexpected recovery outcome")
        return "exact_restore_verified"
    if isinstance(error, RehearsalError):
        if scenario == "restore-failure":
            require(str(error) == "fixture restore transaction rejected"
                    and not port.restored and port.candidate is not None
                    and port.fixture.inventory() == port.candidate,
                    "unexpected restore failure")
            return "restore_failed_candidate_retained"
        require(scenario == "drift" and str(error) == "candidate catalog/data drift"
                and not port.restored and port.drift_inventory is not None
                and port.fixture.inventory() == port.drift_inventory,
                "unexpected drift outcome")
        return "drift_refused_without_mutation"
    require(isinstance(error, StateError) and scenario == "historical"
            and str(error) == "previous release recovery could not be verified"
            and port.restored and port.previous_data_matches
            and port.previous_hash is not None and port.restored_hash is not None
            and port.restored_hash != port.previous_hash,
            "unexpected lifecycle failure")
    return "historical_exact_catalog_barrier_pending"


def run_case(image, workspace, scenario):
    fixture = Fixture(image)
    expected = None
    port = None
    try:
        fixture.start()
        expected = identity(fixture)
        # All SQL/restore commands address the immutable container ID.
        fixture.name = expected["container"]
        fixture.admin.container = expected["container"]
        if scenario == "historical":
            fixture.migrate(PREVIOUS)
            fixture.seed()
        else:
            seed_synthetic(fixture)
        host, backups = workspace / "host", workspace / "backups"
        host.mkdir(mode=0o700)
        (host / ".ops-state").mkdir(mode=0o700)
        backups.mkdir(mode=0o700)
        request = PreparationRequest(str(host), str(backups), "ci-verified-restore",
                                     "a" * 40, "b" * 40, fixture.network, DB)
        port = FixtureRestorePort(fixture, request, expected, historical=scenario == "historical",
                                  restore_failure=scenario == "restore-failure",
                                  drift=scenario == "drift")
        try:
            G5Lifecycle().execute(request, port)
        except (RecoveryRequired, RehearsalError, StateError) as error:
            outcome = classify_outcome(scenario, port, error)
        else:
            raise RehearsalError("unexpected successful lifecycle completion")
        require(CutoverStore(str(host)).show().phase is Phase.RECOVERY_REQUIRED,
                "recovery phase missing")
        port.verify_drain()
        return {"scenario": scenario, "outcome": outcome,
                "source_catalog_sha256": port.previous_hash,
                "restored_catalog_sha256": port.restored_hash,
                "writers_closed": True, "production_authorized": False}
    finally:
        if port is not None:
            port.close()
        if expected is not None:
            cleanup(fixture, expected)
        elif fixture.resources:
            print("fixture identity unavailable; resources retained", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("synthetic", "restore-failure", "drift", "historical"),
                        default="synthetic")
    args = parser.parse_args(argv)
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("CI") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        print("verified restore bridge requires GitHub-hosted CI", file=sys.stderr)
        return 2
    try:
        sha = command(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).stdout.decode().strip()
        require(re.fullmatch(r"[0-9a-f]{40}", sha), "checkout identity unavailable")
        image = None
        if args.scenario == "historical":
            image = build_historical_image(sha)
        with tempfile.TemporaryDirectory(prefix="bm-g5-verified-") as directory:
            result = run_case(image, Path(directory), args.scenario)
        print(json.dumps(result | {"head": sha}, sort_keys=True))
        return 0
    except (RehearsalError, StateError, FenceError, ObservationError,
            subprocess.TimeoutExpired, OSError, ValueError):
        print("verified restore bridge failed closed; no release authorization", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
