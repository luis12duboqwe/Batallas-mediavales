import hashlib
import json
from types import SimpleNamespace

import pytest

from ops import ci_g5_multiwriter_commit as commit
from ops.ci_g5_actual_multiwriter import verify_receipt, write_receipt
from ops.ci_g5_actual_reopen import OriginalContainer
from ops.g5_cutover_state import Identity, StateError


PROJECT = "ci_project"
IMAGE = "sha256:" + "b" * 64


def docker_row(identity="a"):
    return {
        "Id": identity * 64,
        "Image": IMAGE,
        "Config": {
            "Labels": {
                "com.docker.compose.project": PROJECT,
                "com.docker.compose.service": "backend",
            },
            "Env": ["FIXTURE=value"],
            "Cmd": ["python", "-m", "app"],
        },
        "HostConfig": {
            "RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 3},
            "NetworkMode": PROJECT,
        },
        "State": {
            "Status": "exited", "Running": False,
            "Paused": False, "Restarting": False,
        },
    }


def test_fixture_requires_github_hosted_runner(monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    with pytest.raises(StateError, match="GitHub hosted CI"):
        commit.require_hosted()


def test_fixture_image_cleanup_removes_only_the_exact_labelled_image(monkeypatch):
    project = "ci_project"
    image_id = "sha256:" + "d" * 64
    tag = "bm-g5-multiwriter:" + project
    removed = []
    row = {
        "Id": image_id,
        "RepoTags": [tag],
        "Config": {"Labels": {"medievol.g5.edge-fixture": project}},
    }

    monkeypatch.setattr(commit, "probe", lambda _args: (0, image_id + "\n", ""))

    def fake_run(args):
        if args[:2] == ["image", "inspect"]:
            return json.dumps([row])
        removed.append(args)
        return ""

    monkeypatch.setattr(commit, "run", fake_run)
    commit._cleanup_image(project, tag)
    assert removed == [["image", "rm", image_id]]


def test_candidate_publication_is_durable_and_bound_to_manifest(tmp_path):
    path = tmp_path / "candidate.json"
    payload = {
        "version": 1,
        "operation_id": "ci-operation",
        "candidate_sha": "b" * 40,
        "backup_sha256": "c" * 64,
        "catalog_sha256": "d" * 64,
        "image_id": IMAGE,
    }
    write_receipt(path, payload)
    verify_receipt(path, payload)

    port = object.__new__(commit.MultiwriterCommitPort)
    port.publication = path
    port.publication_written = True
    port.publication_payload = payload
    port.catalog_sha256 = payload["catalog_sha256"]
    port.image_id = IMAGE
    identity = Identity(
        "ci-operation", "a" * 40, "b" * 40, "c" * 64,
        "/tmp/cutover.dump", PROJECT, "game_ci",
    )
    port.require_publication(identity)

    changed = Identity(
        "ci-operation", "a" * 40, "e" * 40, "c" * 64,
        "/tmp/cutover.dump", PROJECT, "game_ci",
    )
    with pytest.raises(StateError, match="manifest"):
        port.require_publication(changed)


def test_candidate_publication_rejects_replacement_or_tampering(tmp_path):
    path = tmp_path / "candidate.json"
    payload = {"candidate_sha": "b" * 40, "catalog_sha256": "c" * 64}
    write_receipt(path, payload)
    port = object.__new__(commit.MultiwriterCommitPort)
    port.publication = path
    port.publication_written = True
    port.publication_payload = payload
    port.catalog_sha256 = payload["catalog_sha256"]
    port.image_id = None
    identity = SimpleNamespace(
        candidate_sha=payload["candidate_sha"],
        backup_sha256=None,
        operation_id=None,
    )

    path.write_text("{}")
    with pytest.raises(StateError):
        port.require_publication(identity)


def test_reopen_refuses_a_replaced_replica_before_any_docker_action(monkeypatch):
    original = docker_row()
    captured = OriginalContainer.capture(original, PROJECT, "backend")
    expected_id = original["Id"]
    record = {
        "service": "backend",
        "image": captured.image,
        "config_sha256": hashlib.sha256(captured.config.encode()).hexdigest(),
        "host_config_sha256": hashlib.sha256(captured.host_config.encode()).hexdigest(),
        "restart": {
            "name": captured.policy_name,
            "maximum_retry_count": captured.policy_maximum_retry_count,
        },
    }
    replacement = docker_row("c")
    port = object.__new__(commit.MultiwriterCommitPort)
    port.records = {"replicas": {expected_id: record}}
    port.ids = {expected_id}
    port.request = SimpleNamespace(compose_project=PROJECT)
    port.image_id = IMAGE
    actions = []
    monkeypatch.setattr(commit, "checked_ids", lambda *_args: {expected_id})
    monkeypatch.setattr(commit, "inspect_container", lambda _cid: replacement)
    monkeypatch.setattr(commit, "run", lambda args: actions.append(args))

    with pytest.raises(StateError, match="identity or configuration"):
        port._assert_original_replica_configs(running=False)
    assert actions == []


def test_reopen_refuses_restart_policy_drift_before_any_docker_action(monkeypatch):
    row = docker_row()
    captured = OriginalContainer.capture(row, PROJECT, "backend")
    cid = row["Id"]
    record = {
        "service": "backend",
        "image": captured.image,
        "config_sha256": hashlib.sha256(captured.config.encode()).hexdigest(),
        "host_config_sha256": hashlib.sha256(captured.host_config.encode()).hexdigest(),
        "restart": {
            "name": captured.policy_name,
            "maximum_retry_count": captured.policy_maximum_retry_count,
        },
    }
    row["HostConfig"]["RestartPolicy"] = {"Name": "always", "MaximumRetryCount": 0}
    port = object.__new__(commit.MultiwriterCommitPort)
    port.records = {"replicas": {cid: record}}
    port.ids = {cid}
    port.request = SimpleNamespace(compose_project=PROJECT)
    port.image_id = IMAGE
    actions = []
    monkeypatch.setattr(commit, "checked_ids", lambda *_args: {cid})
    monkeypatch.setattr(commit, "inspect_container", lambda _cid: row)
    monkeypatch.setattr(commit, "run", lambda args: actions.append(args))

    with pytest.raises(StateError, match="restart policy"):
        port._assert_original_replica_configs(running=False)
    assert actions == []
