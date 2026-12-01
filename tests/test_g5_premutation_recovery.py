"""Fail-closed contracts for the hosted G5 pre-mutation crash rehearsal."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from ops import ci_g5_premutation_recovery as drill
from ops.g5_cutover_state import CutoverStore, Identity, Phase, StateError


def _roots(tmp_path):
    host = tmp_path / "host"
    host.mkdir(mode=0o700)
    state = host / ".ops-state"
    state.mkdir(mode=0o700)
    backup = tmp_path / "backup"
    backup.mkdir(mode=0o700)
    marker = state / drill.MARKER
    marker.write_text("version=1\noperation_id=unit-operation\n", encoding="ascii")
    marker.chmod(0o600)
    return host, state, backup


def _prepared(host, backup):
    archive = backup / "cutover.dump"
    archive.write_bytes(b"synthetic immutable snapshot")
    archive.chmod(0o600)
    identity = Identity(
        "unit-operation", "a" * 40, "b" * 40,
        hashlib.sha256(archive.read_bytes()).hexdigest(), str(archive),
        "unit_project", "unit_db",
    )
    CutoverStore(str(host)).prepare(identity, str(backup))
    return archive


@pytest.mark.parametrize("variable,value", [
    ("CI", None),
    ("GITHUB_ACTIONS", "false"),
    ("RUNNER_ENVIRONMENT", "self-hosted"),
    ("G5_PREMUTATION_RECOVERY_LIVE", None),
])
def test_hosted_guard_rejects_before_docker(monkeypatch, variable, value):
    for key, expected in (
        ("CI", "true"),
        ("GITHUB_ACTIONS", "true"),
        ("RUNNER_ENVIRONMENT", "github-hosted"),
        ("G5_PREMUTATION_RECOVERY_LIVE", "1"),
    ):
        monkeypatch.setenv(key, expected)
    if value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, value)
    monkeypatch.setattr(
        Path, "is_socket", lambda _path: pytest.fail("Docker must not be inspected")
    )
    with pytest.raises(StateError, match="opted-in GitHub-hosted CI"):
        drill.require_hosted()


def test_stage_matrix_marks_each_irreversible_boundary():
    assert drill.STAGES == (
        "activation", "admission", "sql-fence", "stop",
        "backup-fsync", "prepared", "before-migrating",
    )


@pytest.mark.parametrize(
    "closed,code,stdout,stderr,expected",
    [
        (False, 0, "  HTTP/1.1 200 OK\n", "", 200),
        (True, 8, "", "  HTTP/1.1 503 Service Unavailable\n", 503),
    ],
)
def test_http_probe_accepts_exact_status_and_exit(closed, code, stdout, stderr, expected):
    assert drill._validate_http_observation("admission", closed, code, stdout, stderr) == expected


@pytest.mark.parametrize(
    "closed,code,stdout,stderr,expected_error",
    [
        (False, 0, "", "", "missing"),
        (False, 0, "HTTP/1.1 200 OK\nHTTP/1.1 200 OK\n", "", "observed_statuses"),
        (False, 8, "HTTP/1.1 200 OK\n", "", "exit"),
        (True, 0, "", "HTTP/1.1 503 Service Unavailable\n", "exit"),
        (True, 8, "HTTP/1.1 200 OK\n", "", "status"),
        (True, 8, "HTTP/1.1 503 Service Unavailable\nHTTP/1.1 503 Again\n", "", "observed_statuses"),
    ],
)
def test_http_probe_rejects_missing_ambiguous_or_wrong_boundary(
    closed, code, stdout, stderr, expected_error
):
    with pytest.raises(StateError, match=expected_error):
        drill._validate_http_observation("activation" if not closed else "stop",
                                         closed, code, stdout, stderr)


class _FakeLeader:
    pid = 12345

    def __init__(self, returncode=None):
        self.returncode = returncode

    def poll(self):
        return self.returncode


def test_process_group_never_signals_after_leader_exits(monkeypatch):
    called = []
    monkeypatch.setattr(drill.os, "killpg", lambda *args: called.append(args))
    group = drill._OwnedProcessGroup(_FakeLeader(returncode=0), _FakeLeader.pid)
    with pytest.raises(StateError, match="sentinel has exited"):
        group.signal(drill.signal.SIGTERM)
    assert called == []


def test_process_group_rejects_reused_or_changed_group_identity(monkeypatch):
    called = []
    monkeypatch.setattr(drill.os, "getpgid", lambda _pid: _FakeLeader.pid + 1)
    monkeypatch.setattr(drill.os, "killpg", lambda *args: called.append(args))
    group = drill._OwnedProcessGroup(_FakeLeader(), _FakeLeader.pid)
    with pytest.raises(StateError, match="identity changed"):
        group.signal(drill.signal.SIGTERM)
    assert called == []


def test_process_group_signals_only_while_owned_leader_is_live(monkeypatch):
    called = []
    monkeypatch.setattr(drill.os, "getpgid", lambda _pid: _FakeLeader.pid)
    monkeypatch.setattr(drill.os, "killpg", lambda *args: called.append(args))
    group = drill._OwnedProcessGroup(_FakeLeader(), _FakeLeader.pid)
    group.signal(drill.signal.SIGTERM)
    assert called == [(_FakeLeader.pid, drill.signal.SIGTERM)]


def test_owned_sentinel_stays_alive_after_coordinator_exit(monkeypatch, tmp_path):
    for key in ("CI", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "G5_PREMUTATION_RECOVERY_LIVE"):
        monkeypatch.delenv(key, raising=False)
    group = drill._OwnedProcessGroup.start(tmp_path.resolve(), "activation")
    try:
        result = group.wait_result(timeout=20)
        assert result["returncode"] != -drill.signal.SIGKILL
        assert group.sentinel.poll() is None
        group.signal(drill.signal.SIGTERM)
        assert group.sentinel.poll() is None
    finally:
        group.close()
    assert group.sentinel.poll() == 0


def test_missing_manifest_is_unresolved_not_no_mutation(tmp_path):
    host, _state, backup = _roots(tmp_path)
    report = drill.inspect_preparation(str(host), str(backup), "unit-operation")
    assert report["classification"] == "UNRESOLVED_NO_MANIFEST"
    assert "no_mutation" not in report


@pytest.mark.parametrize("contents", [b"", b"{", b'{"manifest":{},"sha256":"bad"}'])
def test_corrupt_or_truncated_manifest_is_not_reconciled(tmp_path, contents):
    host, state, backup = _roots(tmp_path)
    _prepared(host, backup)
    path = state / drill.MANIFEST
    path.write_bytes(contents)
    path.chmod(0o600)
    with pytest.raises(StateError):
        drill.inspect_preparation(str(host), str(backup), "unit-operation")


def test_unknown_phase_with_valid_checksum_is_rejected(tmp_path):
    host, state, backup = _roots(tmp_path)
    _prepared(host, backup)
    path = state / drill.MANIFEST
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["manifest"]["phase"] = "PREMUTATION_RECONCILED"
    canonical = json.dumps(
        envelope["manifest"], sort_keys=True, separators=(",", ":")
    ).encode()
    envelope["sha256"] = hashlib.sha256(canonical).hexdigest()
    path.write_text(json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n")
    path.chmod(0o600)
    with pytest.raises(StateError):
        drill.inspect_preparation(str(host), str(backup), "unit-operation")


def test_replaced_backup_receipt_does_not_match_prepared_identity(tmp_path):
    host, _state, backup = _roots(tmp_path)
    archive = _prepared(host, backup)
    archive.unlink()
    archive.write_bytes(b"replacement with same path")
    archive.chmod(0o600)
    with pytest.raises(StateError, match="backup identity"):
        drill.inspect_preparation(str(host), str(backup), "unit-operation")


def test_same_content_manifest_replacement_changes_identity(tmp_path):
    host, state, backup = _roots(tmp_path)
    _prepared(host, backup)
    before = drill.inspect_preparation(str(host), str(backup), "unit-operation")
    manifest = state / drill.MANIFEST
    contents = manifest.read_bytes()
    replacement = state / "replacement-manifest"
    replacement.write_bytes(contents)
    replacement.chmod(0o600)
    os.replace(replacement, manifest)
    after = drill.inspect_preparation(str(host), str(backup), "unit-operation")
    assert before["manifest"] == after["manifest"]
    assert before["manifest_file"] != after["manifest_file"]


def test_replaced_activation_marker_is_rejected(tmp_path):
    host, state, backup = _roots(tmp_path)
    marker = state / drill.MARKER
    marker.unlink()
    marker.write_text("version=1\noperation_id=other-operation\n", encoding="ascii")
    marker.chmod(0o600)
    with pytest.raises(StateError, match="marker identity"):
        drill.inspect_preparation(str(host), str(backup), "unit-operation")


def test_replaced_deploy_lock_is_rejected(tmp_path):
    host, state, _backup = _roots(tmp_path)
    lock = state / drill.DEPLOY_LOCK
    lock.touch(mode=0o600)
    lock.chmod(0o600)
    with pytest.raises(StateError, match="changed during reconciliation"):
        with drill._exclusive_deploy_lease(str(host)):
            replacement = state / "replacement.lock"
            replacement.touch(mode=0o600)
            replacement.chmod(0o600)
            os.replace(replacement, lock)


_LIVE_CI = (
    os.environ.get("CI") == "true"
    and os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    and os.environ.get("G5_PREMUTATION_RECOVERY_LIVE") == "1"
    and Path("/var/run/docker.sock").is_socket()
)


@pytest.mark.skipif(not _LIVE_CI, reason="requires opted-in GitHub-hosted local Docker")
def test_hosted_real_2_plus_2_process_death_matrix(tmp_path):
    workspace = tmp_path.resolve()
    workspace.chmod(0o700)
    results = drill.run(str(workspace))
    assert [result["stage"] for result in results] == list(drill.STAGES)
    assert [result["classification"] for result in results] == [
        "UNRESOLVED_NO_MANIFEST",
        "UNRESOLVED_NO_MANIFEST",
        "UNRESOLVED_NO_MANIFEST",
        "UNRESOLVED_NO_MANIFEST",
        "UNRESOLVED_NO_MANIFEST",
        "UNRESOLVED_PREPARED",
        "UNRESOLVED_PREPARED",
    ]
    assert results[0]["admission"] == "measured-open"
    assert all(result["admission"] == "closed" for result in results[1:])
    assert all(result["mutation_entered"] is False for result in results)


def test_mount_identity_is_order_independent_but_exact():
    from copy import deepcopy
    a = {"Type":"volume","Name":"fixture-volume","Source":"/volumes/fixture",
         "Destination":"/var/lib/postgresql/data","RW":True,"Driver":"local"}
    b = {"Type":"bind","Source":"/fixture/config","Destination":"/etc/nginx/config","RW":False}
    baseline = drill._mount_identity({"Mounts":[a,b]})
    assert drill._mount_identity({"Mounts":[b,a]}) == baseline
    for field, changed in [("Name","other"),("Source","/other"),("RW",False)]:
        altered = deepcopy(a)
        altered[field] = changed
        assert drill._mount_identity({"Mounts":[altered,b]}) != baseline
    with pytest.raises(StateError, match="destinations ambiguous"):
        drill._mount_identity({"Mounts":[a,dict(a)]})
