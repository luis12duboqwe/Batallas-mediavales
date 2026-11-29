"""Disposable GitHub-hosted CI rehearsal of committed 2+2 writer reopening.

This is not a deployment adapter, crash recovery mechanism, or proof against
an administrator outside the isolated fixture.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from dataclasses import asdict
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from uuid import uuid4

from ops.ci_g5_actual_migration import (
    ADMIN, ADMIN_PASSWORD, APP, APP_PASSWORD, CANDIDATE, DATABASE, PREVIOUS,
    Admin, app_command, grant_fixture_schema,
)
from ops.ci_g5_actual_multiwriter import (
    Preparation, ROOT, SOCKET_CLIENT, build_image, checked_ids, checkout_sha,
    inventory, require_hosted, verify_receipt, write_receipt,
)
from ops.ci_g5_actual_reopen import (
    PLAYER_CLIENT, OriginalContainer, inspect_container,
    require_committed_receipt_locked,
)
from ops.ci_g5_edge_admission import (
    cleanup_fixture, docker_command, docker_env, expect_line, probe, run,
)
from ops.ci_g5_integrated_runtime import binary, ready_db, wait_until
from ops.g5_adoption_observer import _schema_fingerprint
from ops.g5_cutover_lifecycle import G5Lifecycle
from ops.g5_cutover_prepare import PreparationRequest
from ops.g5_cutover_state import CutoverStore, Phase, StateError


PREVIOUS_SHA = "eafc5bbd5fdc9caad698db48cbb8ad80df942f0e"
DATABASE_IDENTITY_QUERY = (
    "SELECT d.oid,a.oid,m.oid,d.datconnlimit,a.rolcanlogin,"
    "current_setting('server_version_num') FROM pg_database d "
    "CROSS JOIN pg_roles a CROSS JOIN pg_roles m "
    f"WHERE d.datname='{DATABASE}' AND a.rolname='{APP}' AND m.rolname='{ADMIN}';"
)


def assert_replica_address(row, cid, network, network_id, address, writer):
    """Static address remains pinned when Docker detaches a stopped endpoint."""
    state = row.get("State", {})
    running = state.get("Running")
    if (row.get("Id") != cid or not isinstance(network, dict)
            or network.get("NetworkID") != network_id or type(running) is not bool
            or not isinstance(network.get("IPAMConfig"), dict)
            or network["IPAMConfig"].get("IPv4Address") != address
            or (running and network.get("IPAddress") != address)
            or (not running and (not writer or network.get("IPAddress") not in ("", address)))):
        raise StateError("fixture replica address or identity changed")


class InjectedFailure(StateError):
    pass


class MultiwriterCommitPort(Preparation):
    """G5 lifecycle adapter over the existing exact 2+2 preparation receipt."""

    def __init__(
        self, request, database, nginx, ids, admin, receipt, records, client,
        network, image, image_id, addresses, scenario, historical_world, frontend,
        app_env,
    ):
        super().__init__(request, database, nginx, ids, admin, receipt, records,
                         client, network)
        self.image = image
        self.image_id = image_id
        self.addresses = addresses
        self.nginx = nginx
        self.scenario = scenario
        self.historical_world = historical_world
        self.frontend = frontend
        self.app_env = app_env
        self.store = CutoverStore(request.host_root)
        self.publication = Path(request.host_root) / ".ops-state" / "candidate.json"
        self.publication_payload = None
        self.publication_written = False
        self.catalog_sha256 = None
        self.maintenance_verified = False
        self.postcommit_write = False
        self.player_worker_verified = False
        self.confirmed_player_write = None
        self.fault_observed = None

    def capture_snapshot(self):
        receipt = super().capture_snapshot()
        payload = Path(receipt.path).read_bytes()
        if hashlib.sha256(payload).hexdigest() != receipt.sha256:
            raise StateError("original snapshot checksum changed")
        binary(["exec", "-i", self.database, "pg_restore", "--list"], input=payload)
        return receipt

    def replicas(self):
        rows = super().replicas()
        for cid in self.ids:
            row = inspect_container(cid)
            network = row.get("NetworkSettings", {}).get("Networks", {}).get(
                self.request.compose_project
            )
            assert_replica_address(row, cid, network, self.network,
                                   self.addresses[cid], cid in self.records["replicas"])
        return rows

    def _identity(self, identity):
        if (identity.compose_project != self.request.compose_project
                or identity.postgres_db != DATABASE
                or identity.previous_sha != PREVIOUS_SHA
                or identity.candidate_sha != checkout_sha()):
            raise StateError("fixture release identity changed")

    def _database_fenced(self):
        db = self.original_db
        actual = self.admin.sql(DATABASE_IDENTITY_QUERY)
        expected = (
            f"{db.database_oid}|{db.app_role_oid}|{db.maintenance_role_oid}|0|f|"
            f"{db.server_version_num}"
        )
        if actual != expected:
            raise StateError("PostgreSQL fenced identity changed")

    def _database_open(self):
        db = self.original_db
        actual = self.admin.sql(DATABASE_IDENTITY_QUERY)
        expected = (
            f"{db.database_oid}|{db.app_role_oid}|{db.maintenance_role_oid}|"
            f"{db.connection_limit}|t|{db.server_version_num}"
        )
        if actual != expected:
            raise StateError("PostgreSQL reopened identity changed")

    def verify_continuity(self, identity):
        self._identity(identity)
        verify_receipt(self.receipt, self.records)
        self.verify_drain()
        self._database_fenced()
        return True

    def migrate(self, identity):
        self._identity(identity)
        database_ip = self.addresses[self.database]
        url = f"postgresql+psycopg://{ADMIN}:{ADMIN_PASSWORD}@{database_ip}:5432/{DATABASE}"
        for command in (
            ["alembic", "-c", "/app/alembic.ini", "upgrade", "head"],
            ["python", "-m", "app.seed"],
            ["python", "-m", "app.seed"],
        ):
            run([
                "run", "--rm", "--network", self.network, "--label",
                "medievol.g5.edge-fixture=" + self.request.compose_project,
                "-e", "APP_ENV=test", "-e", "DATABASE_URL=" + url,
                self.image, *command,
            ])
        grant_fixture_schema(self.admin)
        if self.admin.sql(
            "SELECT version_num FROM alembic_version;", DATABASE
        ) != CANDIDATE:
            raise StateError("actual Alembic candidate version was not established")
        if self.scenario == "precommit":
            self.maintenance_verified = True
            self.fault_observed = "precommit"
            raise InjectedFailure("injected precommit failure after maintenance")
        self.maintenance_verified = True

    def _catalog_digest(self):
        catalog = binary([
            "exec", self.database, "pg_dump", "-U", ADMIN, "-d", DATABASE,
            "--schema-only", "--no-owner", "--no-privileges",
        ])
        if not catalog or b"CREATE TABLE" not in catalog:
            raise StateError("candidate PostgreSQL catalog unavailable")
        return _schema_fingerprint(catalog.decode('utf-8'))

    def verify_candidate_readonly(self, identity):
        self._identity(identity)
        if not self.maintenance_verified:
            raise StateError("synthetic maintenance did not complete successfully")
        if self.admin.sql(
            "SELECT version_num FROM alembic_version;", DATABASE
        ) != CANDIDATE:
            return False
        previous = self.admin.sql(
            f"SELECT id || '|' || name FROM worlds WHERE id={self.historical_world};",
            DATABASE,
        )
        if previous != f"{self.historical_world}|Historical G5 multiwriter":
            raise StateError("pre-cutover fixture data changed")
        if self.admin.sql("SELECT count(*) FROM cities;", DATABASE) == "0":
            raise StateError("candidate seed data is missing")
        self.catalog_sha256 = self._catalog_digest()
        return True

    def publish_candidate(self, identity):
        self._identity(identity)
        verify_receipt(self.receipt, self.records)
        if (not self.maintenance_verified or not self.catalog_sha256
                or self.admin.sql(
                    "SELECT version_num FROM alembic_version;", DATABASE
                ) != CANDIDATE):
            raise StateError("candidate is not ready for durable publication")
        self.publication_payload = {
            "version": 1,
            "operation_id": identity.operation_id,
            "previous_sha": identity.previous_sha,
            "candidate_sha": identity.candidate_sha,
            "backup_sha256": identity.backup_sha256,
            "compose_project": identity.compose_project,
            "postgres_db": identity.postgres_db,
            "candidate_version": CANDIDATE,
            "catalog_sha256": self.catalog_sha256,
            "image_id": self.image_id,
            "database_identity": asdict(self.original_db),
            "replica_receipt_sha256": hashlib.sha256(
                Path(self.receipt).read_bytes()
            ).hexdigest(),
        }
        write_receipt(self.publication, self.publication_payload)
        self.publication_written = True

    def require_publication(self, identity):
        if not self.publication_written or self.publication_payload is None:
            raise StateError("candidate publication was not durably pinned")
        expected = self.publication_payload
        if (expected.get("candidate_sha") != identity.candidate_sha
                or expected.get("backup_sha256") != identity.backup_sha256
                or expected.get("operation_id") != identity.operation_id
                or expected.get("catalog_sha256") != self.catalog_sha256
                or expected.get("image_id") != self.image_id):
            raise StateError("candidate publication does not match the manifest")
        verify_receipt(self.publication, expected)

    def restore_previous(self, identity, verified_fd):
        raise StateError("this rehearsal never restores the source database")

    def verify_previous_readonly(self, identity):
        return False

    def _require_commit(self, identity):
        require_committed_receipt_locked(self.store, identity)
        verify_receipt(self.receipt, self.records)
        self.require_publication(identity)

    def _assert_original_replica_configs(self, *, running, restored_policies=()):
        expected = self.records["replicas"]
        rows = []
        restored_policies = set(restored_policies)
        if checked_ids(self.request.compose_project) != self.ids:
            raise StateError("project membership changed during reopen")
        for cid, record in expected.items():
            row = inspect_container(cid)
            service = record["service"]
            original = OriginalContainer.capture(
                row, self.request.compose_project, service
            )
            if (original.identity != cid or original.image != self.image_id
                    or hashlib.sha256(original.config.encode()).hexdigest()
                    != record["config_sha256"]
                    or hashlib.sha256(original.host_config.encode()).hexdigest()
                    != record["host_config_sha256"]):
                raise StateError("original replica identity or configuration changed")
            state = row.get("State")
            expected_running = running if type(running) is bool else cid in running
            valid_status = (
                isinstance(state, dict)
                and (
                    state.get("Status") == "running"
                    if expected_running
                    else state.get("Status") in {"created", "exited"}
                )
            )
            if (not valid_status
                    or state.get("Running") is not expected_running
                    or state.get("Paused") is not False
                    or state.get("Restarting") is not False):
                raise StateError("original replica runtime state changed")
            policy = row.get("HostConfig", {}).get("RestartPolicy", {})
            if cid in restored_policies:
                policy_name = record["restart"]["name"]
                policy_retries = record["restart"]["maximum_retry_count"]
            else:
                policy_name, policy_retries = "no", 0
            if (policy.get("Name") != policy_name
                    or policy.get("MaximumRetryCount") != policy_retries):
                raise StateError("original replica restart policy changed")
            rows.append(row)
        return rows

    @staticmethod
    def _policy_argument(record):
        restart = record["restart"]
        name, retries = restart["name"], restart["maximum_retry_count"]
        return name + (":" + str(retries) if name == "on-failure" and retries else "")

    def _restore_exact_policies(self, identity):
        restored = set()
        for cid, record in self.records["replicas"].items():
            self._require_commit(identity)
            self._assert_original_replica_configs(
                running=True, restored_policies=restored,
            )
            run(["update", "--restart=" + self._policy_argument(record), cid])
            row = inspect_container(cid)
            policy = row.get("HostConfig", {}).get("RestartPolicy", {})
            if (policy.get("Name") != record["restart"]["name"]
                    or policy.get("MaximumRetryCount")
                    != record["restart"]["maximum_retry_count"]):
                raise StateError("original restart policy was not restored exactly")
            restored.add(cid)
        self._assert_original_replica_configs(
            running=True, restored_policies=restored,
        )
        verify_receipt(self.receipt, self.records)

    def _open_edge_last(self, identity):
        self._require_commit(identity)
        self._database_open()
        current = inventory(
            self.request.compose_project, self.image_id, self.replicas()
        )
        if current != self.records or self._catalog_digest() != self.catalog_sha256:
            raise StateError("2+2 original replica inventory changed before edge open")
        self.edge.assert_closed()
        with self.edge._edge() as (fd, _):
            self.edge._runtime(fd)
            if os.listdir(fd):
                raise StateError("fixture edge was not closed")
            os.mkdir("open", mode=0o755, dir_fd=fd)
            os.chmod("open", 0o755, dir_fd=fd)
            os.fsync(fd)
            self.edge._runtime(fd)
            if self.scenario == "edge-failure":
                self.fault_observed = "edge-failure"
                raise InjectedFailure("injected lost edge-open acknowledgement")

    def _create_stopped_replacement(self):
        cid = run([
            "create", "--init", "--network", self.network,
            "--ip", self.addresses["replacement"], "--restart", "no",
            "--label", "medievol.g5.edge-fixture=" + self.request.compose_project,
            "--label", "com.docker.compose.project=" + self.request.compose_project,
            "--label", "com.docker.compose.service=backend",
            *self.app_env, self.image,
        ]).strip()
        if not re.fullmatch(r"[0-9a-f]{64}", cid):
            raise StateError("replacement container identity is ambiguous")
        self.test_replacements = {cid}

    def _remove_stopped_replacements(self):
        for cid in getattr(self, "test_replacements", set()):
            row = inspect_container(cid)
            labels = row.get("Config", {}).get("Labels", {})
            state = row.get("State", {})
            restart = row.get("HostConfig", {}).get("RestartPolicy", {})
            if (row.get("Id") != cid or row.get("Image") != self.image_id
                    or labels.get("medievol.g5.edge-fixture")
                    != self.request.compose_project
                    or labels.get("com.docker.compose.project")
                    != self.request.compose_project
                    or labels.get("com.docker.compose.service") != "backend"
                    or restart.get("Name") != "no"
                    or restart.get("MaximumRetryCount") != 0
                    or state.get("Running") is not False
                    or state.get("Paused") is not False
                    or state.get("Restarting") is not False):
                raise StateError("test replacement identity is not safely removable")
            run(["rm", "--force", cid])

    def _player_call(self, action, data):
        raw = run([
            "exec", self.frontend, "python", "-c", PLAYER_CLIENT,
            "http://" + self.addresses[self.nginx], action, json.dumps(data),
        ])
        return json.loads(raw)

    def _prove_authenticated_http_and_worker(self):
        username = "g5_multiwriter_committed"
        password = "G5-Multiwriter-Commit-2026!"
        player = self._player_call("register", {
            "username": username, "email": username + "@example.com",
            "password": password,
        })
        user = player.get("id")
        if type(user) is not int or user <= 0:
            raise StateError("postcommit HTTP registration was not confirmed")
        token = self.admin.sql(
            f"SELECT verification_token FROM users WHERE id={user} "
            f"AND username='{username}' AND NOT is_verified;",
            DATABASE,
        )
        if not token:
            raise StateError("synthetic player verification token missing")
        self._player_call("verify", {"token": token})
        login = self._player_call("login", {"username": username, "password": password})
        access_token = login.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise StateError("postcommit HTTP authentication failed")
        world = int(self.admin.sql(
            "SELECT id FROM worlds WHERE name='Mundo 1';", DATABASE
        ))
        membership = self._player_call("join", {
            "world": world, "token": access_token,
        })
        city = membership.get("starting_city_id")
        if type(city) is not int or city <= 0:
            raise StateError("postcommit city write was not confirmed")
        quote_rows = self._player_call("available", {
            "world": world, "city": city, "token": access_token,
        })
        quote = next((
            row for row in quote_rows
            if row.get("name") == "warehouse" and row.get("can_upgrade") is True
        ), None)
        if quote is None:
            raise StateError("postcommit warehouse queue is unavailable")
        queue = self._player_call("upgrade", {
            "world": world, "city": city, "token": access_token,
            "building": "warehouse",
        })
        queue_id, level = queue.get("id"), queue.get("target_level")
        if any(type(value) is not int or value <= 0 for value in (queue_id, level)):
            raise StateError("postcommit HTTP queue write was not confirmed")
        if self.admin.sql(
            f"SELECT count(*) FROM building_queue WHERE id={queue_id} "
            f"AND city_id={city} AND building_type='warehouse' "
            f"AND target_level={level};",
            DATABASE,
        ) != "1":
            raise StateError("postcommit authenticated HTTP write did not persist")
        self.admin.sql(
            f"UPDATE building_queue SET finish_time=now()-interval '2 seconds' "
            f"WHERE id={queue_id} AND city_id={city};",
            DATABASE,
        )
        wait_until(lambda: self.admin.sql(
            f"SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM building_queue "
            f"WHERE id={queue_id}) AND EXISTS (SELECT 1 FROM buildings "
            f"WHERE city_id={city} AND name='warehouse' AND level={level}) "
            "THEN 1 ELSE 0 END;",
            DATABASE,
        ) == "1", "real worker did not consume the authenticated HTTP queue")
        self.confirmed_player_write = (user, world, city, queue_id, level)
        self.player_worker_verified = True

    def _assert_confirmed_player_write(self):
        evidence = self.confirmed_player_write
        if evidence is None:
            if self.player_worker_verified:
                raise StateError("confirmed player evidence missing")
            return
        user, world, city, queue_id, level = evidence
        if (not self.player_worker_verified
                or self.admin.sql(
                    f"SELECT count(*) FROM cities c JOIN users u ON u.id=c.owner_id "
                    f"JOIN buildings b ON b.city_id=c.id WHERE c.id={city} "
                    f"AND c.owner_id={user} AND c.world_id={world} AND u.is_verified "
                    f"AND b.name='warehouse' AND b.level={level};", DATABASE) != "1"
                or self.admin.sql(
                    f"SELECT count(*) FROM building_queue WHERE id={queue_id};", DATABASE) != "0"):
            raise StateError("confirmed HTTP or worker write was lost")

    def _restrict_after_failure(self):
        errors = []
        actions = [
            self.edge.close,
            lambda: self.admin.execute_committed(
                f'ALTER DATABASE "{DATABASE}" CONNECTION LIMIT 0;'
            ),
            lambda: self.admin.execute_committed(f'ALTER ROLE "{APP}" NOLOGIN;'),
            lambda: self.admin.execute_committed(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                f"WHERE datname='{DATABASE}' AND pid<>pg_backend_pid();"
            ),
        ]
        # Restrict only the original writer IDs; infrastructure must stay
        # available for fresh barrier checks and evidence of retained writes.
        for cid in self.records["replicas"]:
            actions.append(lambda item=cid: run(["update", "--restart=no", item]))
        for cid in self.records["replicas"]:
            actions.append(lambda item=cid: run(["stop", "--time", "10", item]))
        actions.insert(4, self._remove_stopped_replacements)
        for action in actions:
            try:
                action()
            except Exception:
                errors.append(True)
        if errors:
            raise StateError("postcommit writer restriction is uncertain")
        self.edge.assert_closed()
        self.sql.assert_closed()
        self.docker.assert_closed()
        self._database_fenced()
        self._assert_original_replica_configs(running=False)
        if self.postcommit_write and self.admin.sql(
            f"SELECT name FROM worlds WHERE id={self.historical_world};", DATABASE
        ) != "Postcommit G5 confirmed":
            raise StateError("confirmed postcommit write was lost")
        self._assert_confirmed_player_write()
        self.sql.assert_closed()

    def reopen_writers(self, identity):
        try:
            self._require_commit(identity)
            self.verify_drain()
            if self.scenario == "publication-lost":
                self.fault_observed = "publication-lost"
                self.publication.unlink()
            if self.scenario == "receipt-altered":
                self.fault_observed = "receipt-altered"
                Path(self.receipt).write_text("{}")
            self.require_publication(identity)
            verify_receipt(self.receipt, self.records)

            # This confirmed app-role write makes every subsequent failure
            # prove that post-commit data is retained, not restored away.
            self._require_commit(identity)
            self.admin.execute_committed(
                f'ALTER DATABASE "{DATABASE}" CONNECTION LIMIT '
                f"{self.original_db.connection_limit};"
            )
            self.admin.execute_committed(f'ALTER ROLE "{APP}" LOGIN;')
            self._database_open()
            run(app_command(
                self.database,
                f"UPDATE worlds SET name='Postcommit G5 confirmed' "
                f"WHERE id={self.historical_world};",
            ))
            if self.admin.sql(
                f"SELECT name FROM worlds WHERE id={self.historical_world};", DATABASE
            ) != "Postcommit G5 confirmed":
                raise StateError("postcommit app-role write was not confirmed")
            self.postcommit_write = True

            if self.scenario == "policy-drift":
                self._require_commit(identity)
                first = next(iter(self.records["replicas"]))
                run(["update", "--restart=always", first])
                policy = inspect_container(first).get("HostConfig", {}).get(
                    "RestartPolicy", {}
                )
                if policy.get("Name") != "always":
                    raise StateError("injected policy drift was not established")
                self.fault_observed = "policy-drift"
                self._assert_original_replica_configs(running=False)
                raise StateError("unexpectedly accepted original restart policy drift")
            if self.scenario == "replica-replaced":
                self._require_commit(identity)
                self._create_stopped_replacement()
                self.fault_observed = "replica-replaced"
                self._assert_original_replica_configs(running=False)

            started = set()
            for cid, record in self.records["replicas"].items():
                self._require_commit(identity)
                self._assert_original_replica_configs(running=started)
                if self.scenario == "start-failure" and started:
                    result = probe([
                        "start", "--g5-injected-invalid-option", cid,
                    ])
                    if result[0] == 0:
                        raise StateError("injected Docker start error was not observed")
                    self.fault_observed = "start-failure"
                    raise InjectedFailure("injected Docker start command failure")
                if self.scenario == "lost-response" and record["service"] == "backend":
                    run(["start", cid])
                    self.fault_observed = "lost-response"
                    raise InjectedFailure("injected lost response after backend start")
                run(["start", cid])
                started.add(cid)
                self._assert_original_replica_configs(running=started)
            for cid, record in self.records["replicas"].items():
                self._require_commit(identity)
                if record["service"] != "backend":
                    continue
                if self.scenario == "health" and cid == next(
                    key for key, value in self.records["replicas"].items()
                    if value["service"] == "backend"
                ):
                    run(["update", "--restart=no", cid])
                    run(["stop", "--time", "10", cid])
                    result = probe([
                        "exec", cid, "python", "-c",
                        "import urllib.request; urllib.request.urlopen("
                        "'http://127.0.0.1:8000/health',timeout=2)",
                    ])
                    if result[0] == 0:
                        raise StateError("injected backend health failure was not observed")
                    self.fault_observed = "health"
                    raise InjectedFailure("injected backend health failure")
                wait_until(lambda item=cid: probe([
                    "exec", item, "python", "-c",
                    "import urllib.request; urllib.request.urlopen("
                    "'http://127.0.0.1:8000/health',timeout=2)",
                ])[0] == 0, "one of the original backends is unhealthy")

            self._restore_exact_policies(identity)
            self._open_edge_last(identity)
            self._prove_authenticated_http_and_worker()
            if self.scenario == "lost-response-after-write":
                self.fault_observed = "lost-response-after-write"
                raise InjectedFailure("injected lost response after confirmed HTTP write")
            self._require_commit(identity)
            final = inventory(
                self.request.compose_project, self.image_id, self.replicas()
            )
            if final != self.records:
                raise StateError("postcommit 2+2 identity changed")
            self._assert_confirmed_player_write()
        except BaseException:
            self._restrict_after_failure()
            raise


def _call(frontend, base_url, action, data):
    result = run([
        "exec", frontend, "python", "-c",
        PLAYER_CLIENT.replace('"/api/', '"/'),
        base_url, action, json.dumps(data),
    ])
    return json.loads(result)


def _assert_restore_rejected(store, identity, backup_root):
    try:
        with store.verify_restore_allowed(
            identity, backup_root, expected_phase=Phase.COMMITTED_WRITERS_ALLOWED
        ):
            raise StateError("committed snapshot restore was unexpectedly allowed")
    except StateError as exc:
        if str(exc) == "committed snapshot restore was unexpectedly allowed":
            raise


def _cleanup_image(project, tag):
    label = "medievol.g5.edge-fixture=" + project
    code, output, _ = probe([
        "image", "ls", "--no-trunc", "--filter", "label=" + label,
        "--format", "{{.ID}}",
    ])
    if code != 0:
        raise StateError("fixture image inventory is uncertain")
    image_ids = output.splitlines()
    if len(image_ids) > 1 or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", iid)
                                 for iid in image_ids):
        raise StateError("fixture image inventory is ambiguous")
    for image_id in image_ids:
        rows = json.loads(run(["image", "inspect", image_id]))
        if not isinstance(rows, list) or len(rows) != 1:
            raise StateError("fixture image identity is uncertain")
        row = rows[0]
        labels = row.get("Config", {}).get("Labels", {})
        if (row.get("Id") != image_id
                or labels.get("medievol.g5.edge-fixture") != project
                or row.get("RepoTags") not in ([tag], None)):
            raise StateError("fixture image identity changed")
        run(["image", "rm", image_id])


def run_case(scenario, workspace):
    require_hosted()
    if scenario not in {
        "success", "precommit", "publication-lost", "start-failure",
        "health", "policy-drift", "receipt-altered", "replica-replaced",
        "edge-failure",
        "lost-response", "lost-response-after-write",
    }:
        raise StateError("unknown multiwriter commit scenario")
    candidate_sha = checkout_sha()
    base = Path(workspace)
    if (not base.is_absolute() or base.resolve() != base
            or base == ROOT or ROOT in base.parents):
        raise StateError("workspace must be canonical and outside checkout")
    info = base.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise StateError("workspace must be caller-owned mode 0700")

    project = "bm-g5-edge-" + uuid4().hex
    label = "medievol.g5.edge-fixture=" + project
    root = Path(tempfile.mkdtemp(prefix="g5-multiwriter-commit-", dir=base))
    host, backups = root / "host", root / "backups"
    host.mkdir(mode=0o700)
    backups.mkdir(mode=0o700)
    state = host / ".ops-state"
    state.mkdir(mode=0o700)
    edge_root = state / "edge-maintenance"
    edge_root.mkdir(mode=0o755)
    edge_root.chmod(0o755)
    (edge_root / "open").mkdir(mode=0o755)
    (edge_root / "open").chmod(mode=0o755)
    conf = host / "nginx.g5.conf"
    shutil.copyfile(ROOT / "nginx.g5.conf", conf)
    conf.chmod(0o644)

    network = None
    client = None
    tag = "bm-g5-multiwriter:" + project
    image_id = None
    clean = False
    try:
        tag, image_id = build_image(project, root, candidate_sha)
        if checkout_sha() != candidate_sha:
            raise StateError("checkout changed during immutable image build")
        subnet_hint = f"10.{int(project[-4:-2], 16)}.{int(project[-2:], 16)}.0/24"
        network = run([
            "network", "create", "--internal", "--subnet", subnet_hint,
            "--label", label, project,
        ]).strip()
        network_row = json.loads(run(["network", "inspect", network]))[0]
        if (network_row.get("Id") != network or network_row.get("Name") != project
                or network_row.get("Internal") is not True):
            raise StateError("isolated internal network was not established")
        configs = network_row.get("IPAM", {}).get("Config", [])
        if len(configs) != 1:
            raise StateError("fixture network subnet is ambiguous")
        subnet = ipaddress.ip_network(configs[0]["Subnet"])
        if subnet.version != 4 or not subnet.is_private or subnet.num_addresses < 32:
            raise StateError("fixture network is not an isolated private IPv4 subnet")
        address_by_name = {
            name: str(subnet.network_address + offset)
            for offset, name in enumerate(
                ("database", "frontend", "backend1", "backend2",
                 "worker1", "worker2", "nginx"), 10
            )
        }
        address_by_name["replacement"] = str(subnet.network_address + 20)
        ids = set()

        def start(service, name, args, extra=()):
            cid = run([
                "run", "-d", "--init", "--network", network,
                "--ip", address_by_name[name], "--restart", "on-failure:3",
                "--label", label,
                "--label", "com.docker.compose.project=" + project,
                "--label", "com.docker.compose.service=" + service,
                *extra, *args,
            ]).strip()
            if len(cid) != 64 or cid in ids:
                raise StateError("fixture container identity is ambiguous")
            ids.add(cid)
            return cid

        database = start("database", "database", [
            "-e", "POSTGRES_PASSWORD=" + ADMIN_PASSWORD, "postgres:15-alpine",
        ])
        wait_until(lambda: ready_db(database), "fixture PostgreSQL did not become ready")
        admin = Admin(database)
        if not admin.sql("SHOW server_version_num;").startswith("15"):
            raise StateError("fixture PostgreSQL is not version 15")
        admin.sql(f"CREATE ROLE {APP} LOGIN PASSWORD '{APP_PASSWORD}';")
        admin.sql(f"CREATE DATABASE {DATABASE};")
        maintenance_url = (
            f"postgresql+psycopg://{ADMIN}:{ADMIN_PASSWORD}@"
            f"{address_by_name['database']}:5432/{DATABASE}"
        )
        run([
            "run", "--rm", "--network", network, "--label", label,
            "-e", "APP_ENV=test", "-e", "DATABASE_URL=" + maintenance_url,
            image_id, "alembic", "-c", "/app/alembic.ini", "upgrade", PREVIOUS,
        ])
        if admin.sql("SELECT version_num FROM alembic_version;", DATABASE) != PREVIOUS:
            raise StateError("historical Alembic schema was not established")
        grant_fixture_schema(admin)
        historical_world = run(app_command(database, """
            INSERT INTO worlds(name, speed_modifier, resource_modifier, map_size,
              special_rules, created_at, is_active, lifecycle_status, lifecycle_changed_at)
            VALUES ('Historical G5 multiwriter', 1, 1, 100, '', now(), true, 'open', now())
            RETURNING id;
        """)).strip()
        if not historical_world.isdecimal():
            raise StateError("pre-cutover application write was not confirmed")
        app_url = (
            f"postgresql+psycopg://{APP}:{APP_PASSWORD}@"
            f"{address_by_name['database']}:5432/{DATABASE}"
        )
        env = [
            "-e", "APP_ENV=test", "-e", "DATABASE_URL=" + app_url,
            "-e", "SECRET_KEY=synthetic-fixture-key-not-for-production-12345",
        ]
        frontend = start("frontend", "frontend", [image_id, "sleep", "1800"])
        backend_ids = [
            start("backend", f"backend{index}", [*env, image_id])
            for index in (1, 2)
        ]
        worker_ids = [
            start("worker", f"worker{index}", [
                *env, image_id, "python", "-m", "app.worker",
            ])
            for index in (1, 2)
        ]
        for cid in backend_ids:
            wait_until(lambda item=cid: probe([
                "exec", item, "python", "-c",
                "import urllib.request; urllib.request.urlopen("
                "'http://127.0.0.1:8000/health',timeout=2)",
            ])[0] == 0, "historical backend health failed")
        nginx = start("nginx", "nginx", [
            "--mount", f"type=bind,source={conf},target=/etc/nginx/nginx.conf,readonly",
            "--mount", f"type=bind,source={edge_root},"
                       "target=/etc/nginx/edge-maintenance,readonly",
            "nginx:1.28-alpine",
        ], extra=(
            "--add-host", "backend:" + address_by_name["backend1"],
            "--add-host", "frontend:" + address_by_name["frontend"],
        ))

        # Establish a real authenticated Socket.IO session before closing the
        # edge, then prove it survives admission closure and ends at writer stop.
        pre_username = "g5_multiwriter_socket"
        pre_password = "G5-Multiwriter-Commit-2026!"
        pre_user = _call(frontend, "http://" + address_by_name["backend1"] + ":8000",
                         "register", {
                             "username": pre_username,
                             "email": pre_username + "@example.com",
                             "password": pre_password,
                         }).get("id")
        if type(pre_user) is not int or pre_user <= 0:
            raise StateError("pre-cutover authenticated socket user missing")
        verification_token = admin.sql(
            f"SELECT verification_token FROM users WHERE id={pre_user};", DATABASE
        )
        _call(frontend, "http://" + address_by_name["backend1"] + ":8000",
              "verify", {"token": verification_token})
        login = _call(frontend, "http://" + address_by_name["backend1"] + ":8000",
                      "login", {"username": pre_username, "password": pre_password})
        socket_token = login.get("access_token")
        if not isinstance(socket_token, str) or not socket_token:
            raise StateError("pre-cutover socket authentication token missing")
        client = subprocess.Popen(
            docker_command([
                "exec", "-i", frontend, "python", "-u", "-c", SOCKET_CLIENT,
                "ws://" + address_by_name["nginx"]
                + "/socket.io/?EIO=4&transport=websocket",
                socket_token, str(pre_user),
            ]),
            env=docker_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        expect_line(client, "READY")

        replica_records = inventory(
            project, image_id, [inspect_container(cid) for cid in backend_ids + worker_ids]
        )
        replica_receipt = str(state / "replicas.json")
        write_receipt(replica_receipt, replica_records)
        address_by_id = {
            database: address_by_name["database"],
            frontend: address_by_name["frontend"],
            nginx: address_by_name["nginx"],
            backend_ids[0]: address_by_name["backend1"],
            backend_ids[1]: address_by_name["backend2"],
            worker_ids[0]: address_by_name["worker1"],
            worker_ids[1]: address_by_name["worker2"],
            "replacement": address_by_name["replacement"],
        }
        request = PreparationRequest(
            str(host), str(backups), "ci-" + uuid4().hex, PREVIOUS_SHA,
            candidate_sha, project, DATABASE,
        )
        port = MultiwriterCommitPort(
            request, database, nginx, ids.copy(), admin, replica_receipt,
            replica_records, client, network, image_id, image_id,
            address_by_id, scenario, int(historical_world), frontend, env,
        )
        lifecycle_completed = False
        result = G5Lifecycle().execute(request, port)
        lifecycle_completed = True
        if (scenario != "success"
                or result.phase is not Phase.COMMITTED_WRITERS_ALLOWED
                or CutoverStore(str(host)).show() != result
                or not port.postcommit_write or not port.player_worker_verified):
            raise StateError("unexpected multiwriter commit fixture completion")
        previous_data = admin.sql(
            f"SELECT name FROM worlds WHERE id={historical_world};", DATABASE
        )
        if previous_data != "Postcommit G5 confirmed":
            raise StateError("confirmed pre-cutover row was not retained")
        verify_receipt(replica_receipt, replica_records)
        _assert_restore_rejected(CutoverStore(str(host)), result.identity, str(backups))
        print(
            "success: COMMITTED; "
            f"checkout={candidate_sha}; image={image_id}; "
            f"backup_sha256={result.identity.backup_sha256}; "
            f"catalog_sha256={port.catalog_sha256}; "
            "2+2 replicas, HTTP-authenticated write and real worker verified"
        )
    except StateError:
        if scenario == "success":
            raise
        manifest = CutoverStore(str(host)).show()
        phase = manifest.phase
        if "lifecycle_completed" in locals() and lifecycle_completed:
            raise StateError("failure scenario unexpectedly completed lifecycle") from None
        if "port" in locals() and port.fault_observed != scenario:
            raise StateError("injected adversary was not established") from None
        if scenario == "precommit":
            if phase is not Phase.RECOVERY_REQUIRED:
                raise StateError("precommit failure did not leave recovery required") from None
            if not port.maintenance_verified:
                raise StateError("successful maintenance was not established before failure")
        elif phase is not Phase.COMMITTED_WRITERS_ALLOWED:
            raise StateError("postcommit failure downgraded the committed manifest") from None
        if scenario != "precommit" and "port" in locals():
            _assert_restore_rejected(
                CutoverStore(str(host)), manifest.identity, str(backups)
            )
        if "port" in locals():
            port.edge.assert_closed()
            port.sql.assert_closed()
            port.docker.assert_closed()
            port._database_fenced()
            port._assert_original_replica_configs(running=False)
        if "port" in locals() and port.postcommit_write:
            if admin.sql(
                f"SELECT name FROM worlds WHERE id={historical_world};", DATABASE
            ) != "Postcommit G5 confirmed":
                raise StateError("confirmed write was lost after postcommit failure")
        if "port" in locals():
            expected_world = (
                "Postcommit G5 confirmed"
                if port.postcommit_write else "Historical G5 multiwriter"
            )
            if admin.sql(
                f"SELECT name FROM worlds WHERE id={historical_world};", DATABASE
            ) != expected_world:
                raise StateError("confirmed historical data was not retained")
        print(
            f"{scenario}: expected failure; phase={phase.value}; "
            f"checkout={candidate_sha}; backup_sha256={manifest.identity.backup_sha256}; "
            f"image={getattr(port, 'image_id', 'unavailable')}; "
            f"catalog_sha256={getattr(port, 'catalog_sha256', None) or 'unavailable'}; "
            "no restore attempted"
        )
    finally:
        if client is not None and client.poll() is None:
            client.kill()
            client.wait(timeout=10)
        try:
            cleanup_fixture(project)
            _cleanup_image(project, tag)
            clean = True
        finally:
            if clean:
                shutil.rmtree(root)
            else:
                print(
                    f"fixture cleanup uncertain; project={project}; workspace={root}",
                    file=sys.stderr,
                )


def main():
    if len(sys.argv) != 3:
        print(
            "usage: python -m ops.ci_g5_multiwriter_commit "
            "{success,precommit,publication-lost,start-failure,health,"
            "policy-drift,receipt-altered,replica-replaced,edge-failure,lost-response,"
            "lost-response-after-write} WORKSPACE",
            file=sys.stderr,
        )
        return 2
    run_case(sys.argv[1], sys.argv[2])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
