from copy import deepcopy
import hashlib
import os
from pathlib import Path

import pytest

from ops import ci_g5_exact_source_recovery as recovery
from ops.g5_cutover_lifecycle import G5Lifecycle, MigrationRejected
from ops.g5_cutover_prepare import BackupReceipt, PreparationRequest
from ops.g5_cutover_state import CutoverStore, Phase, StateError


def _index_block(predicate="status = 'open'"):
    return (
        f"{recovery.INDEX}; Type: INDEX; Schema: public; Owner: postgres\n"
        "--\n\n"
        "CREATE UNIQUE INDEX uq_support_privacy_active_user_subject "
        f"ON public.support_cases USING btree (requester_id, subject) WHERE {predicate};"
    )


def _inventory(catalog=None):
    return {
        "catalog": (_index_block(), "support_cases; Type: TABLE; Schema: public; Owner: postgres")
        if catalog is None else catalog,
        "hash": "a" * 64,
        "rows": {"support_cases": '[{"id":1}]'},
        "sequences": {"support_cases_id_seq": "1:t"},
        "database": '{"owner":10,"acl":null}',
        "namespace": '{"owner":"postgres","acl":null}',
    }


def _evidence():
    return {
        "typed": '{"version":150015,"predicate":{"kind":"and"}}',
        "metadata": {"index": recovery.INDEX, "unique": True, "keys": ["requester_id", "subject"]},
        "extensions": [["plpgsql", "1.0"]],
        "dependencies": [{"dependent": recovery.INDEX, "referenced": "support_cases"}],
    }


def _accept_typed_predicate(*_args, **_kwargs):
    return True


def test_approved_ddl_matches_original_0019_migration():
    ddl = recovery.approved_index_ddl()
    assert recovery.INDEX in ddl
    assert recovery.PREDICATE in ddl
    assert ddl == (
        "CREATE UNIQUE INDEX uq_support_privacy_active_user_subject "
        "ON support_cases (requester_id, subject) WHERE "
        + recovery.PREDICATE
    )
    assert "CREATE INDEX" not in ddl
    assert "OR 1=1" not in ddl


@pytest.mark.parametrize("mutation", [
    ("PRIVACY_PREDICATE", recovery.PREDICATE.replace("'open'", "'closed'")),
    ("INDEX_NAME", "attacker_index"),
])
def test_unapproved_migration_predicate_or_index_is_rejected(tmp_path, mutation):
    text = recovery.MIGRATION.read_text(encoding="utf-8")
    name, replacement = mutation
    if name == "PRIVACY_PREDICATE":
        text = text.replace("status IN ('open',", "status IN ('closed',", 1)
    else:
        text = text.replace(f'INDEX_NAME = "{recovery.INDEX}"',
                            f'INDEX_NAME = "{replacement}"')
    path = tmp_path / "migration.py"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(StateError, match="constants changed"):
        recovery.approved_index_ddl(path)


@pytest.mark.parametrize("field", ["metadata", "extensions", "dependencies", "typed"])
def test_missing_or_changed_index_evidence_is_rejected(field):
    source = _evidence()
    restored = deepcopy(source)
    if field == "typed":
        restored[field] = '{"version":150015,"predicate":{"kind":"false"}}'
    else:
        restored[field] = None
    with pytest.raises(StateError):
        recovery.verify_index_evidence(source, restored)


def test_index_metadata_and_dependency_drift_are_rejected():
    source, restored = _evidence(), _evidence()
    restored["metadata"]["unique"] = False
    with pytest.raises(StateError, match="metadata"):
        recovery.verify_index_evidence(source, restored, checker=_accept_typed_predicate)
    restored = _evidence()
    restored["dependencies"][0]["referenced"] = "other_table"
    with pytest.raises(StateError, match="dependency"):
        recovery.verify_index_evidence(source, restored, checker=_accept_typed_predicate)


def test_typed_predicate_must_be_accepted():
    with pytest.raises(StateError, match="predicate"):
        recovery.verify_index_evidence(
            _evidence(), _evidence(), checker=lambda *_args, **_kwargs: False
        )


def test_repeated_source_predicate_uses_migration_shape_and_fixed_literals(monkeypatch):
    evidence = {
        "builtin_ok": True,
        "version": 150015,
        "encoding": "UTF8",
        "builtin_owner": ["postgres", True],
        "database_collation": [6, "c", "C", "C", None, None, None],
        "index": {
            "table_schema": "public",
            "table_name": "support_cases",
            "predicate": "same-source",
            "attributes": [],
        },
    }
    expected = tuple(
        (name, -1, tuple(recovery._datum(word) for word in words))
        for name, words in zip(("status", "subject"), recovery.LITERAL_GROUPS)
    )
    shapes = []

    def canonical(_predicate, _attributes, source_shape):
        shapes.append(source_shape)
        return expected

    monkeypatch.setattr(recovery, "_canonical", canonical)
    assert recovery.typed_compare(evidence, evidence, "migration") is True
    assert shapes == [True, True]

    changed = deepcopy(evidence)
    changed["index"]["predicate"] = "changed-literals"
    monkeypatch.setattr(
        recovery, "_canonical",
        lambda predicate, _attributes, source_shape: (
            expected if source_shape and predicate == "same-source" else ()
        ),
    )
    assert recovery.typed_compare(evidence, changed, "migration") is False


def test_pre_rebuild_allows_only_the_known_index_predicate_difference():
    source = _inventory()
    restored = _inventory()
    restored["catalog"] = (
        _index_block("status = 'open'::text"),
        "support_cases; Type: TABLE; Schema: public; Owner: postgres",
    )
    recovery.assert_pre_rebuild_catalog(
        source, restored, _evidence(), _evidence(), checker=_accept_typed_predicate
    )


@pytest.mark.parametrize("mutation", ["other_ddl", "missing_index", "row_drift", "sequence_drift"])
def test_pre_rebuild_rejects_unapproved_catalog_or_data_drift(mutation):
    source = _inventory()
    restored = deepcopy(source)
    if mutation == "other_ddl":
        restored["catalog"] += ("unexpected; Type: INDEX; Schema: public; Owner: postgres",)
    elif mutation == "missing_index":
        restored["catalog"] = restored["catalog"][1:]
    elif mutation == "row_drift":
        restored["rows"]["support_cases"] = '[{"id":2}]'
    else:
        restored["sequences"]["support_cases_id_seq"] = "2:t"
    with pytest.raises(StateError):
        recovery.assert_pre_rebuild_catalog(
            source, restored, _evidence(), _evidence(), checker=_accept_typed_predicate
        )


def test_postcommit_fingerprint_mismatch_is_not_accepted():
    source = _inventory()
    restored = deepcopy(source)
    restored["hash"] = "b" * 64
    with pytest.raises(StateError, match="post-commit exact"):
        recovery.assert_exact_post_restore(
            source, restored, _evidence(), _evidence(), checker=_accept_typed_predicate
        )


def test_archive_catalog_must_be_exact_and_complete():
    catalog = _inventory()["catalog"]
    recovery.assert_archive_catalog(catalog, catalog)
    with pytest.raises(StateError, match="archive schema"):
        recovery.assert_archive_catalog(catalog, catalog + ("ALTER TABLE unexpected;",))
    with pytest.raises(StateError, match="target index missing"):
        recovery.assert_archive_catalog(catalog[1:], catalog[1:])


def test_application_role_identity_must_remain_exact():
    recovery.assert_role_identity('{"oid":16384,"name":"game_app"}',
                                  '{"oid":16384,"name":"game_app"}')
    with pytest.raises(StateError, match="role identity"):
        recovery.assert_role_identity('{"oid":16384}', '{"oid":16385}')


@pytest.mark.parametrize("attack", ["wrong_receipt", "tampered"])
def test_pinned_archive_digest_mismatch_and_tampering_are_refused(tmp_path, attack):
    archive = tmp_path / "snapshot.dump"
    archive.write_bytes(b"PGDMPverified")
    archive.chmod(0o600)
    fd = archive.open("rb")
    expected = b"PGDMPother" if attack == "wrong_receipt" else b"PGDMPverified"
    if attack == "tampered":
        archive.write_bytes(b"PGDMPtampered")
    info = os.fstat(fd.fileno())
    stamp = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
             info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    port = type("Port", (), {
        "pin": type("Pin", (), {
            "_fd": fd.fileno(),
            "_stamp": stamp,
            "receipt": type("Receipt", (), {
                "sha256": hashlib.sha256(expected).hexdigest()
            })(),
        })(),
    })()
    try:
        with pytest.raises(StateError, match="snapshot changed"):
            recovery._read_pinned_archive(port)
    finally:
        fd.close()


def test_reconstruction_sql_is_one_exact_original_index_definition():
    ddl = recovery.approved_index_ddl()
    assert ";" not in ddl
    assert ddl.startswith(f"CREATE UNIQUE INDEX {recovery.INDEX} ")
    assert "DROP SCHEMA" not in ddl
    assert "CREATE DATABASE" not in ddl
    assert "::text" not in ddl
    rebuild = recovery._migration_rebuild_sql()
    assert rebuild.startswith("SET LOCAL search_path = public, pg_catalog;")
    assert f"DROP INDEX public.{recovery.quote(recovery.INDEX)};" in rebuild
    assert rebuild.endswith(ddl + ";")
    transaction = recovery._migration_transaction()
    assert transaction.count("BEGIN;") == transaction.count("COMMIT;") == 1


def test_runner_refuses_non_hosted_environment(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    monkeypatch.setattr(recovery, "run_case",
                        lambda *_args, **_kwargs: pytest.fail("fixture must not start"))
    assert recovery.main(["/tmp/unstarted-g5-fixture"]) == 2


def test_runner_forwards_exact_recovery_scenario(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    calls = []
    monkeypatch.setattr(recovery, "run_case",
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    assert recovery.main([str(tmp_path), "--scenario", "wrong-predicate"]) == 0
    assert calls == [((str(tmp_path),), {
        "in_flight": True,
        "source_restore": True,
        "exact_source_recovery": True,
        "exact_recovery_scenario": "wrong-predicate",
    })]


def test_live_adversaries_separate_recovery_from_expected_fail_closed_cases():
    assert recovery.RESTORED_SCENARIOS == {
        "success", "wrong-predicate", "wrong-ddl",
    }
    assert recovery.RESTORED_SCENARIOS < recovery.LIVE_SCENARIOS


@pytest.mark.parametrize("scenario", sorted(recovery.LIVE_SCENARIOS))
def test_hosted_pg15_recovery_scenarios(capsys, scenario):
    if (os.environ.get("G5_EXACT_SOURCE_RECOVERY_LIVE") != "1"
            or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("CI") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        pytest.skip("requires explicit opt-in on a GitHub-hosted Docker runner")
    workspace = Path(os.environ.get("G5_EXACT_SOURCE_RECOVERY_WORKSPACE", ""))
    assert (workspace.is_absolute() and workspace.resolve() == workspace
            and workspace.is_dir() and workspace.stat().st_uid == os.geteuid()
            and workspace.stat().st_mode & 0o777 == 0o700)
    assert recovery.main([str(workspace), "--scenario", scenario]) == 0
    output = capsys.readouterr().out
    assert '"writers_closed": true' in output
    assert '"production_authorized": false' in output
    expected = (
        "exact_source_restore_verified"
        if scenario in recovery.RESTORED_SCENARIOS
        else scenario
    )
    assert f'"outcome": "{expected}"' in output


class _LifecyclePort:
    def __init__(self, request, *, fail_restore=False, fail_reopen=False,
                 bad_postcommit=False):
        self.request = request
        self.store = CutoverStore(request.host_root)
        self.archive = Path(request.backup_root) / "source.dump"
        self.data = b"confirmed source"
        self.calls = []
        self.fail_restore = fail_restore
        self.fail_reopen = fail_reopen
        self.bad_postcommit = bad_postcommit

    def close_admission(self):
        self.calls.append("close")

    def fence_database_writes(self):
        self.calls.append("fence")

    def stop_writers(self):
        self.calls.append("stop")

    def verify_drain(self):
        return True

    def capture_snapshot(self):
        self.archive.write_bytes(self.data)
        self.archive.chmod(0o600)
        return BackupReceipt(str(self.archive), hashlib.sha256(self.data).hexdigest())

    def verify_continuity(self, _identity):
        return True

    def migrate(self, _identity):
        self.data = b"candidate remains"
        if not self.fail_reopen:
            raise MigrationRejected("known rejection")

    def verify_candidate_readonly(self, _identity):
        return True

    def publish_candidate(self, _identity):
        self.calls.append("publish")

    def restore_previous(self, _identity, _verified_fd):
        self.calls.append("restore")
        if self.fail_restore:
            raise StateError("restore transaction failed")
        self.data = b"restored mismatch" if self.bad_postcommit else b"confirmed source"

    def verify_previous_readonly(self, _identity):
        return self.data == b"confirmed source"

    def reopen_writers(self, _identity):
        self.calls.append("reopen")
        if self.fail_reopen:
            raise RuntimeError("reopen failed")


def _request(tmp_path):
    host = tmp_path / "host"
    host.mkdir(mode=0o700)
    (host / ".ops-state").mkdir(mode=0o700)
    backup = tmp_path / "backup"
    backup.mkdir(mode=0o700)
    return PreparationRequest(str(host), str(backup), "ci-exact-recovery",
                              "a" * 40, "b" * 40, "ci_exact", "game_ci")


def test_failed_restore_transaction_retains_candidate_and_stays_closed(tmp_path):
    port = _LifecyclePort(_request(tmp_path), fail_restore=True)
    with pytest.raises(StateError, match="restore transaction failed"):
        G5Lifecycle().execute(port.request, port)
    assert port.data == b"candidate remains"
    assert port.store.show().phase is Phase.RECOVERY_REQUIRED
    assert "reopen" not in port.calls


def test_postcommit_fingerprint_mismatch_stays_closed_without_retry(tmp_path):
    port = _LifecyclePort(_request(tmp_path), bad_postcommit=True)
    with pytest.raises(StateError, match="recovery could not be verified"):
        G5Lifecycle().execute(port.request, port)
    assert port.data == b"restored mismatch"
    assert port.calls.count("restore") == 1
    assert port.store.show().phase is Phase.RECOVERY_REQUIRED
    assert "reopen" not in port.calls


def test_no_automatic_restore_after_committed_writers_allowed(tmp_path):
    port = _LifecyclePort(_request(tmp_path), fail_reopen=True)
    with pytest.raises(RuntimeError, match="reopen failed"):
        G5Lifecycle().execute(port.request, port)
    assert port.store.show().phase is Phase.COMMITTED_WRITERS_ALLOWED
    assert "restore" not in port.calls
    assert port.data == b"candidate remains"


def test_witness_database_metadata_targets_actual_witness():
    seen = []
    def scalar(sql, db):
        seen.append((sql, db))
        return "metadata"
    assert recovery.ExactSourceRecoveryPort._database_metadata(scalar, recovery.WITNESS_DB) == "metadata"
    assert "datname='g5_full_schema'" in seen[0][0]
    assert seen[0][1] == "postgres"


@pytest.mark.parametrize("code,stdout,stderr,classified", [
    (3,b"G5_RECONSTRUCTION_REACHED_INJECTION\n",b"ERROR:  22012: division by zero\n",True),
    (1,b"",b"ERROR:  22012: division by zero\n",False),
    (3,b"",b"ERROR:  22012: division by zero\n",False),
    (3,b"G5_RECONSTRUCTION_REACHED_INJECTION\n",b"ERROR:  42P01: missing table\n",False),
])
def test_restore_failure_requires_exact_injection(monkeypatch, code, stdout, stderr, classified):
    from types import SimpleNamespace
    monkeypatch.setattr(recovery.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr))
    payload = b"BEGIN;\n\\echo G5_RECONSTRUCTION_REACHED_INJECTION\nSELECT 1/0;\n"
    with pytest.raises(recovery.InjectedRestoreFailure if classified else StateError) as error:
        recovery.execute_restore_transaction("fixture", payload, inject_failure=True)
    assert isinstance(error.value, recovery.InjectedRestoreFailure) == classified


def test_post_rebuild_requires_exact_catalog_and_migration_typed_shape():
    before, after = _evidence(), _evidence()
    after["typed"] = "same validated migration predicate with different parser locations"
    seen = []
    def checker(left, right, form):
        seen.append((left, right, form))
        return form == "migration"
    recovery.assert_exact_post_restore(_inventory(), _inventory(), before, after,
                                       checker=checker, source_shape=True)
    assert seen == [(before["typed"], after["typed"], "migration")]
    with pytest.raises(StateError, match="original migration shape"):
        recovery.assert_exact_post_restore(_inventory(), _inventory(), before, after,
                                           checker=checker, source_shape=False)
    with pytest.raises(StateError, match="predicate"):
        recovery.assert_exact_post_restore(_inventory(), _inventory(), before, after,
                                           checker=lambda *args: False, source_shape=True)
    changed = _inventory()
    changed["hash"] = "b"*64
    with pytest.raises(StateError, match="post-commit exact"):
        recovery.assert_exact_post_restore(_inventory(), changed, before, after,
                                           checker=checker, source_shape=True)


def test_fd_mismatch_reaches_identity_gate_not_unsafe_descriptor(tmp_path):
    from ops.ci_g5_multiwriter_lifecycle import PinnedBackup
    host = tmp_path / "host"
    backup = tmp_path / "backups"
    host.mkdir(mode=0o700)
    backup.mkdir(mode=0o700)
    archive = backup / "source.dump"
    archive.write_bytes(b"PGDMPsource")
    archive.chmod(0o600)
    wrong = backup / "wrong.dump"
    wrong.write_bytes(b"PGDMPwrong-descriptor")
    wrong.chmod(0o600)
    request = PreparationRequest(str(host), str(backup), "fixture-op",
                                 "a"*40, "b"*40, "fixture", "game_migration_ci")
    receipt = BackupReceipt(str(archive), hashlib.sha256(archive.read_bytes()).hexdigest())
    from ops.g5_cutover_state import Identity
    identity = Identity(operation_id=request.operation_id, previous_sha=request.previous_sha,
                        candidate_sha=request.candidate_sha, backup_sha256=receipt.sha256,
                        backup_path=receipt.path, compose_project=request.compose_project,
                        postgres_db=request.postgres_db)
    with archive.open("rb") as original, wrong.open("rb") as other:
        with PinnedBackup(request, receipt, original.fileno()) as pin:
            pin.verify(identity, original.fileno())
            with pytest.raises(StateError, match="backup descriptor identity changed"):
                pin.verify(identity, other.fileno())

def test_scheduled_autovacuum_disabled_only_in_source_restore_lab():
    from ops.ci_g5_actual_multiwriter import _fixture_database_args
    normal = _fixture_database_args(source_restore=False)
    isolated = _fixture_database_args(source_restore=True)
    assert normal[-1] == "postgres:15-alpine"
    assert isolated == normal + ["-c", "autovacuum=off"]


@pytest.mark.parametrize("observed", ["on", "", "unknown"])
def test_source_restore_lab_refuses_unverified_autovacuum_setting(observed):
    from types import SimpleNamespace
    from ops.ci_g5_actual_multiwriter import _verify_fixture_autovacuum
    admin = SimpleNamespace(sql=lambda query: observed)
    with pytest.raises(StateError, match="autovacuum setting not applied"):
        _verify_fixture_autovacuum(admin, source_restore=True)


def test_source_restore_lab_requires_off_but_normal_fixture_unchanged():
    from types import SimpleNamespace
    from ops.ci_g5_actual_multiwriter import _verify_fixture_autovacuum
    queries = []
    def sql(query):
        queries.append(query)
        return "off"
    admin = SimpleNamespace(sql=sql)
    _verify_fixture_autovacuum(admin, source_restore=False)
    assert queries == []
    _verify_fixture_autovacuum(admin, source_restore=True)
    assert queries == ["SHOW autovacuum;"]
