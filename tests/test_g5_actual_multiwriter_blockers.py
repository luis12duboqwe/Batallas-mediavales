"""Reproduce the limits of reusing the single-writer reopen fixture."""

import pytest

from ops.ci_g5_actual_reopen import (
    ActualReopenPort,
    OriginalContainer,
    OriginalDatabase,
    write_original_receipt,
)
from ops.g5_cutover_state import StateError


def original(service, identity):
    row = {
        "Id": identity * 64,
        "Image": "sha256:" + "f" * 64,
        "Config": {"Labels": {
            "com.docker.compose.project": "ci_project",
            "com.docker.compose.service": service,
        }},
        "HostConfig": {"RestartPolicy": {"Name": "no", "MaximumRetryCount": 0}},
    }
    return OriginalContainer.capture(row, "ci_project", service)


@pytest.mark.parametrize("service", ["backend", "worker"])
def test_reopen_receipt_rejects_distinct_replicas_before_creating_receipt(tmp_path, service):
    database = OriginalDatabase("game_ci", 100, "game_app", 101, "postgres",
                                102, 12, True, 150009)
    replicas = [original(service, "a"), original(service, "b")]
    receipt = tmp_path / "original.json"

    with pytest.raises(StateError, match="duplicate original fixture inventory"):
        write_original_receipt(receipt, database, replicas)

    assert not receipt.exists()


def test_actual_reopen_adapter_cannot_restore_previous_snapshot():
    port = object.__new__(ActualReopenPort)

    with pytest.raises(StateError, match="does not classify migration rejection"):
        port.restore_previous(None, -1)

    assert port.verify_previous_readonly(None) is False
