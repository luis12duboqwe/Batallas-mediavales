"""Local contract regressions only; these do not exercise Docker or PostgreSQL."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from ops.g5_cutover_lifecycle import G5Lifecycle, MigrationRejected, RecoveryRequired
from ops.g5_cutover_prepare import BackupReceipt, PreparationRequest
from ops.g5_cutover_state import CutoverStore, Phase, StateError


class SnapshotPort:
    """Synthetic lifecycle port that pins the archive captured during preparation."""

    def __init__(self, request, scenario):
        self.request = request
        self.scenario = scenario
        self.path = Path(request.backup_root) / "snapshot.dump"
        self.snapshot_fd = None
        self.stamp = None
        self.data = b"previous committed rows"
        self.calls = []
        self.published = False

    def close(self):
        if self.snapshot_fd is not None:
            os.close(self.snapshot_fd)
            self.snapshot_fd = None

    def close_admission(self):
        self.calls.append("close")

    def fence_database_writes(self):
        self.calls.append("fence")

    def stop_writers(self):
        self.calls.append("stop")

    def verify_drain(self):
        return True

    @staticmethod
    def file_stamp(fd):
        info = os.fstat(fd)
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def capture_snapshot(self):
        self.snapshot_fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.write(self.snapshot_fd, self.data)
        os.fsync(self.snapshot_fd)
        self.stamp = self.file_stamp(self.snapshot_fd)
        return BackupReceipt(str(self.path), hashlib.sha256(self.data).hexdigest())

    def verify_continuity(self, identity):
        if (identity.operation_id != self.request.operation_id
                or identity.backup_path != str(self.path)
                or self.snapshot_fd is None
                or self.file_stamp(self.snapshot_fd) != self.stamp):
            raise StateError("pinned snapshot identity changed")
        if self.scenario == "uncertain" and "migrate" in self.calls:
            return False
        return True

    def replace_snapshot(self, contents):
        replacement = self.path.with_name("replacement.dump")
        replacement.write_bytes(contents)
        replacement.chmod(0o600)
        os.replace(replacement, self.path)

    def migrate(self, identity):
        self.calls.append("migrate")
        self.data = b"candidate rows"
        if self.scenario == "commit":
            return
        if self.scenario == "replace_before":
            self.replace_snapshot(b"previous committed rows")
        elif self.scenario == "mutate_before":
            self.path.write_bytes(b"tampered committed rows")
        raise MigrationRejected("fixture migration rejected and exited")

    def restore_previous(self, identity, verified_fd):
        self.calls.append("restore")
        if self.file_stamp(verified_fd) != self.stamp:
            raise StateError("verified descriptor is not the captured snapshot")
        if self.scenario == "replace_during":
            self.replace_snapshot(b"previous committed rows")
        elif self.scenario == "mutate_during":
            self.path.write_bytes(b"tampered committed rows")
        elif self.scenario == "restore_error":
            raise RuntimeError("fixture restore failed")
        self.data = os.read(verified_fd, 1024)

    def verify_previous_readonly(self, identity):
        self.calls.append("verify_previous")
        return self.data == b"previous committed rows"

    def verify_candidate_readonly(self, identity):
        self.calls.append("verify_candidate")
        return self.data == b"candidate rows"

    def publish_candidate(self, identity):
        self.calls.append("publish")
        self.published = True

    def reopen_writers(self, identity):
        self.calls.append("reopen")
        if not self.published:
            raise StateError("candidate not published")
        manifest = json.loads(
            (Path(self.request.host_root) / ".ops-state" / "g5-cutover.json").read_text()
        )["manifest"]
        if (manifest["phase"] != Phase.COMMITTED_WRITERS_ALLOWED.value
                or manifest["identity"]["backup_sha256"] != identity.backup_sha256):
            raise StateError("durable committed receipt missing")


class MultiwriterLifecycleContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        host, backups = root / "host", root / "backups"
        host.mkdir(mode=0o700)
        (host / ".ops-state").mkdir(mode=0o700)
        backups.mkdir(mode=0o700)
        self.request = PreparationRequest(
            str(host), str(backups), "ci-contract", "a" * 40, "b" * 40,
            "ci_contract", "game_ci",
        )
        self.store = CutoverStore(str(host))

    def tearDown(self):
        self.temp.cleanup()

    def new_port(self, scenario, request=None):
        port = SnapshotPort(request or self.request, scenario)
        self.addCleanup(port.close)
        return port

    def isolated_request(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        host, backups = root / "host", root / "backups"
        host.mkdir(mode=0o700)
        (host / ".ops-state").mkdir(mode=0o700)
        backups.mkdir(mode=0o700)
        return PreparationRequest(str(host), str(backups), "ci-contract", "a" * 40,
                                  "b" * 40, "ci_contract", "game_ci")

    def test_rejection_restores_captured_descriptor_and_remains_closed(self):
        port = self.new_port("rejected")
        with self.assertRaises(RecoveryRequired):
            G5Lifecycle().execute(self.request, port)
        self.assertEqual(port.data, b"previous committed rows")
        self.assertEqual(self.store.show().phase, Phase.RECOVERY_REQUIRED)
        self.assertIn("verify_previous", port.calls)
        self.assertNotIn("reopen", port.calls)

    def test_changed_snapshot_before_restore_never_consumed(self):
        for scenario in ("replace_before", "mutate_before"):
            with self.subTest(scenario=scenario):
                request = self.isolated_request()
                port = self.new_port(scenario, request)
                with self.assertRaises(StateError):
                    G5Lifecycle().execute(request, port)
                self.assertEqual(CutoverStore(request.host_root).show().phase, Phase.RECOVERY_REQUIRED)
                self.assertNotIn("restore", port.calls)
                self.assertNotIn("reopen", port.calls)

    def test_changed_snapshot_during_consumption_never_verifies_or_reopens(self):
        for scenario in ("replace_during", "mutate_during"):
            with self.subTest(scenario=scenario):
                request = self.isolated_request()
                port = self.new_port(scenario, request)
                with self.assertRaises(StateError):
                    G5Lifecycle().execute(request, port)
                self.assertEqual(CutoverStore(request.host_root).show().phase, Phase.RECOVERY_REQUIRED)
                self.assertIn("restore", port.calls)
                self.assertNotIn("verify_previous", port.calls)
                self.assertNotIn("reopen", port.calls)

    def test_uncertain_barrier_and_restore_failure_stay_closed(self):
        for scenario in ("uncertain", "restore_error"):
            with self.subTest(scenario=scenario):
                request = self.isolated_request()
                port = self.new_port(scenario, request)
                with self.assertRaises((StateError, RuntimeError)):
                    G5Lifecycle().execute(request, port)
                self.assertEqual(CutoverStore(request.host_root).show().phase, Phase.RECOVERY_REQUIRED)
                self.assertNotIn("reopen", port.calls)
                if scenario == "uncertain":
                    self.assertNotIn("restore", port.calls)

    def test_commit_forbids_previous_snapshot_restore(self):
        port = self.new_port("commit")
        result = G5Lifecycle().execute(self.request, port)
        self.assertEqual(result.phase, Phase.COMMITTED_WRITERS_ALLOWED)
        self.assertLess(port.calls.index("publish"), port.calls.index("reopen"))
        with self.assertRaises(StateError):
            with self.store.verify_restore_allowed(result.identity, self.request.backup_root):
                self.fail("committed snapshot must not be restored")

    def test_adapter_rejects_different_fd_even_with_identical_contents(self):
        port = self.new_port("rejected")
        port.capture_snapshot()
        other = Path(self.request.backup_root) / "other.dump"
        other.write_bytes(b"previous committed rows")
        with other.open("rb") as stream, self.assertRaises(StateError):
            port.restore_previous(None, stream.fileno())


if __name__ == "__main__":
    unittest.main()
