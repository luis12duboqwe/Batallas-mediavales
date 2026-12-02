"""Disposable hosted-CI-only actual multiwriter preparation laboratory."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from uuid import uuid4

from ops.ci_g5_actual_migration import (
    ADMIN, ADMIN_PASSWORD, APP, APP_PASSWORD, DATABASE, Admin, app_command, grant_fixture_schema,
)
from ops.ci_g5_actual_reopen import (
    OriginalContainer, PLAYER_CLIENT, _receipt_parent, inspect_container, original_database,
)
from ops.ci_g5_edge_admission import docker_command, docker_env, expect_line, probe, run
from ops.ci_g5_edge_provenance import image_inspect, invoke
from ops.ci_g5_integrated_runtime import binary, ready_db, wait_until
from ops.g5_cutover_prepare import BackupReceipt, G5Preparation, PreparationRequest
from ops.g5_cutover_state import CutoverStore, Phase, StateError
from ops.g5_docker_writer_fence import DockerWriterFence
from ops.g5_edge_admission import EdgeAdmission
from ops.g5_pg15_writer_fence import Pg15FenceTarget, Pg15PersistentFence


_PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
_ID = re.compile(r"[0-9a-f]{64}")
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_SERVICES = {"backend": 2, "worker": 2}


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def inventory(project, image, rows):
    """Capture the exact 2+2 running writer inventory, without retaining secrets."""
    if not isinstance(project, str) or not _PROJECT.fullmatch(project):
        raise StateError("invalid project")
    if not isinstance(image, str) or not _IMAGE.fullmatch(image):
        raise StateError("invalid image")
    if not isinstance(rows, (list, tuple)):
        raise StateError("invalid replica inventory")
    entries = {}
    counts = {service: 0 for service in _SERVICES}
    for row in rows:
        if not isinstance(row, dict):
            raise StateError("invalid replica inspection")
        config = row.get("Config")
        labels = config.get("Labels") if isinstance(config, dict) else None
        service = labels.get("com.docker.compose.service") if isinstance(labels, dict) else None
        if service not in counts:
            raise StateError("unexpected replica service")
        item = OriginalContainer.capture(row, project, service)
        if item.identity in entries or item.image != image:
            raise StateError("duplicate replica or image mismatch")
        state = row.get("State")
        if (not isinstance(state, dict) or state.get("Status") != "running"
                or state.get("Running") is not True or state.get("Paused") is not False
                or state.get("Restarting") is not False):
            raise StateError("replica is not running")
        counts[service] += 1
        entries[item.identity] = {
            "service": service,
            "image": item.image,
            "config_sha256": hashlib.sha256(item.config.encode()).hexdigest(),
            "host_config_sha256": hashlib.sha256(item.host_config.encode()).hexdigest(),
            "restart": {"name": item.policy_name, "maximum_retry_count": item.policy_maximum_retry_count},
        }
    if counts != _SERVICES:
        raise StateError("replica multiplicity mismatch")
    return {"version": 1, "project": project, "replicas": dict(sorted(entries.items()))}


def receipt_bytes(payload):
    return _encode({"inventory": payload, "sha256": hashlib.sha256(_encode(payload)).hexdigest()}) + b"\n"


def write_receipt(path, payload):
    data = receipt_bytes(payload)
    parent, name = _receipt_parent(path)
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                     dir_fd=parent)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(parent)
    finally:
        os.close(parent)
    verify_receipt(path, payload)


def verify_receipt(path, payload):
    expected = receipt_bytes(payload)
    parent, name = _receipt_parent(path)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                    or info.st_size != len(expected)):
                raise StateError("unsafe replica receipt")
            with os.fdopen(os.dup(fd), "rb") as stream:
                data = stream.read(len(expected) + 1)
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if data != expected or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise StateError("replica receipt changed")
            os.fsync(fd)
            os.fsync(parent)
        finally:
            os.close(fd)
    except OSError:
        raise StateError("replica receipt unavailable") from None
    finally:
        os.close(parent)


def assert_fenced(payload, rows):
    if not isinstance(rows, (list, tuple)):
        raise StateError("invalid fenced inventory")
    expected = payload["replicas"]
    actual = {}
    for row in rows:
        if not isinstance(row, dict):
            raise StateError("invalid fenced inspection")
        identity = row.get("Id")
        if identity not in expected or identity in actual:
            raise StateError("replica inventory changed")
        entry = expected[identity]
        item = OriginalContainer.capture(row, payload["project"], entry["service"])
        state = row.get("State")
        if (item.image != entry["image"]
                or hashlib.sha256(item.config.encode()).hexdigest() != entry["config_sha256"]
                or hashlib.sha256(item.host_config.encode()).hexdigest() != entry["host_config_sha256"]
                or item.policy_name != "no" or item.policy_maximum_retry_count != 0
                or not isinstance(state, dict) or state.get("Status") not in {"created", "exited"}
                or any(state.get(key) is not False for key in ("Running", "Paused", "Restarting"))):
            raise StateError("fenced replica changed")
        actual[identity] = True
    if set(actual) != set(expected):
        raise StateError("replica inventory changed")


ROOT = Path(__file__).resolve().parents[1]

SOCKET_CLIENT = r'''
import asyncio, json, sys, websockets
async def main():
    url, token, user = sys.argv[1:]
    async with websockets.connect(url, open_timeout=5, close_timeout=2) as sock:
        assert (await asyncio.wait_for(sock.recv(), 5)).startswith("0")
        await sock.send("40" + json.dumps({"token": token}))
        connected = joined = False
        while not (connected and joined):
            packet = await asyncio.wait_for(sock.recv(), 5)
            if packet == "2":
                await sock.send("3")
            elif packet.startswith("40"):
                connected = True
            elif packet.startswith("42"):
                joined = json.loads(packet[2:]) == ["joined", {"room": "user_" + user}]
            elif packet.startswith("44"):
                raise RuntimeError("authentication rejected")
        async def receive():
            try:
                while True:
                    packet = await sock.recv()
                    if packet == "2":
                        await sock.send("3")
            except websockets.exceptions.ConnectionClosed:
                return
        reader = asyncio.create_task(receive())
        print("READY", flush=True)
        assert await asyncio.to_thread(sys.stdin.readline) == "check\n"
        if reader.done():
            raise RuntimeError("socket disconnected before drain")
        await asyncio.wait_for(await sock.ping(), 5)
        if reader.done():
            raise RuntimeError("socket disconnected during check")
        print("ALIVE", flush=True)
        assert await asyncio.to_thread(sys.stdin.readline) == "closed\n"
        await asyncio.wait_for(reader, 15)
        print("DISCONNECTED", flush=True)
asyncio.run(main())
'''


def require_hosted():
    if any(os.environ.get(key) != value for key, value in (
        ("CI", "true"), ("GITHUB_ACTIONS", "true"), ("RUNNER_ENVIRONMENT", "github-hosted"),
    )):
        raise StateError("multiwriter fixture requires GitHub hosted CI")


def checkout_sha():
    sha = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                  text=True, timeout=10).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise StateError("checkout identity unavailable")
    dirty = subprocess.check_output(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=all",
         "--", "batalla_medieval_backend"], text=True, timeout=10,
    )
    if dirty:
        raise StateError("backend build context differs from checkout")
    return sha


def build_image(project, root, sha):
    """Build only files exported from the immutable commit, not ignored worktree files."""
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", sha, "batalla_medieval_backend"],
        capture_output=True, timeout=30, check=True,
    ).stdout
    subprocess.run(["tar", "-xf", "-", "-C", str(root)], input=archive,
                   capture_output=True, timeout=30, check=True)
    iid = root / "iid"
    tag = "bm-g5-multiwriter:" + project
    invoke(["build", "--pull", "--iidfile", str(iid), "--tag", tag,
            "--label", "medievol.g5.edge-fixture=" + project,
            "--label", "org.opencontainers.image.revision=" + sha,
            str(root / "batalla_medieval_backend")], timeout=1800)
    image = iid.read_text().strip()
    row = image_inspect(image)
    labels = row.get("Config", {}).get("Labels", {})
    if (not _IMAGE.fullmatch(image) or row.get("Id") != image
            or labels.get("medievol.g5.edge-fixture") != project
            or labels.get("org.opencontainers.image.revision") != sha):
        raise StateError("built image identity not established")
    return tag, image


def checked_ids(project, *, allow_empty=False):
    output = run(["ps", "--all", "--no-trunc", "--filter",
                  "label=com.docker.compose.project=" + project, "--format", "{{.ID}}"])
    ids = output.splitlines()
    if (not ids and not allow_empty) or len(ids) != len(set(ids)) or any(not _ID.fullmatch(i) for i in ids):
        raise StateError("invalid project inventory")
    return set(ids)


class Preparation:
    def __init__(self, request, database, nginx, ids, admin, receipt, records, client, network):
        self.request, self.database, self.ids, self.admin = request, database, ids, admin
        self.receipt, self.records, self.client = receipt, records, client
        self.network = network
        self.original_db = original_database(admin)
        self.edge = EdgeAdmission(request.host_root, request.compose_project, nginx, run, probe)
        self.sql = Pg15PersistentFence(Pg15FenceTarget(DATABASE, APP, ADMIN), admin)
        self.docker = DockerWriterFence(request.compose_project, run)
        self.in_flight = None

    def replicas(self):
        if checked_ids(self.request.compose_project) != self.ids:
            raise StateError("project membership changed")
        rows = json.loads(run(["network", "inspect", self.network]))
        if (len(rows) != 1 or rows[0].get("Id") != self.network
                or rows[0].get("Name") != self.request.compose_project
                or rows[0].get("Internal") is not True):
            raise StateError("isolated network changed")
        members = rows[0].get("Containers")
        if not isinstance(members, dict):
            raise StateError("network members unavailable")
        running = set()
        for cid in self.ids:
            row = inspect_container(cid)
            if (row.get("Id") != cid or row.get("HostConfig", {}).get("PortBindings") not in (None, {})):
                raise StateError("container identity or port binding changed")
            nets = row.get("NetworkSettings", {}).get("Networks")
            if (not isinstance(nets, dict) or set(nets) != {self.request.compose_project}
                    or nets[self.request.compose_project].get("NetworkID") != self.network):
                raise StateError("container network changed")
            if row.get("State", {}).get("Running") is True:
                running.add(cid)
        if set(members) != running:
            raise StateError("unexpected network membership")
        return [inspect_container(cid) for cid in self.records["replicas"]]

    def close_admission(self):
        verify_receipt(self.receipt, self.records)
        if inventory(self.request.compose_project, next(iter(self.records["replicas"].values()))["image"],
                     self.replicas()) != self.records:
            raise StateError("original replica inventory changed")
        self.edge.close()
        self.client.stdin.write("check\n")
        self.client.stdin.flush()
        expect_line(self.client, "ALIVE")

    def fence_database_writes(self):
        if original_database(self.admin) != self.original_db:
            raise StateError("database identity changed before fencing")
        if inventory(self.request.compose_project, next(iter(self.records["replicas"].values()))["image"],
                     self.replicas()) != self.records:
            raise StateError("replica inventory changed before fencing")
        if self.in_flight is not None:
            self.in_flight.assert_waiting()
        self.sql.engage()

    def stop_writers(self):
        if inventory(self.request.compose_project, next(iter(self.records["replicas"].values()))["image"],
                     self.replicas()) != self.records:
            raise StateError("replica inventory changed before shutdown")
        self.docker.engage()
        self.client.stdin.write("closed\n")
        self.client.stdin.flush()
        expect_line(self.client, "DISCONNECTED")
        if self.client.wait(timeout=10) != 0:
            raise StateError("authenticated socket client failed")

    def verify_drain(self):
        verify_receipt(self.receipt, self.records)
        assert_fenced(self.records, self.replicas())
        self.edge.assert_closed()
        self.docker.assert_closed()
        self.sql.assert_closed()
        db = self.original_db
        actual = self.admin.sql(
            "SELECT d.oid,a.oid,m.oid,d.datconnlimit,a.rolcanlogin,"
            "current_setting('server_version_num') FROM pg_database d "
            "CROSS JOIN pg_roles a CROSS JOIN pg_roles m "
            f"WHERE d.datname='{DATABASE}' AND a.rolname='{APP}' AND m.rolname='{ADMIN}';"
        )
        if actual != f"{db.database_oid}|{db.app_role_oid}|{db.maintenance_role_oid}|0|f|{db.server_version_num}":
            raise StateError("fenced database identity changed")
        code, _, error = probe(app_command(self.database, "SELECT 1;"))
        if code == 0 or not re.search(r"FATAL:.*(?:not permitted to log in|too many connections for database)", error):
            raise StateError("application reconnection was not explicitly refused")
        self.sql.assert_closed()
        return True

    def capture_snapshot(self):
        payload = binary(["exec", self.database, "pg_dump", "-U", ADMIN, "-d", DATABASE, "-Fc"])
        if not payload.startswith(b"PGDMP"):
            raise StateError("custom snapshot missing")
        path = Path(self.request.backup_root) / "cutover.dump"
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        fd = os.open(self.request.backup_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return BackupReceipt(str(path), hashlib.sha256(payload).hexdigest())


MESSAGE_CLIENT = r'''
import httpx, json, sys
base, action, token, raw = sys.argv[1:]
data = json.loads(raw)
with httpx.Client(base_url=base, timeout=10, trust_env=False,
                  headers={"Authorization": "Bearer " + token}) as client:
    if action == "send":
        response = client.post("/message/send", json=data)
    else:
        response = client.get("/message/" + str(data["id"]))
    response.raise_for_status()
    print(json.dumps(response.json()))
'''

DENIED_CLIENT = r'''
import httpx, json, sys
with httpx.Client(timeout=8, trust_env=False) as client:
    response = client.post(sys.argv[1] + "/auth/register", json={
        "username": sys.argv[2], "email": sys.argv[2] + "@example.com",
        "password": "G5-Multiwriter-Fixture-2026!"})
    print(response.status_code)
'''


def cleanup(project, network, ids):
    """Only remove known immutable fixture identities; ambiguous extras block cleanup."""
    present = checked_ids(project, allow_empty=True)
    if present != ids:
        raise StateError("cleanup project identity changed")
    for cid in sorted(ids):
        row = inspect_container(cid)
        labels = row.get("Config", {}).get("Labels", {})
        if (row.get("Id") != cid or labels.get("com.docker.compose.project") != project
                or labels.get("medievol.g5.edge-fixture") != project):
            raise StateError("cleanup container identity changed")
    for cid in sorted(ids):
        run(["rm", "--force", "--volumes", cid])
    remaining = run(["ps", "--all", "--no-trunc", "--filter",
                     "label=com.docker.compose.project=" + project, "--format", "{{.ID}}"]).strip()
    if remaining:
        raise StateError("cleanup left containers")
    rows = json.loads(run(["network", "inspect", network]))
    if (len(rows) != 1 or rows[0].get("Id") != network or rows[0].get("Name") != project
            or rows[0].get("Labels", {}).get("medievol.g5.edge-fixture") != project
            or rows[0].get("Containers") not in ({}, None)):
        raise StateError("cleanup network identity changed")
    run(["network", "rm", network])


def _fixture_database_args(*, source_restore):
    # Only the disposable source-restore laboratory suppresses scheduled
    # autovacuum. The real fence still rejects every remaining session,
    # including emergency anti-wraparound vacuum and privileged clients.
    args = ["-e", "POSTGRES_PASSWORD=" + ADMIN_PASSWORD, "postgres:15-alpine"]
    if source_restore:
        args += ["-c", "autovacuum=off"]
    return args


def _verify_fixture_autovacuum(admin, *, source_restore):
    if source_restore and admin.sql("SHOW autovacuum;") != "off":
        raise StateError("isolated source-restore autovacuum setting not applied")


def run_case(workspace, *, in_flight=False, source_restore=False,
             exact_source_recovery=False, exact_recovery_scenario="success"):
    require_hosted()
    if exact_source_recovery and not source_restore:
        raise StateError("exact recovery requires the source-restore fixture")
    if exact_source_recovery and exact_recovery_scenario not in {
        "success", "restore-transaction-failure", "postcommit-mismatch",
        "fd-mismatch", "wrong-predicate", "wrong-ddl",
    }:
        raise StateError("unsupported exact recovery scenario")
    sha = checkout_sha()
    base = Path(workspace)
    if (not base.is_absolute() or base.resolve() != base or base == ROOT or ROOT in base.parents):
        raise StateError("workspace must be canonical and outside checkout")
    info = base.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise StateError("workspace must be caller-owned mode 0700")
    project = "bm-g5-edge-" + uuid4().hex
    label = "medievol.g5.edge-fixture=" + project
    root = Path(tempfile.mkdtemp(prefix="g5-multiwriter-", dir=base))
    host, backups = root / "host", root / "backups"
    host.mkdir(mode=0o700)
    backups.mkdir(mode=0o700)
    state = host / ".ops-state"
    state.mkdir(mode=0o700)
    edge = state / "edge-maintenance"
    edge.mkdir(mode=0o755)
    edge.chmod(0o755)
    (edge / "open").mkdir(mode=0o755)
    (edge / "open").chmod(0o755)
    conf = host / "nginx.g5.conf"
    shutil.copyfile(ROOT / "nginx.g5.conf", conf)
    conf.chmod(0o644)
    network = None
    ids = set()
    client = None
    flight = None
    image = None
    tag = None
    network_attempted = False
    image_attempted = False
    creation_pending = False
    preserve_fixture = False
    clean = False
    try:
        image_attempted = True
        tag, image = build_image(project, root, sha)
        if checkout_sha() != sha:
            raise StateError("checkout changed during image build")
        subnet_hint = f"10.{int(project[-4:-2], 16)}.{int(project[-2:], 16)}.0/24"
        network_attempted = True
        network = run(["network", "create", "--internal", "--subnet", subnet_hint,
                       "--label", label, project]).strip()
        if not _ID.fullmatch(network):
            raise StateError("network identity unavailable")
        rows = json.loads(run(["network", "inspect", network]))
        if (len(rows) != 1 or rows[0].get("Id") != network or rows[0].get("Name") != project
                or rows[0].get("Internal") is not True):
            raise StateError("internal network not established")
        configs = rows[0].get("IPAM", {}).get("Config", [])
        if len(configs) != 1:
            raise StateError("network subnet ambiguous")
        subnet = ipaddress.ip_network(configs[0]["Subnet"])
        if subnet.version != 4 or subnet.num_addresses < 32 or not subnet.is_private:
            raise StateError("invalid private subnet")
        addresses = {name: str(subnet.network_address + n) for n, name in enumerate(
            ("database", "frontend", "backend1", "backend2", "worker1", "worker2", "nginx"), 10)}

        def start(service, name, args, extra=()):
            nonlocal creation_pending
            creation_pending = True
            cid = run(["run", "-d", "--init", "--network", network, "--ip", addresses[name],
                       "--restart", "on-failure:3", "--label", label,
                       "--label", "com.docker.compose.project=" + project,
                       "--label", "com.docker.compose.service=" + service, *extra, *args]).strip()
            if not _ID.fullmatch(cid) or cid in ids:
                raise StateError("container creation identity ambiguous")
            ids.add(cid)
            creation_pending = False
            return cid

        database = start("database", "database",
                         _fixture_database_args(source_restore=source_restore))
        wait_until(lambda: ready_db(database), "fixture PostgreSQL not ready")
        admin = Admin(database)
        if not admin.sql("SHOW server_version_num;").startswith("15"):
            raise StateError("fixture is not PG15")
        _verify_fixture_autovacuum(admin, source_restore=source_restore)
        admin.sql(f"CREATE ROLE {APP} LOGIN PASSWORD '{APP_PASSWORD}';")
        admin.sql(f"CREATE DATABASE {DATABASE};")
        maintenance_url = f"postgresql+psycopg://{ADMIN}:{ADMIN_PASSWORD}@{addresses['database']}:5432/{DATABASE}"
        for command in (["alembic", "-c", "/app/alembic.ini", "upgrade", "head"],
                        ["python", "-m", "app.seed"]):
            run(["run", "--rm", "--network", network, "--label", label,
                 "-e", "APP_ENV=test", "-e", "DATABASE_URL=" + maintenance_url, image, *command])
        grant_fixture_schema(admin)
        app_url = f"postgresql+psycopg://{APP}:{APP_PASSWORD}@{addresses['database']}:5432/{DATABASE}"
        env = ["-e", "APP_ENV=test", "-e", "DATABASE_URL=" + app_url,
               "-e", "SECRET_KEY=synthetic-fixture-key-not-for-production-12345"]
        front = start("frontend", "frontend", [image, "sleep", "1800"])
        backends = [start("backend", name, [*env, image]) for name in ("backend1", "backend2")]
        workers = [start("worker", name, [*env, image, "python", "-m", "app.worker"])
                   for name in ("worker1", "worker2")]
        for cid in backends:
            wait_until(lambda: probe(["exec", cid, "python", "-c",
                       "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)"])[0] == 0,
                       "backend health failed")
        nginx = start("nginx", "nginx", [
            "--mount", f"type=bind,source={conf},target=/etc/nginx/nginx.conf,readonly",
            "--mount", f"type=bind,source={edge},target=/etc/nginx/edge-maintenance,readonly",
            "nginx:1.28-alpine",
        ], extra=("--add-host", "backend:" + addresses["backend1"],
                  "--add-host", "frontend:" + addresses["frontend"]))

        def call(base_url, action, data):
            raw = run(["exec", front, "python", "-c", PLAYER_CLIENT.replace('"/api/', '"/'),
                       base_url, action, json.dumps(data)])
            return json.loads(raw)

        world = int(admin.sql("SELECT id FROM worlds WHERE name='Mundo 1';", DATABASE))
        players = []
        for index in (1, 2):
            url = "http://" + addresses[f"backend{index}"] + ":8000"
            username = f"g5_multiwriter_{index}"
            password = "G5-Multiwriter-Fixture-2026!"
            user = call(url, "register", {"username": username, "email": username + "@example.com",
                                          "password": password})["id"]
            token = admin.sql(f"SELECT verification_token FROM users WHERE id={int(user)};", DATABASE)
            call(url, "verify", {"token": token})
            login = call(url, "login", {"username": username, "password": password})["access_token"]
            if call(url, "socket", {"token": login, "user": user}) != {"socket": True}:
                raise StateError("authenticated socket not established")
            city = call(url, "join", {"world": world, "token": login})["starting_city_id"]
            queue = call(url, "upgrade", {"world": world, "city": city, "token": login,
                                           "building": "warehouse"})
            qid, level = int(queue["id"]), int(queue["target_level"])
            admin.sql(f"UPDATE building_queue SET finish_time=now()-interval '2 seconds' "
                      f"WHERE id={qid} AND city_id={int(city)};", DATABASE)
            wait_until(lambda: admin.sql(
                f"SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM building_queue WHERE id={qid}) "
                f"AND EXISTS (SELECT 1 FROM buildings WHERE city_id={int(city)} "
                f"AND name='warehouse' AND level={level}) THEN 1 ELSE 0 END;", DATABASE) == "1",
                "real worker did not consume queue")
            players.append((int(user), login, int(city), url, level))

        def message(url, action, token, data):
            return json.loads(run(["exec", front, "python", "-c", MESSAGE_CLIENT,
                                   url, action, token, json.dumps(data)]))

        sent = message(players[0][3], "send", players[0][1], {
            "receiver_id": players[1][0], "subject": "fixture", "content": "fixture",
        })
        mid = int(sent["id"])
        if admin.sql(f'SELECT "read" FROM messages WHERE id={mid};', DATABASE) != "f":
            raise StateError("unread control missing")
        message(players[1][3], "read", players[1][1], {"id": mid})
        if admin.sql(f'SELECT "read" FROM messages WHERE id={mid};', DATABASE) != "t":
            raise StateError("GET side effect not committed")

        client = subprocess.Popen(
            docker_command(["exec", "-i", front, "python", "-u", "-c", SOCKET_CLIENT,
                            "ws://" + addresses["nginx"] + "/socket.io/?EIO=4&transport=websocket",
                            players[0][1], str(players[0][0])]), env=docker_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        expect_line(client, "READY")
        records = inventory(project, image, [inspect_container(cid) for cid in backends + workers])
        receipt = str(state / "replicas.json")
        write_receipt(receipt, records)
        request = PreparationRequest(str(host), str(backups), "ci-" + uuid4().hex,
                                     "a" * 40, sha, project, DATABASE)
        port = Preparation(request, database, nginx, ids.copy(), admin, receipt, records, client, network)
        if in_flight:
            # Integration-only experiment. No change to the default #239 rehearsal.
            from ops.ci_g5_multiwriter_lifecycle import InFlightBuilding
            user, token, city, url, previous_level = players[0]
            queued = call(url, "upgrade", {"world": world, "city": city, "token": token,
                                          "building": "warehouse"})
            flight = InFlightBuilding(admin, database, int(city), int(queued["id"]),
                                      int(previous_level), int(queued["target_level"]),
                                      (addresses["worker1"], addresses["worker2"]))
            flight.start()
            port.in_flight = flight
        if source_restore:
            if exact_source_recovery:
                from ops.ci_g5_exact_source_recovery import rehearse_exact_source_recovery
                preserve_fixture = True
                rehearse_exact_source_recovery(
                    port, mid, flight, scenario=exact_recovery_scenario
                )
                preserve_fixture = exact_recovery_scenario in {
                    "restore-transaction-failure", "postcommit-mismatch", "fd-mismatch",
                }
            else:
                from ops.ci_g5_multiwriter_source_restore import rehearse_source_restore
                rehearse_source_restore(port, mid, flight)
            if checkout_sha() != sha:
                raise StateError("checkout changed during source restore")
            return
        manifest = G5Preparation().prepare(request, port)
        if manifest.phase is not Phase.PREPARED:
            raise StateError("PREPARED was not persisted")
        port.verify_drain()
        flight_result = flight.closed_result() if flight is not None else None
        with CutoverStore(str(host)).verify_restore_allowed(manifest.identity, str(backups)) as fd:
            with os.fdopen(os.dup(fd), "rb") as stream:
                archive = stream.read()
            binary(["exec", "-i", database, "pg_restore", "--list"], input=archive)
            admin.sql("CREATE DATABASE multiwriter_snapshot_probe;")
            binary(["exec", "-i", database, "pg_restore", "--exit-on-error",
                    "-U", ADMIN, "-d", "multiwriter_snapshot_probe"], input=archive)
        if admin.sql(f'SELECT "read" FROM messages WHERE id={mid};',
                     "multiwriter_snapshot_probe") != "t":
            raise StateError("snapshot lost committed GET side effect")
        if flight is not None:
            flight.assert_witness(flight_result, "multiwriter_snapshot_probe")
            print("actual worker transaction observed before SQL fence; "
                  + flight_result["outcome"] + "; snapshot matches closed source")
        for user, _, city, _, level in players:
            if flight is not None and city == flight.city:
                level = flight_result["state"]["level"]
            if admin.sql(
                f"SELECT count(*) FROM cities c JOIN buildings b ON b.city_id=c.id "
                f"WHERE c.id={city} AND c.owner_id={user} AND c.world_id={world} "
                f"AND b.name='warehouse' AND b.level={level};",
                "multiwriter_snapshot_probe",
            ) != "1":
                raise StateError("snapshot lost committed player or worker write")
        port.verify_drain()

        def assert_write_denied(address, username):
            if admin.sql(f"SELECT count(*) FROM users WHERE username='{username}';", DATABASE) != "0":
                raise StateError("write rejection control already exists")
            status = run(["exec", front, "python", "-c", DENIED_CLIENT,
                          "http://" + address + ":8000", username]).strip()
            if (not status.isdecimal() or int(status) < 400
                    or admin.sql(f"SELECT count(*) FROM users WHERE username='{username}';", DATABASE) != "0"):
                raise StateError("unapproved backend write was not rejected")
            port.sql.assert_closed()

        # A known original is deliberately restarted only after the closed snapshot.
        run(["start", backends[0]])
        try:
            wait_until(lambda: inspect_container(backends[0]).get("State", {}).get("Running") is True,
                       "restarted backend did not run")
            try:
                port.verify_drain()
            except StateError:
                pass
            else:
                raise StateError("restarted backend was not detected")
            port.edge.assert_closed()
            port.sql.assert_closed()
            code, _, error = probe(app_command(database, "SELECT 1;"))
            if code == 0 or not re.search(
                r"FATAL:.*(?:not permitted to log in|too many connections for database)", error
            ):
                raise StateError("restarted backend could reconnect as app")
            wait_until(lambda: probe(["exec", backends[0], "python", "-c",
                       "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)"])[0] == 0,
                       "restarted backend health failed")
            assert_write_denied(addresses["backend1"], "g5_restart_denied")
        finally:
            if inspect_container(backends[0]).get("Id") != backends[0]:
                raise StateError("restarted backend identity changed")
            run(["stop", "--time", "10", backends[0]])
        port.verify_drain()

        addresses["replacement"] = str(subnet.network_address + 20)
        replacement = start("backend", "replacement", [*env, image])
        try:
            try:
                port.verify_drain()
            except StateError:
                pass
            else:
                raise StateError("unauthorized added replica was not detected")
            port.edge.assert_closed()
            port.sql.assert_closed()
            wait_until(lambda: probe(["exec", replacement, "python", "-c",
                       "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)"])[0] == 0,
                       "added backend health failed")
            assert_write_denied(addresses["replacement"], "g5_added_denied")
        finally:
            row = inspect_container(replacement)
            if (row.get("Id") != replacement
                    or row.get("Config", {}).get("Labels", {}).get("medievol.g5.edge-fixture") != project):
                raise StateError("added replica identity changed")
            run(["rm", "--force", "--volumes", replacement])
            ids.remove(replacement)
        port.verify_drain()
        if checkout_sha() != sha:
            raise StateError("checkout changed during rehearsal")
        print(f"PREPARED; source={sha}; image={image}; snapshot={manifest.identity.backup_sha256}; "
              "snapshot player/GET/worker writes, restart and added-replica rejection; "
              "rollback NOT tested; NO-GO")
    finally:
        if flight is not None:
            flight.close()
        if client is not None and client.poll() is None:
            client.kill()
            client.wait(timeout=10)
        try:
            if creation_pending:
                raise StateError("container creation outcome is uncertain")
            if preserve_fixture:
                print(
                    f"source recovery failed; fixture retained; project={project}; "
                    f"workspace={root}",
                    file=sys.stderr,
                )
            elif network is not None:
                cleanup(project, network, ids)
            elif network_attempted and not preserve_fixture:
                raise StateError("network creation outcome is uncertain")
            if image is None and image_attempted and not preserve_fixture:
                raise StateError("image build outcome is uncertain")
            if image is not None and not preserve_fixture:
                row = image_inspect(tag)
                if (row.get("Id") != image
                        or row.get("Config", {}).get("Labels", {}).get("medievol.g5.edge-fixture") != project):
                    raise StateError("fixture image tag changed")
                run(["image", "rm", tag])
            clean = not preserve_fixture
        finally:
            if clean:
                shutil.rmtree(root)
            else:
                print(f"fixture cleanup uncertain; project={project}; workspace={root}", file=sys.stderr)


def main():
    if len(sys.argv) != 2:
        print("usage: python -m ops.ci_g5_actual_multiwriter WORKSPACE", file=sys.stderr)
        return 2
    run_case(sys.argv[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
