import copy
import json

import pytest

from ops.ci_g5_actual_multiwriter import assert_fenced, inventory, verify_receipt, write_receipt
from ops.g5_cutover_state import StateError


PROJECT = "ci_project"
IMAGE = "sha256:" + "f" * 64


def rows():
    return [{
        "Id": str(n) * 64,
        "Image": IMAGE,
        "Config": {"Labels": {"com.docker.compose.project": PROJECT,
                              "com.docker.compose.service": service},
                   "Env": ["FIXTURE_SECRET=not-persisted"]},
        "HostConfig": {"RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 3},
                       "NetworkMode": PROJECT},
        "State": {"Status": "running", "Running": True, "Paused": False, "Restarting": False},
    } for n, service in enumerate(("backend", "backend", "worker", "worker"), 1)]


def fenced(source):
    result = copy.deepcopy(source)
    for row in result:
        row["HostConfig"]["RestartPolicy"] = {"Name": "no", "MaximumRetryCount": 0}
        row["State"].update(Status="exited", Running=False)
    return result


def test_versioned_receipt_supports_replicas_and_is_deterministic(tmp_path):
    data = rows()
    payload = inventory(PROJECT, IMAGE, data)
    assert inventory(PROJECT, IMAGE, list(reversed(data))) == payload
    assert payload["version"] == 1
    assert len(payload["replicas"]) == 4
    path = tmp_path / "receipt"
    write_receipt(path, payload)
    assert "not-persisted" not in path.read_text()
    assert json.loads(path.read_text())["inventory"] == payload
    verify_receipt(path, payload)
    assert_fenced(payload, fenced(data))


@pytest.mark.parametrize("change", ["duplicate", "missing", "extra", "project", "image",
                                     "service", "state", "id"])
def test_capture_rejects_bad_inventory(change):
    data = rows()
    if change == "duplicate":
        data[1] = copy.deepcopy(data[0])
    elif change == "missing":
        data.pop()
    elif change == "extra":
        item = copy.deepcopy(data[0])
        item["Id"] = "9" * 64
        data.append(item)
    elif change == "project":
        data[0]["Config"]["Labels"]["com.docker.compose.project"] = "other"
    elif change == "image":
        data[0]["Image"] = "sha256:" + "a" * 64
    elif change == "service":
        data[0]["Config"]["Labels"]["com.docker.compose.service"] = "unknown"
    elif change == "state":
        data[0]["State"]["Running"] = False
    else:
        data[0]["Id"] = "1234"
    with pytest.raises(StateError):
        inventory(PROJECT, IMAGE, data)


@pytest.mark.parametrize("change", ["duplicate", "missing", "added", "replacement", "image",
                                     "config", "host", "policy", "started"])
def test_fenced_inventory_detects_replica_drift(change):
    source = rows()
    payload = inventory(PROJECT, IMAGE, source)
    data = fenced(source)
    if change == "duplicate":
        data[1] = copy.deepcopy(data[0])
    elif change == "missing":
        data.pop()
    elif change in {"added", "replacement"}:
        item = copy.deepcopy(data[0])
        item["Id"] = "9" * 64
        if change == "added":
            data.append(item)
        else:
            data[0] = item
    elif change == "image":
        data[0]["Image"] = "sha256:" + "a" * 64
    elif change == "config":
        data[0]["Config"]["Env"] = ["changed"]
    elif change == "host":
        data[0]["HostConfig"]["NetworkMode"] = "other"
    elif change == "policy":
        data[0]["HostConfig"]["RestartPolicy"]["Name"] = "always"
    else:
        data[0]["State"].update(Status="running", Running=True)
    with pytest.raises(StateError):
        assert_fenced(payload, data)


@pytest.mark.parametrize("change", ["tamper", "replace", "mode", "symlink"])
def test_receipt_rejects_file_drift(tmp_path, change):
    payload = inventory(PROJECT, IMAGE, rows())
    path = tmp_path / "receipt"
    write_receipt(path, payload)
    if change == "tamper":
        path.write_text("invalid")
    elif change == "replace":
        path.unlink()
        path.write_text("{}")
    elif change == "mode":
        path.chmod(0o644)
    else:
        path.unlink()
        path.symlink_to(tmp_path / "other")
    with pytest.raises(StateError):
        verify_receipt(path, payload)
