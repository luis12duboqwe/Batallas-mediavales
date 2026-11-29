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


def test_catalog_hash_normalizes_only_random_dump_guard(monkeypatch):
    port = object.__new__(commit.MultiwriterCommitPort)
    port.database = "database"
    def dump(token, definition="CREATE TABLE public.test (id integer);"):
        return ("\\restrict " + token + "\n" + definition + "\n\\unrestrict " + token + "\n").encode()
    monkeypatch.setattr(commit, "binary", lambda _: dump("a123"))
    first = port._catalog_digest()
    monkeypatch.setattr(commit, "binary", lambda _: dump("b456"))
    assert port._catalog_digest() == first
    monkeypatch.setattr(commit, "binary", lambda _: dump("b456", "CREATE TABLE public.test (id bigint);"))
    assert port._catalog_digest() != first


def test_restrict_only_writers_disables_all_policies_before_stopping(monkeypatch):
    from unittest.mock import Mock
    port = object.__new__(commit.MultiwriterCommitPort)
    writers = {x*64: {} for x in "abcd"}
    port.records = {"replicas": writers}
    port.ids = set(writers) | {x*64 for x in "ef0"}
    port.edge, port.sql, port.docker, port.admin = Mock(), Mock(), Mock(), Mock()
    for barrier in (port.edge, port.sql, port.docker):
        barrier.assert_closed = Mock()
    port._database_fenced = Mock()
    port._assert_original_replica_configs = Mock()
    port._remove_stopped_replacements = Mock()
    port.postcommit_write = port.player_worker_verified = False
    port.confirmed_player_write = None
    actions = []
    monkeypatch.setattr(commit, "run", lambda args: actions.append(args))
    port._restrict_after_failure()
    assert actions == ([["update", "--restart=no", cid] for cid in writers]
                       + [["stop", "--time", "10", cid] for cid in writers])
    port.edge.assert_closed.assert_called_once()
    port.docker.assert_closed.assert_called_once()
    assert port.sql.assert_closed.call_count == 2


@pytest.mark.parametrize("scenario", ["success", "lost-response-after-write"])
def test_reopen_restores_policies_once_and_edge_last(monkeypatch, scenario):
    from unittest.mock import Mock
    port = object.__new__(commit.MultiwriterCommitPort)
    port.scenario = scenario
    port.receipt = "/fixture/replicas.json"
    port.request = SimpleNamespace(compose_project=PROJECT)
    port.image_id = IMAGE
    port.database = "db"
    port.historical_world = 1
    port.original_db = SimpleNamespace(connection_limit=-1)
    port.records = {"replicas": {"a"*64: {"service": "backend"}, "b"*64: {"service": "worker"}}}
    port.admin = Mock()
    port.admin.sql.return_value = "Postcommit G5 confirmed"
    for name in ("_require_commit", "verify_drain", "require_publication", "_database_open",
                 "_assert_original_replica_configs", "_restore_exact_policies",
                 "_open_edge_last", "_prove_authenticated_http_and_worker",
                 "_restrict_after_failure", "_assert_confirmed_player_write", "replicas"):
        setattr(port, name, Mock())
    calls = []
    for name in ("_restore_exact_policies", "_open_edge_last", "_prove_authenticated_http_and_worker"):
        getattr(port, name).side_effect = lambda *args, name=name: calls.append(name)
    monkeypatch.setattr(commit, "verify_receipt", lambda *args: None)
    monkeypatch.setattr(commit, "run", lambda *args: "")
    monkeypatch.setattr(commit, "wait_until", lambda *args: None)
    monkeypatch.setattr(commit, "inventory", lambda *args: port.records)
    if scenario == "success":
        port.reopen_writers(object())
        port._restrict_after_failure.assert_not_called()
    else:
        with pytest.raises(commit.InjectedFailure):
            port.reopen_writers(object())
        port._restrict_after_failure.assert_called_once()
    assert calls == ["_restore_exact_policies", "_open_edge_last", "_prove_authenticated_http_and_worker"]


@pytest.mark.parametrize("rows,queue,ok", [("1","0",True),("0","0",False),("1","1",False)])
def test_confirmed_http_and_worker_evidence_is_required_after_failure(rows, queue, ok):
    from unittest.mock import Mock
    port = object.__new__(commit.MultiwriterCommitPort)
    port.confirmed_player_write = (1, 2, 3, 4, 5)
    port.player_worker_verified = True
    port.admin = Mock()
    port.admin.sql.side_effect = [rows, queue]
    if ok:
        port._assert_confirmed_player_write()
    else:
        with pytest.raises(StateError, match="confirmed HTTP or worker write"):
            port._assert_confirmed_player_write()


@pytest.mark.parametrize("running,writer,configured,runtime,ok", [
    (True,True,"10.1.2.11","10.1.2.11",True),
    (False,True,"10.1.2.11","",True),
    (False,True,"10.1.2.11","10.1.2.11",True),
    (False,False,"10.1.2.11","",False),
    (False,True,"10.1.2.99","",False),
    (True,True,"10.1.2.11","",False),
    (True,True,"10.1.2.11","10.1.2.99",False),
    (False,True,"10.1.2.11","10.1.2.99",False),
    (False,True,None,"",False),
])
def test_replica_runtime_address_and_pinned_static_identity(running, writer, configured, runtime, ok):
    row = {"Id":"id", "State":{"Running":running}}
    net = {"NetworkID":"net","IPAMConfig":{"IPv4Address":configured},"IPAddress":runtime}
    args = (row,"id",net,"net","10.1.2.11",writer)
    if ok:
        commit.assert_replica_address(*args)
    else:
        with pytest.raises(StateError, match="fixture replica address"):
            commit.assert_replica_address(*args)


def test_constructor_retains_nginx_for_authenticated_http(monkeypatch, tmp_path):
    monkeypatch.setattr(commit.Preparation, "__init__", lambda *args: None)
    req = SimpleNamespace(host_root=str(tmp_path))
    port = commit.MultiwriterCommitPort(req, "db", "nginx", set(), None, "", {}, None,
                                        "net", "image", IMAGE, {"nginx":"10.1.2.16"},
                                        "success", 1, "frontend", [])
    seen = []
    monkeypatch.setattr(commit, "run", lambda args: seen.append(args) or '{"id":1}')
    assert port._player_call("register", {}) == {"id":1}
    assert seen[0][1] == "frontend"
    assert "http://10.1.2.16" in seen[0]
