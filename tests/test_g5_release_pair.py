import io
import json
import os
from pathlib import Path
import sys
import tarfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops.ci_g5_release_pair import (
    _extract_archive,
    _image_identity,
    _pair_verify,
    _pair_write,
    _validate_inventory,
    PREVIOUS_SHA,
    release_pair,
    require_committed,
    run_case,
)
from ops.g5_cutover_state import Phase, StateError


PREVIOUS_IMAGE = "sha256:" + "a" * 64
CANDIDATE_IMAGE = "sha256:" + "b" * 64
PREVIOUS_ARCHIVE = "c" * 64
CANDIDATE_ARCHIVE = "d" * 64
PREVIOUS_SOURCE = PREVIOUS_SHA
CANDIDATE_SOURCE = "e" * 40
RUNTIME = "f" * 64


def _row(number, service, *, project="pair-ci", image=PREVIOUS_IMAGE,
         running=True, paused=False):
    return {
        "Id": f"{number:064x}",
        "Image": image,
        "Config": {"Labels": {
            "com.docker.compose.project": project,
            "com.docker.compose.service": service,
        }},
        "HostConfig": {"RestartPolicy": {"Name": "no", "MaximumRetryCount": 0}},
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "Paused": paused,
            "Restarting": False,
        },
    }


def _four(project="pair-ci", image=PREVIOUS_IMAGE, running=True):
    return [
        _row(1, "backend", project=project, image=image, running=running),
        _row(2, "backend", project=project, image=image, running=running),
        _row(3, "worker", project=project, image=image, running=running),
        _row(4, "worker", project=project, image=image, running=running),
    ]


def test_release_pair_requires_distinct_exact_git_archive_and_image_identities():
    assert release_pair(
        PREVIOUS_SOURCE, CANDIDATE_SOURCE, PREVIOUS_ARCHIVE, CANDIDATE_ARCHIVE,
        PREVIOUS_IMAGE, CANDIDATE_IMAGE,
    ) == (PREVIOUS_SOURCE, CANDIDATE_SOURCE)
    for args in (
        (PREVIOUS_SOURCE, PREVIOUS_SOURCE, PREVIOUS_ARCHIVE, CANDIDATE_ARCHIVE,
         PREVIOUS_IMAGE, CANDIDATE_IMAGE),
        (PREVIOUS_SOURCE, CANDIDATE_SOURCE, PREVIOUS_ARCHIVE, PREVIOUS_ARCHIVE,
         PREVIOUS_IMAGE, CANDIDATE_IMAGE),
        (PREVIOUS_SOURCE, CANDIDATE_SOURCE, PREVIOUS_ARCHIVE, CANDIDATE_ARCHIVE,
         PREVIOUS_IMAGE, PREVIOUS_IMAGE),
        ("previous:latest", CANDIDATE_SOURCE, PREVIOUS_ARCHIVE, CANDIDATE_ARCHIVE,
         PREVIOUS_IMAGE, CANDIDATE_IMAGE),
        (PREVIOUS_SOURCE, CANDIDATE_SOURCE, PREVIOUS_ARCHIVE, CANDIDATE_ARCHIVE,
         "candidate:latest", CANDIDATE_IMAGE),
    ):
        with pytest.raises(StateError):
            release_pair(*args)


def test_2_plus_2_inventory_requires_exact_service_project_image_and_unique_ids():
    recorded = _validate_inventory("pair-ci", PREVIOUS_IMAGE, _four(), running=True)
    assert len(recorded["replicas"]) == 4
    with pytest.raises(StateError, match="exactly two"):
        _validate_inventory("pair-ci", PREVIOUS_IMAGE, _four()[:-1], running=True)
    for altered in (
        _four() + [_row(5, "backend")],
        [_four()[0], _four()[0], *_four()[2:]],
        [_four()[0], _row(2, "backend", image=CANDIDATE_IMAGE), *_four()[2:]],
        [_four()[0], _row(2, "backend", project="other"), *_four()[1:]],
        [_four()[0], _row(2, "backend", paused=True), *_four()[1:]],
    ):
        with pytest.raises(StateError):
            _validate_inventory("pair-ci", PREVIOUS_IMAGE, altered, running=True)


def test_candidate_inventory_is_staged_stopped_and_rejects_mixed_replica_state():
    project = "pair-ci-candidate"
    payload = _validate_inventory(
        project, CANDIDATE_IMAGE, _four(project, CANDIDATE_IMAGE, running=False),
        running=False,
    )
    assert len(payload["replicas"]) == 4
    mixed = _four(project, CANDIDATE_IMAGE, running=False)
    mixed[-1] = _row(4, "worker", project=project, image=CANDIDATE_IMAGE, running=True)
    with pytest.raises(StateError, match="state mismatch"):
        _validate_inventory(project, CANDIDATE_IMAGE, mixed, running=False)


def test_image_provenance_requires_exact_revision_archive_and_runtime_hash():
    row = {
        "Id": CANDIDATE_IMAGE,
        "Config": {"Labels": {
            "org.opencontainers.image.revision": CANDIDATE_SOURCE,
            "medievol.g5.source-sha": CANDIDATE_SOURCE,
            "medievol.g5.archive-sha256": CANDIDATE_ARCHIVE,
            "medievol.g5.runtime-config-sha256": RUNTIME,
            "medievol.g5.scope": "github-ci-disposable",
        }},
    }
    assert _image_identity(row, CANDIDATE_SOURCE, CANDIDATE_ARCHIVE, RUNTIME) == CANDIDATE_IMAGE
    for label, value in (
        ("org.opencontainers.image.revision", PREVIOUS_SOURCE),
        ("medievol.g5.archive-sha256", PREVIOUS_ARCHIVE),
        ("medievol.g5.runtime-config-sha256", "0" * 64),
        ("medievol.g5.scope", "production"),
    ):
        changed = json.loads(json.dumps(row))
        changed["Config"]["Labels"][label] = value
        with pytest.raises(StateError):
            _image_identity(changed, CANDIDATE_SOURCE, CANDIDATE_ARCHIVE, RUNTIME)
    with pytest.raises(StateError):
        _image_identity({"Id": "candidate:latest", "Config": row["Config"]},
                        CANDIDATE_SOURCE, CANDIDATE_ARCHIVE, RUNTIME)


@pytest.mark.parametrize(
    "phase",
    [None, Phase.PREPARED, Phase.MIGRATING, Phase.VERIFIED_READONLY, Phase.RECOVERY_REQUIRED],
)
def test_candidate_activation_is_rejected_before_committed(phase):
    with pytest.raises(StateError, match="COMMITTED"):
        require_committed(phase)


def test_candidate_activation_accepts_only_committed_phase():
    assert require_committed(Phase.COMMITTED_WRITERS_ALLOWED) is None


def test_release_pair_receipt_is_durable_canonical_and_detects_tampering(tmp_path):
    path = tmp_path / "pair.json"
    payload = {"candidate": CANDIDATE_IMAGE, "replicas": ["a" * 64, "b" * 64]}
    _pair_write(path, payload)
    assert path.stat().st_mode & 0o777 == 0o600
    _pair_verify(path, payload)
    path.write_text(path.read_text().replace(CANDIDATE_IMAGE, PREVIOUS_IMAGE))
    with pytest.raises(StateError):
        _pair_verify(path, payload)


def test_git_archive_extraction_rejects_parent_traversal(tmp_path):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as bundle:
        member = tarfile.TarInfo("../outside")
        member.size = 1
        bundle.addfile(member, io.BytesIO(b"x"))
    target = tmp_path / "source"
    with pytest.raises(StateError, match="unsafe"):
        _extract_archive(archive.getvalue(), target)
    assert not (tmp_path / "outside").exists()


_HOSTED_FIXTURE = (
    os.environ.get("CI") == "true"
    and os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    and bool(os.environ.get("G5_RELEASE_PAIR_WORKSPACE"))
)


@pytest.mark.skipif(not _HOSTED_FIXTURE, reason="requires an explicitly provisioned hosted Docker fixture")
def test_hosted_release_pair_success():
    run_case("success", os.environ["G5_RELEASE_PAIR_WORKSPACE"])


@pytest.mark.skipif(not _HOSTED_FIXTURE, reason="requires an explicitly provisioned hosted Docker fixture")
def test_hosted_release_pair_postcommit_failure_recloses_writers():
    run_case("replace", os.environ["G5_RELEASE_PAIR_WORKSPACE"])


def test_secondary_backend_is_container_identity_not_service_name():
    from ops.ci_g5_release_pair import _secondary_backend_id
    primary, secondary, worker = "a"*64, "b"*64, "c"*64
    assert _secondary_backend_id({primary:"backend", secondary:"backend", worker:"worker"}, primary) == secondary
    with pytest.raises(StateError, match="ambiguous"):
        _secondary_backend_id({primary:"backend", worker:"worker"}, primary)


@pytest.mark.parametrize("persisted", [True, False])
def test_reclosure_rechecks_confirmed_writes(persisted):
    from ops.ci_g5_release_pair import _require_retained_writes
    calls = []
    def probe():
        calls.append(True)
        return persisted
    if persisted:
        assert _require_retained_writes(True, probe) is True
    else:
        with pytest.raises(StateError, match="lost during reclosure"):
            _require_retained_writes(True, probe)
    assert calls == [True]


def test_archive_builder_extracts_into_new_private_child_before_docker(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from ops import ci_g5_release_pair as pair
    dockerfile = b"FROM python:3.11-slim\n"
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as bundle:
        member = tarfile.TarInfo("batalla_medieval_backend/Dockerfile")
        member.size = len(dockerfile)
        bundle.addfile(member, io.BytesIO(dockerfile))
    monkeypatch.setattr(pair, "_git",
                        lambda repo, verb, *args, **kwargs: archive.getvalue() if verb == "archive" else dockerfile)
    seen = []
    def docker(command, **kwargs):
        context = Path(command[-1])
        assert context.parent.name == "source"
        assert context.parent.stat().st_mode & 0o777 == 0o700
        assert context.joinpath("Dockerfile").read_bytes() == b"FROM python@sha256:" + b"a"*64 + b"\n"
        seen.append(context)
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(pair.subprocess, "run", docker)
    with pytest.raises(StateError, match="immutable archive image build failed"):
        pair._build_archive_image(None, PREVIOUS_SOURCE, "fixture", None, "python@sha256:"+"a"*64)
    assert len(seen) == 1 and not seen[0].exists()


def test_direct_secondary_backend_uses_port_and_native_routes(monkeypatch):
    from ops import ci_g5_release_pair as pair
    seen = []
    monkeypatch.setattr(pair.transition, "run", lambda args: seen.append(args) or '{"access_token":"fixture"}')
    assert pair._direct_backend_call(PREVIOUS_IMAGE, "fixture", "10.1.2.3",
                                     "login", {"username":"fixture"})["access_token"] == "fixture"
    args = seen[0]
    assert "http://10.1.2.3:8000" in args
    script = args[args.index("-c")+1]
    assert '"/auth/token"' in script and '"/api/auth/token"' not in script
    with pytest.raises(StateError, match="invalid direct"):
        pair._direct_backend_call(PREVIOUS_IMAGE, "fixture", "untrusted", "login", {})


@pytest.mark.parametrize("verified,worker,expected", [
    ("1","1",True), ("0","1",False), ("1","0",False),
])
def test_committed_pair_proves_exact_secondary_user_and_worker_queue(verified, worker, expected):
    from types import SimpleNamespace
    from ops import ci_g5_release_pair as pair
    seen = []
    results = iter([verified,worker])
    def sql(statement, database):
        seen.append(statement)
        return next(results)
    port = object.__new__(pair.PairTransitionPort)
    port.candidate_secondary_user = "g5_fixture"
    port.player_worker_verified = True
    port._candidate_queue = (12,3)
    port.user_id, port.world_id = 5,7
    port.admin = SimpleNamespace(sql=sql)
    assert port._candidate_writes_persisted() is expected
    assert "u.is_verified" in seen[0] and "c.world_id=7" in seen[0]
    if verified == "1":
        assert "building_queue WHERE id=12" in seen[1] and "b.level=3" in seen[1]


def test_replica_drift_reports_only_fixed_field_names():
    from ops.ci_g5_actual_reopen import OriginalContainer
    from ops.ci_g5_release_pair import _replica_drift
    row = _row(1, "backend")
    original = OriginalContainer.capture(row, "pair-ci", "backend")
    changed = json.loads(json.dumps(row))
    changed["Config"]["Env"] = ["SENSITIVE=must-not-appear"]
    changed["Config"]["untrusted-field-name"] = "hidden"
    changed["HostConfig"]["NetworkMode"] = "other"
    actual = OriginalContainer.capture(changed, "pair-ci", "backend")
    assert _replica_drift(original, original) == []
    assert _replica_drift(original, actual) == [
        "config.Env", "config.other", "host_config.NetworkMode"
    ]


@pytest.mark.parametrize("value", [None, True, 0, "false"])
def test_candidate_oom_policy_requires_explicit_false(value):
    from ops.ci_g5_release_pair import _require_explicit_oom_policy
    with pytest.raises(StateError, match="OOM policy"):
        _require_explicit_oom_policy({"HostConfig":{"OomKillDisable": value}})
    with pytest.raises(StateError, match="OOM policy"):
        _require_explicit_oom_policy({"HostConfig":{}})
    _require_explicit_oom_policy({"HostConfig":{"OomKillDisable":False}})


def test_secondary_creation_pins_explicit_oom_policy(monkeypatch):
    from ops import ci_g5_release_pair as pair
    calls = []
    monkeypatch.setattr(pair.transition, "run", lambda command: calls.append(command) or "a"*64)
    assert pair._pair_container("owner","candidate","network","worker",CANDIDATE_IMAGE,
                                "secondary","10.1.1.2") == "a"*64
    assert "--oom-kill-disable=false" in calls[0]
    assert "--restart=no" in calls[0]

@pytest.mark.parametrize("host,expected", [
    ({"OomKillDisable": False}, "false"),
    ({"OomKillDisable": True}, "true"),
    ({"OomKillDisable": None}, "null"),
    ({}, "absent"),
    ({"OomKillDisable": 0}, "invalid-type"),
    ({"OomKillDisable": "sensitive-value"}, "invalid-type"),
    (None, "invalid-host-config"),
])
def test_oom_policy_diagnostic_classifies_without_exposing_raw_values(host, expected):
    from ops.ci_g5_release_pair import _oom_policy_state, _require_explicit_oom_policy
    assert _oom_policy_state(host) == expected
    if expected == "false":
        _require_explicit_oom_policy({"HostConfig": host})
    else:
        with pytest.raises(StateError, match=expected) as exc:
            _require_explicit_oom_policy({"HostConfig": host})
        assert "sensitive-value" not in str(exc.value)


def test_oom_policy_transition_reports_only_safe_fields(capsys):
    from types import SimpleNamespace
    from ops.ci_g5_release_pair import _log_candidate_oom_transition
    originals = {
        "private-id": SimpleNamespace(
            service="backend", host_config='{"OomKillDisable":false,"Env":"secret"}'
        ),
    }
    rows = {"private-id": {"HostConfig": {"OomKillDisable": None, "Env": "secret"}}}
    _log_candidate_oom_transition(originals, rows, "2")
    output = capsys.readouterr().err
    assert output == "candidate OOM policy service=backend cgroup_version=2 before=false after=null\n"
    _log_candidate_oom_transition(originals, rows, "untrusted-mode")
    output = capsys.readouterr().err
    assert "cgroup_version=unknown" in output
    assert "untrusted-mode" not in output

@pytest.mark.parametrize("mode,status,expected", [
    ("1", "created", False), ("1", "running", False),
    ("1", "exited", False), ("2", "created", False),
    ("2", "running", None), ("2", "exited", None),
])
def test_candidate_oom_projection_is_platform_and_state_specific(mode, status, expected):
    from ops.ci_g5_actual_reopen import OriginalContainer
    from ops.ci_g5_release_pair import _expected_candidate_original
    row = _row(1, "backend")
    row["HostConfig"]["OomKillDisable"] = False
    row["HostConfig"]["Memory"] = 12345
    original = OriginalContainer.capture(row, "pair-ci", "backend")
    result = _expected_candidate_original(original, status, mode)
    assert json.loads(result.host_config) == {"OomKillDisable": expected, "Memory": 12345}
    assert json.loads(original.host_config)["OomKillDisable"] is False
    assert result.identity == original.identity and result.config == original.config


@pytest.mark.parametrize("mode,status", [("unknown", "running"), ("2", "paused")])
def test_unknown_platform_or_state_rejected(mode, status):
    from ops.ci_g5_actual_reopen import OriginalContainer
    from ops.ci_g5_release_pair import _expected_candidate_original
    row = _row(1, "backend")
    row["HostConfig"]["OomKillDisable"] = False
    with pytest.raises(StateError):
        _expected_candidate_original(OriginalContainer.capture(row, "pair-ci", "backend"),
                                     status, mode)


@pytest.mark.parametrize("status,mode,observed,accepted", [
    ("created", "2", False, True), ("created", "2", None, False),
    ("running", "2", None, True), ("running", "2", False, False),
    ("exited", "2", None, True), ("exited", "2", True, False),
    ("running", "1", False, True), ("running", "1", None, False),
    ("running", "2", "absent", False), ("running", "2", 0, False),
])
def test_raw_candidate_inventory_rejects_other_oom_transitions(status, mode, observed, accepted):
    from ops.ci_g5_actual_reopen import OriginalContainer
    from ops.ci_g5_release_pair import _expected_candidate_inventory
    rows = _four(running=False)
    for row in rows:
        row["State"]["Status"] = "created"
        row["HostConfig"]["OomKillDisable"] = False
        row["HostConfig"]["Memory"] = 12345
    staged = _validate_inventory("pair-ci", PREVIOUS_IMAGE, rows, running=False)
    originals = {row["Id"]: OriginalContainer.capture(
        row, "pair-ci", row["Config"]["Labels"]["com.docker.compose.service"]
    ) for row in rows}
    for row in rows:
        row["State"].update(Status=status, Running=status == "running")
        row["HostConfig"]["OomKillDisable"] = observed
        if observed == "absent":
            del row["HostConfig"]["OomKillDisable"]
    raw = _validate_inventory("pair-ci", PREVIOUS_IMAGE, rows, running=status == "running")
    projected = _expected_candidate_inventory(staged, originals, rows, mode)
    assert (raw == projected) is accepted
    if accepted:
        rows[0]["HostConfig"]["Memory"] = 0
        assert _validate_inventory("pair-ci", PREVIOUS_IMAGE, rows,
                                   running=status == "running") != projected
        rows[0]["HostConfig"]["Memory"] = 12345
        rows[0]["Config"]["Env"] = ["UNEXPECTED=1"]
        assert _validate_inventory("pair-ci", PREVIOUS_IMAGE, rows,
                                   running=status == "running") != projected
    assert all(json.loads(item.host_config)["OomKillDisable"] is False
               for item in originals.values())
