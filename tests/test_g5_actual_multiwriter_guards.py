from types import SimpleNamespace

import pytest

from ops import ci_g5_actual_multiwriter as lab
from ops.g5_cutover_state import StateError


@pytest.mark.parametrize("key", ["CI", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"])
def test_hosted_guard_rejects_missing_or_wrong_context(monkeypatch, key):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv(key, "false")
    with pytest.raises(StateError, match="hosted CI"):
        lab.run_case("/tmp")


def test_membership_drift_rejected_before_inspection(monkeypatch):
    port = object.__new__(lab.Preparation)
    port.request = SimpleNamespace(compose_project="ci_project")
    port.ids = {"a" * 64}
    monkeypatch.setattr(lab, "checked_ids", lambda project: {"b" * 64})
    monkeypatch.setattr(lab, "run", lambda args: pytest.fail("unexpected inspection"))
    with pytest.raises(StateError, match="membership changed"):
        port.replicas()


def test_cleanup_refuses_unknown_replacement_before_any_mutation(monkeypatch):
    monkeypatch.setattr(lab, "checked_ids", lambda project, **kwargs: {"b" * 64})
    monkeypatch.setattr(lab, "run", lambda args: pytest.fail("unexpected mutation"))
    with pytest.raises(StateError, match="cleanup project identity changed"):
        lab.cleanup("ci_project", "f" * 64, {"a" * 64})


def test_cleanup_allows_an_empty_known_network(monkeypatch):
    commands = []
    network = "f" * 64

    def fake_run(args):
        commands.append(args)
        if args[:2] == ["network", "inspect"]:
            return ('[{"Id":"' + network + '","Name":"ci_project",'
                    '"Labels":{"medievol.g5.edge-fixture":"ci_project"},"Containers":{}}]')
        return ""

    monkeypatch.setattr(lab, "run", fake_run)
    lab.cleanup("ci_project", network, set())
    assert commands[-1] == ["network", "rm", network]
