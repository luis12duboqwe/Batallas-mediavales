"""Offline guard tests; the CI runner exercises the actual PG15 restore."""
from copy import deepcopy
from pathlib import Path
import os
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops import ci_g5_verified_restore_bridge as bridge
from ops.ci_g5_full_schema_restore import Fixture, RehearsalError, Snapshot
from ops.g5_cutover_lifecycle import G5Lifecycle, MigrationRejected, RecoveryRequired
from ops.g5_cutover_prepare import PreparationRequest
from ops.g5_cutover_state import CutoverStore, Phase, StateError


@pytest.fixture
def laboratory(tmp_path, monkeypatch):
    host = tmp_path / "host"
    host.mkdir(mode=0o700)
    (host / ".ops-state").mkdir(mode=0o700)
    backup = tmp_path / "backup"
    backup.mkdir(mode=0o700)
    fixture = Fixture(None)
    request = PreparationRequest(str(host), str(backup), "ci-bridge",
                                 "a" * 40, "b" * 40, fixture.network, bridge.DB)
    expected = {"container": "owned"}
    original = {"catalog": ("schema",), "rows": {"table": "confirmed"},
                "sequences": {"seq": "1:t"}, "database": "db", "namespace": "acl"}
    state = {"identity": expected, "role": "123:game_app:false", "inventory": deepcopy(original),
             "hash": "baseline", "restores": 0, "closed": True}
    monkeypatch.setattr(bridge, "identity", lambda _: state["identity"])
    monkeypatch.setattr(bridge, "catalog_hash", lambda _: state["hash"])
    monkeypatch.setattr(fixture, "closed", lambda: bridge.require(state["closed"], "barrier"))
    monkeypatch.setattr(fixture, "scope", lambda: None)
    monkeypatch.setattr(fixture, "inventory", lambda: deepcopy(state["inventory"]))
    monkeypatch.setattr(fixture, "dump", lambda *args: b"PGDMPsnapshot")
    monkeypatch.setattr(fixture, "fence", lambda: type("Fence", (), {"engage": lambda _: None})())
    monkeypatch.setattr(fixture.admin, "scalar", lambda *args: state["role"])

    def sql(*args):
        state["inventory"]["rows"] = {"table": "candidate"}
        state["inventory"]["catalog"] = ("candidate",)
        state["hash"] = "candidate"

    def restore(receipt, fd, candidate, *, fail):
        receipt.read_verified(fd)
        bridge.require(state["inventory"] == candidate, "candidate catalog/data drift")
        state["restores"] += 1
        if not fail:
            state["inventory"] = deepcopy(original)
            state["hash"] = "baseline"

    monkeypatch.setattr(fixture.admin, "sql", sql)
    monkeypatch.setattr(fixture, "reject_candidate", lambda: None)
    monkeypatch.setattr(fixture, "restore", restore)
    port = bridge.FixtureRestorePort(fixture, request, expected)
    try:
        yield port, state
    finally:
        port.close()


def test_rejection_flows_through_lifecycle_fd_and_remains_closed(laboratory):
    port, state = laboratory
    with pytest.raises(RecoveryRequired, match="previous data restored"):
        G5Lifecycle().execute(port.request, port)
    assert state["restores"] == 1
    assert state["inventory"]["rows"] == {"table": "confirmed"}
    assert port.restored_hash == port.previous_hash
    assert CutoverStore(port.request.host_root).show().phase is Phase.RECOVERY_REQUIRED
    assert port.verify_drain() is True


@pytest.mark.parametrize("attack", ["digest", "replacement", "identity", "role",
                                    "barrier", "catalog", "exception"])
def test_uncertainty_never_restores_or_reopens(laboratory, monkeypatch, attack):
    port, state = laboratory
    migrate = port.migrate

    def attacked(current):
        if attack == "exception":
            raise RuntimeError("unclassified migration error")
        try:
            migrate(current)
        except MigrationRejected:
            if attack == "digest":
                port.receipt.path.write_bytes(b"PGDMPtampered")
            elif attack == "replacement":
                port.receipt.path.unlink()
                port.receipt.path.write_bytes(b"PGDMPsnapshot")
                port.receipt.path.chmod(0o600)
            elif attack == "identity":
                state["identity"] = {"container": "replacement"}
            elif attack == "role":
                state["role"] = "999:game_app:false"
            elif attack == "barrier":
                state["closed"] = False
            elif attack == "catalog":
                state["inventory"]["catalog"] = ("unexpected drift",)
            raise

    monkeypatch.setattr(port, "migrate", attacked)
    with pytest.raises((StateError, RehearsalError, RuntimeError)):
        G5Lifecycle().execute(port.request, port)
    assert state["restores"] == 0
    assert CutoverStore(port.request.host_root).show().phase is Phase.RECOVERY_REQUIRED


def test_wrong_fd_is_refused_before_restore(laboratory, tmp_path, monkeypatch):
    port, state = laboratory
    port.receipt = Snapshot.capture(Path(port.request.backup_root) / "previous.dump",
                                    b"PGDMPsnapshot")
    other = Snapshot.capture(tmp_path / "other.dump", b"PGDMPsnapshot")
    fd = other.open_verified()
    port.candidate = deepcopy(state["inventory"])
    monkeypatch.setattr(port, "verify_continuity", lambda _: True)
    try:
        with pytest.raises(RehearsalError, match="snapshot identity"):
            port.restore_previous(None, fd)
    finally:
        os.close(fd)
    assert state["restores"] == 0


def test_baseline_drift_refused_before_candidate_mutation(laboratory, monkeypatch):
    port, state = laboratory
    port.baseline = deepcopy(state["inventory"])
    port.previous_hash = state["hash"]
    state["inventory"]["rows"] = {"table": "unexpected"}
    monkeypatch.setattr(port, "verify_continuity", lambda _: True)
    with pytest.raises(RehearsalError, match="baseline catalog/data drift"):
        port.migrate(None)
    assert state["inventory"]["rows"] == {"table": "unexpected"}
    assert state["restores"] == 0


def test_cleanup_refuses_replaced_fixture(monkeypatch):
    fixture = Fixture(None)
    monkeypatch.setattr(bridge, "identity", lambda _: {"container": "replacement"})
    monkeypatch.setattr(bridge, "docker", lambda *a, **k: pytest.fail("cleanup invoked"))
    with pytest.raises(RehearsalError, match="cleanup identity changed"):
        bridge.cleanup(fixture, {"container": "original"})


@pytest.mark.parametrize("field", ["rows", "sequences", "database", "namespace", "catalog", "hash"])
def test_previous_verification_requires_exact_data_and_catalog(laboratory, monkeypatch, field):
    port, state = laboratory
    port.baseline = deepcopy(state["inventory"])
    port.previous_hash = state["hash"]
    port.restored = True
    monkeypatch.setattr(port, "verify_continuity", lambda _: True)
    if field == "hash":
        state["hash"] = "different"
    else:
        state["inventory"][field] = "different"
    assert port.verify_previous_readonly(None) is False


def test_verification_failure_never_reopens(laboratory, monkeypatch):
    port, state = laboratory
    monkeypatch.setattr(port, "verify_previous_readonly", lambda _: False)
    with pytest.raises(StateError, match="could not be verified"):
        G5Lifecycle().execute(port.request, port)
    assert state["restores"] == 1
    assert CutoverStore(port.request.host_root).show().phase is Phase.RECOVERY_REQUIRED


@pytest.mark.parametrize("failure", ["candidate", "publication"])
def test_candidate_or_publication_failure_never_restores_or_reopens(laboratory, monkeypatch, failure):
    port, state = laboratory
    monkeypatch.setattr(port, "migrate", lambda _: None)
    if failure == "publication":
        monkeypatch.setattr(port, "verify_candidate_readonly", lambda _: True)
    with pytest.raises(RehearsalError):
        G5Lifecycle().execute(port.request, port)
    assert state["restores"] == 0
    assert CutoverStore(port.request.host_root).show().phase is Phase.RECOVERY_REQUIRED


@pytest.mark.parametrize("missing", ["CI", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"])
def test_runner_refuses_non_hosted_environment(monkeypatch, missing):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.delenv(missing)
    monkeypatch.setattr(bridge, "docker", lambda *a, **k: pytest.fail("Docker invoked"))
    assert bridge.main([]) == 2


def test_fingerprint_uses_observer_dump_options(monkeypatch):
    calls = []
    fixture = type("Dump", (), {"dump": lambda _, *args: calls.append(args) or b"schema"})()
    assert bridge.catalog_hash(fixture) == bridge._schema_fingerprint("schema")
    assert calls == [("--schema-only", "--no-owner", "--no-privileges")]


def test_historical_image_built_from_exact_git_tree(monkeypatch):
    calls = []
    image = "sha256:" + "f" * 64

    def command(args, **kwargs):
        calls.append(args)
        return type("Result", (), {"stdout": b"git archive"})()

    def docker(args, **kwargs):
        assert args == ["build", "--quiet", "-"]
        assert kwargs["input"] == b"git archive"
        return type("Result", (), {"stdout": image.encode()})()

    monkeypatch.setattr(bridge, "command", command)
    monkeypatch.setattr(bridge, "docker", docker)
    assert bridge.build_historical_image("a" * 40) == image
    assert calls[0][-2:] == ["--format=tar", "a" * 40 + ":batalla_medieval_backend"]


@pytest.mark.parametrize("scenario,kind,expected", [
    ("synthetic", "exact", "exact_restore_verified"),
    ("historical", "exact", "exact_restore_verified"),
    ("historical", "historical", "historical_exact_catalog_barrier_pending"),
    ("drift", "drift", "drift_refused_without_mutation"),
    ("restore-failure", "failure", "restore_failed_candidate_retained"),
    ("drift", "exact", None),
    ("restore-failure", "exact", None),
    ("synthetic", "drift", None),
    ("historical", "failure", None),
    ("synthetic", "historical", None),
    ("historical", "unrelated", None),
    ("drift", "drift-overwritten", None),
    ("restore-failure", "failure-overwritten", None),
    ("synthetic", "exact-missing-hash", None),
    ("synthetic", "exact-data-changed", None),
])
def test_scenario_outcome_cannot_pass_wrong_or_overwritten_result(scenario, kind, expected):
    from types import SimpleNamespace

    baseline, candidate, drift = {"rows": "old"}, {"rows": "new"}, {"rows": "drift"}
    port = SimpleNamespace(
        baseline=baseline, candidate=candidate, drift_inventory=drift,
        restored=True, previous_data_matches=True, previous_hash="original",
        restored_hash="original", fixture=SimpleNamespace(inventory=lambda: baseline),
    )
    error = RecoveryRequired("migration rejected; previous data restored, writers remain closed")
    if kind in {"historical", "unrelated"}:
        port.restored_hash = "different"
        error = StateError("previous release recovery could not be verified" if kind == "historical"
                           else "unrelated barrier failure")
    elif kind.startswith("drift"):
        port.restored = False
        port.fixture.inventory = lambda: drift if kind == "drift" else baseline
        error = RehearsalError("candidate catalog/data drift")
    elif kind.startswith("failure"):
        port.restored = False
        port.fixture.inventory = lambda: candidate if kind == "failure" else baseline
        error = RehearsalError("fixture restore transaction rejected")
    elif kind == "exact-missing-hash":
        port.previous_hash = port.restored_hash = None
    elif kind == "exact-data-changed":
        port.fixture.inventory = lambda: candidate
    if expected is None:
        with pytest.raises(RehearsalError, match="unexpected"):
            bridge.classify_outcome(scenario, port, error)
    else:
        assert bridge.classify_outcome(scenario, port, error) == expected
