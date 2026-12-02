"""Disposable GitHub-hosted rehearsal of a provenance-bound 2+2 release pair."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from uuid import uuid4

from ops import ci_g5_release_transition as transition
from ops.ci_g5_actual_multiwriter import (
    assert_fenced, inventory, verify_receipt, write_receipt,
)
from ops.ci_g5_actual_reopen import (
    OriginalContainer, require_committed_receipt_locked,
)
from ops.g5_cutover_state import Phase, StateError


ROOT = Path(__file__).resolve().parents[1]
PREVIOUS_SHA = transition.PREVIOUS_SHA
PREVIOUS_REVISION = transition.PREVIOUS_REVISION
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}\Z")
_SERVICES = {"backend": 2, "worker": 2}
_IMAGE_META: dict[str, dict[str, str]] = {}


def release_pair(previous_sha, candidate_sha, previous_archive, candidate_archive,
                 previous_image, candidate_image):
    """Reject mutable, incomplete, or non-distinct source and image identities."""
    if (not isinstance(previous_sha, str) or not _SHA.fullmatch(previous_sha)
            or not isinstance(candidate_sha, str) or not _SHA.fullmatch(candidate_sha)
            or previous_sha == candidate_sha
            or not isinstance(previous_archive, str) or not _SHA256.fullmatch(previous_archive)
            or not isinstance(candidate_archive, str) or not _SHA256.fullmatch(candidate_archive)
            or previous_archive == candidate_archive
            or not isinstance(previous_image, str) or not _IMAGE_ID.fullmatch(previous_image)
            or not isinstance(candidate_image, str) or not _IMAGE_ID.fullmatch(candidate_image)
            or previous_image == candidate_image):
        raise StateError("release pair requires distinct immutable source archives and image IDs")
    return previous_sha, candidate_sha


def require_committed(phase):
    if phase is not Phase.COMMITTED_WRITERS_ALLOWED:
        raise StateError("candidate runtime or edge requires durable COMMITTED state")


def _direct_backend_call(image, network, address, action, payload):
    """Probe the selected backend, not the edge's /api rewrite route."""
    import ipaddress
    try:
        ip = ipaddress.IPv4Address(address)
    except (ValueError, TypeError):
        raise StateError("invalid direct backend address") from None
    if action not in {"register", "verify", "login", "join"}:
        raise StateError("unsupported direct backend action")
    script = transition.PLAYER_CLIENT.replace('"/api/', '"/')
    command = ["run", "--rm", "--network", network,
               "--label", "medievol.g5.edge-fixture=" + network,
               image, "python", "-c", script, f"http://{ip}:8000", action,
               json.dumps(payload, separators=(",", ":"))]
    try:
        result = json.loads(transition.run(command))
    except (ValueError, TypeError, RuntimeError) as error:
        raise StateError(f"direct backend {action} proof failed") from None
    if not isinstance(result, dict):
        raise StateError(f"direct backend {action} response was invalid")
    return result


def _secondary_backend_id(members, primary):
    ids = [cid for cid, service in members.items() if service == "backend" and cid != primary]
    if (members.get(primary) != "backend" or len(ids) != 1
            or not _CONTAINER_ID.fullmatch(ids[0])):
        raise StateError("secondary backend identity is ambiguous")
    return ids[0]


def _require_retained_writes(previously_verified, probe):
    if previously_verified and probe() is not True:
        raise StateError("confirmed candidate writes were lost during reclosure")
    return previously_verified


def _oom_policy_state(host):
    """Classify only this nonsecret field; never print raw Docker payloads."""
    if not isinstance(host, dict):
        return "invalid-host-config"
    if "OomKillDisable" not in host:
        return "absent"
    value = host["OomKillDisable"]
    if value is False:
        return "false"
    if value is True:
        return "true"
    if value is None:
        return "null"
    return "invalid-type"


def _require_explicit_oom_policy(row):
    # The raw identity gate remains unchanged. Docker may clear this
    # pointer when the kernel does not implement OOM-killer disabling.
    # Observe the exact state before considering any platform-specific
    # representation contract; null, absent and true are still rejected.
    observed = _oom_policy_state(row.get("HostConfig"))
    if observed != "false":
        raise StateError("explicit candidate OOM policy was not recorded: " + observed)


def _expected_candidate_original(original, status, cgroup_version):
    """Project the *expected* raw receipt, never normalize the observed row."""
    host = json.loads(original.host_config)
    _require_explicit_oom_policy({"HostConfig": host})
    if cgroup_version not in {"1", "2"} or status not in {"created", "running", "exited"}:
        raise StateError("unsupported candidate OOM platform or state")
    if cgroup_version == "2" and status != "created":
        # Hosted Docker 29.4.2 clears its unsupported OOM-disable pointer
        # on first start under cgroup v2. Observed on all four replicas.
        host["OomKillDisable"] = None
    return replace(original, host_config=json.dumps(
        host, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ))


def _cgroup_version():
    mode = transition.run(["info", "--format", "{{.CgroupVersion}}"]).strip()
    if mode not in {"1", "2"}:
        raise StateError("unsupported candidate cgroup version")
    return mode


def _expected_candidate_inventory(staged, originals, rows, cgroup_version):
    expected = {"version": staged["version"], "project": staged["project"],
                "replicas": {cid: dict(entry) for cid, entry in staged["replicas"].items()}}
    for row in rows:
        cid = row["Id"]
        if cid not in originals or cid not in expected["replicas"]:
            raise StateError("unexpected candidate replica")
        original = originals[cid]
        if hashlib.sha256(original.host_config.encode()).hexdigest() != staged["replicas"][cid]["host_config_sha256"]:
            raise StateError("candidate staged receipt changed")
        projected = _expected_candidate_original(
            original, row["State"]["Status"], cgroup_version,
        )
        expected["replicas"][cid]["host_config_sha256"] = hashlib.sha256(
            projected.host_config.encode()
        ).hexdigest()
    return expected


def _log_candidate_oom_transition(originals, rows, cgroup_version):
    mode = cgroup_version if cgroup_version in {"1", "2"} else "unknown"
    for cid, original in originals.items():
        before = _oom_policy_state(json.loads(original.host_config))
        after = _oom_policy_state(rows[cid].get("HostConfig"))
        print("candidate OOM policy service=" + original.service
              + " cgroup_version=" + mode + " before=" + before
              + " after=" + after, file=sys.stderr)


def _replica_drift(expected, actual):
    """Report fixed field names, never values, credentials or Docker payloads."""
    result = []
    for name in ("identity", "image", "service", "policy_name",
                 "policy_maximum_retry_count"):
        if getattr(expected, name) != getattr(actual, name):
            result.append(name)
    for name, allowed in (
        ("config", {"Hostname", "Domainname", "User", "AttachStdin", "AttachStdout",
                    "AttachStderr", "ExposedPorts", "Tty", "OpenStdin", "StdinOnce",
                    "Env", "Cmd", "Image", "Volumes", "WorkingDir", "Entrypoint",
                    "Labels", "StopSignal", "Healthcheck", "MacAddress"}),
        ("host_config", {"Binds", "Mounts", "NetworkMode", "PortBindings",
                         "AutoRemove", "Runtime", "CgroupnsMode", "IpcMode",
                         "ShmSize", "MaskedPaths", "ReadonlyPaths", "SecurityOpt",
                         "ConsoleSize", "LogConfig", "Privileged", "CapAdd",
                         "CapDrop", "Init", "Isolation", "Dns", "ExtraHosts",
                         "CgroupParent", "CpuShares", "Memory", "NanoCpus", "BlkioWeight",
                         "BlkioWeightDevice", "BlkioDeviceReadBps", "BlkioDeviceWriteBps",
                         "BlkioDeviceReadIOps", "BlkioDeviceWriteIOps", "CpuPeriod",
                         "CpuQuota", "CpuRealtimePeriod", "CpuRealtimeRuntime", "CpusetCpus",
                         "CpusetMems", "Devices", "DeviceCgroupRules", "DeviceRequests",
                         "MemoryReservation", "MemorySwap", "MemorySwappiness", "OomKillDisable",
                         "PidsLimit", "Ulimits", "CpuCount", "CpuPercent", "IOMaximumIOps",
                         "IOMaximumBandwidth", "ContainerIDFile", "VolumeDriver", "VolumesFrom",
                         "Cgroup", "GroupAdd", "Links", "OomScoreAdj", "PidMode",
                         "PublishAllPorts", "ReadonlyRootfs", "DnsOptions", "DnsSearch",
                         "UTSMode", "UsernsMode", "Sysctls", "Tmpfs", "StorageOpt",
                         "Annotations", "KernelMemory", "KernelMemoryTCP", "SecurityOpt",
                         "LogDriver", "Resources", "RuntimeArgs"}),
    ):
        old, new = json.loads(getattr(expected, name)), json.loads(getattr(actual, name))
        changed = {key for key in old.keys() | new.keys()
                   if key not in old or key not in new or old[key] != new[key]}
        result.extend(name + "." + key for key in sorted(changed & allowed))
        if changed - allowed:
            result.append(name + ".other")
    return result


def _validate_inventory(project, image_id, rows, *, running):
    if (not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project)
            or not isinstance(image_id, str) or not _IMAGE_ID.fullmatch(image_id)
            or not isinstance(rows, (list, tuple))):
        raise StateError("invalid release replica inventory")
    counts = dict.fromkeys(_SERVICES, 0)
    entries = {}
    for row in rows:
        if not isinstance(row, dict):
            raise StateError("invalid release replica inspection")
        identity = row.get("Id")
        config = row.get("Config")
        labels = config.get("Labels") if isinstance(config, dict) else None
        service = labels.get("com.docker.compose.service") if isinstance(labels, dict) else None
        if (not isinstance(identity, str) or not _CONTAINER_ID.fullmatch(identity)
                or identity in entries or service not in counts
                or labels.get("com.docker.compose.project") != project
                or row.get("Image") != image_id):
            raise StateError("release replica identity, service, project, or image mismatch")
        state = row.get("State")
        expected_status = "running" if running else ("created", "exited")
        if (not isinstance(state, dict)
                or (state.get("Status") != "running" if running
                    else state.get("Status") not in expected_status)
                or state.get("Running") is not running
                or state.get("Paused") is not False
                or state.get("Restarting") is not False):
            raise StateError("release replica state mismatch")
        item = OriginalContainer.capture(row, project, service)
        counts[service] += 1
        entries[identity] = {
            "service": service,
            "image": image_id,
            "config_sha256": hashlib.sha256(item.config.encode()).hexdigest(),
            "host_config_sha256": hashlib.sha256(item.host_config.encode()).hexdigest(),
            "restart": {
                "name": item.policy_name,
                "maximum_retry_count": item.policy_maximum_retry_count,
            },
        }
    if counts != _SERVICES:
        raise StateError("release must contain exactly two backends and two workers")
    return {"version": 1, "project": project, "replicas": dict(sorted(entries.items()))}


def _image_identity(row, sha, archive_sha256, runtime_sha256):
    if not isinstance(row, dict):
        raise StateError("release image inspection unavailable")
    image_id = row.get("Id")
    config = row.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    if (not isinstance(image_id, str) or not _IMAGE_ID.fullmatch(image_id)
            or not isinstance(labels, dict)
            or labels.get("org.opencontainers.image.revision") != sha
            or labels.get("medievol.g5.source-sha") != sha
            or labels.get("medievol.g5.archive-sha256") != archive_sha256
            or labels.get("medievol.g5.runtime-config-sha256") != runtime_sha256
            or labels.get("medievol.g5.scope") != "github-ci-disposable"):
        raise StateError("release image provenance mismatch")
    return image_id


def _git(repo, *args, timeout=60):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, timeout=timeout, check=False,
    )
    if result.returncode:
        raise StateError("required immutable release source is unavailable")
    return result.stdout


def _extract_archive(archive, target):
    target.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
        members = bundle.getmembers()
        for member in members:
            path = PurePosixPath(member.name)
            if (path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts)
                    or not (member.isdir() or member.isfile())):
                raise StateError("unsafe or unsupported Git archive entry")
            output = target.joinpath(*path.parts)
            if member.isdir():
                output.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = bundle.extractfile(member)
            if source is None:
                raise StateError("Git archive file could not be read")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(output, flags, 0o600)
            with os.fdopen(fd, "wb") as stream:
                shutil.copyfileobj(source, stream)


def _build_archive_image(repo, sha, tag, _worktree_context, base_reference):
    archive = _git(repo, "archive", "--format=tar", sha, "batalla_medieval_backend",
                   timeout=120)
    archive_sha = hashlib.sha256(archive).hexdigest()
    runtime = json.dumps({
        "app_env": "test", "database_role": "game_app", "replicas": _SERVICES,
        "restart": "no", "network": "internal", "secret": "synthetic-only",
    }, sort_keys=True, separators=(",", ":")).encode()
    runtime_sha = hashlib.sha256(runtime).hexdigest()
    root = Path(tempfile.mkdtemp(prefix="g5-release-archive-"))
    try:
        extracted = root / "source"
        _extract_archive(archive, extracted)
        context = extracted / "batalla_medieval_backend"
        dockerfile = context / "Dockerfile"
        expected = _git(repo, "show", f"{sha}:batalla_medieval_backend/Dockerfile")
        original = dockerfile.read_bytes()
        if original != expected:
            raise StateError("release Dockerfile differs from immutable Git archive")
        dockerfile_sha = hashlib.sha256(original).hexdigest()
        pinned, count = re.subn(
            rb"(?m)^([ \t]*FROM[ \t]+)python:3\.11-slim([ \t]*)$",
            lambda match: match.group(1) + base_reference.encode("ascii") + match.group(2),
            original,
        )
        if count != 1:
            raise StateError("release source must use the expected single pinned Python base")
        dockerfile.write_bytes(pinned)
        iid_file = root / "image-id"
        env = transition.os.environ.copy()
        for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY",
                    "DOCKER_CERT_PATH"):
            env.pop(key, None)
        command = [
            "docker", "--host", "unix:///var/run/docker.sock", "build",
            "--tag", tag, "--iidfile", str(iid_file), "--pull=false",
            "--label", "org.opencontainers.image.revision=" + sha,
            "--label", "medievol.g5.source-sha=" + sha,
            "--label", "medievol.g5.archive-sha256=" + archive_sha,
            "--label", "medievol.g5.runtime-config-sha256=" + runtime_sha,
            "--label", "medievol.g5.scope=github-ci-disposable",
            "--label", "medievol.g5.base-image-ref=" + base_reference,
            "--label", "medievol.g5.dockerfile-sha256=" + dockerfile_sha,
            str(context),
        ]
        result = subprocess.run(command, env=env, capture_output=True, timeout=1200, check=False)
        if result.returncode:
            raise StateError("immutable archive image build failed")
        image_id = iid_file.read_text().strip()
        row = transition._image(tag)
        if (_image_identity(row, sha, archive_sha, runtime_sha) != image_id
                or row.get("Id") != image_id
                or row.get("Config", {}).get("Labels", {}).get(
                    "medievol.g5.base-image-ref") != base_reference
                or row.get("Config", {}).get("Labels", {}).get(
                    "medievol.g5.dockerfile-sha256") != dockerfile_sha):
            raise StateError("built image ID or archive provenance changed")
        base_layers = transition._image(base_reference).get("RootFS", {}).get("Layers")
        image_layers = row.get("RootFS", {}).get("Layers")
        if (not isinstance(base_layers, list) or not base_layers
                or not isinstance(image_layers, list)
                or image_layers[:len(base_layers)] != base_layers):
            raise StateError("image did not use the digest-pinned base")
        _IMAGE_META[image_id] = {
            "sha": sha, "archive_sha256": archive_sha, "runtime_sha256": runtime_sha,
            "dockerfile_sha256": dockerfile_sha, "base_reference": base_reference,
        }
        return image_id, base_reference, dockerfile_sha
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _pair_container(owner, compose_project, network, service, image, suffix, database_address):
    name = f"{compose_project}-pair-{service}-{suffix}"
    command = [
        "create", "--name", name, "--network", network,
        "--network-alias", name,
        "--label", "medievol.g5.edge-fixture=" + owner,
        "--label", "com.docker.compose.project=" + compose_project,
        "--label", "com.docker.compose.service=" + service,
        "--restart=no", "--oom-kill-disable=false",
        "-e", "APP_ENV=test",
        "-e", "DATABASE_URL=" + (
            f"postgresql+psycopg://{transition.APP}:{transition.APP_PASSWORD}"
            f"@{database_address}:5432/{transition.DATABASE}"
        ),
        "-e", "SECRET_KEY=" + transition._TEST_SECRET,
        image,
    ]
    if service == "worker":
        command.extend(["python", "-m", "app.worker"])
    identity = transition.run(command).strip()
    if not _CONTAINER_ID.fullmatch(identity):
        raise StateError("second release replica identity unavailable")
    return identity


def _service_rows(project, *, strict=False):
    ids = transition.run([
        "ps", "--all", "--no-trunc", "--filter",
        "label=com.docker.compose.project=" + project, "--format", "{{.ID}}",
    ]).splitlines()
    if len(ids) != len(set(ids)) or any(not _CONTAINER_ID.fullmatch(item) for item in ids):
        raise StateError("release project container inventory is malformed")
    rows = []
    for identity in ids:
        row = transition._container(identity)
        if row.get("Id") != identity:
            raise StateError("release project container identity changed")
        service = row.get("Config", {}).get("Labels", {}).get(
            "com.docker.compose.service")
        if strict and service not in _SERVICES:
            raise StateError("unexpected service in candidate release project")
        if service in _SERVICES:
            rows.append(row)
    return rows


def _require_service_ids(project, expected, *, strict=False):
    rows = _service_rows(project, strict=strict)
    observed = {row["Id"] for row in rows}
    if observed != set(expected):
        raise StateError("unexpected backend or worker replica identity")
    return rows


def _pair_write(path, payload):
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    data = json.dumps(
        {"payload": payload, "sha256": hashlib.sha256(body).hexdigest()},
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode() + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return data


def _pair_verify(path, expected):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise StateError("unsafe release-pair receipt")
            chunks = []
            while sum(map(len, chunks)) <= 4 * 1024 * 1024:
                block = os.read(fd, 65536)
                if not block:
                    break
                chunks.append(block)
            raw = b"".join(chunks)
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise StateError("release-pair receipt was replaced")
            if len(raw) > 4 * 1024 * 1024:
                raise StateError("release-pair receipt exceeded its bound")
            envelope = json.loads(raw)
            payload = envelope["payload"]
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                   allow_nan=False).encode()
            if (payload != expected or raw != json.dumps(
                    {"payload": expected, "sha256": hashlib.sha256(canonical).hexdigest()},
                    sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode() + b"\n"):
                raise StateError("release-pair receipt mismatch")
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError, TypeError):
        raise StateError("release-pair receipt unavailable or malformed") from None


class PairTransitionPort(transition.TransitionPort):
    """Existing supervised lifecycle with an additional exact 2+2 release receipt."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.previous_pair = {
            self.previous: "backend", self.previous_worker: "worker",
        }
        self.candidate_pair = {}
        self.candidate_originals = {}
        self.pair_root = self.root / "host" / ".ops-state"
        self.previous_pair_receipt = self.pair_root / "release-pair-previous.json"
        self.previous_writer_receipt = self.pair_root / "release-pair-writers.json"
        self.candidate_pair_receipt = self.pair_root / "release-pair-candidate.json"
        self.candidate_receipt_payload = None
        self.candidate_secondary_user = None
        self._postcommit_write_proof = False
        self._candidate_queue = None
        self._reopen_stage = "before-reopen"

        old_image = self.images["previous"]
        second_backend = _pair_container(
            self.project, self.project, self.project, "backend", old_image, "secondary",
            self.database_address,
        )
        second_worker = _pair_container(
            self.project, self.project, self.project, "worker", old_image, "secondary",
            self.database_address,
        )
        self.previous_pair.update({second_backend: "backend", second_worker: "worker"})
        for cid in (second_backend, second_worker):
            transition.run(["start", cid])
        for cid in (second_backend, self.previous):
            transition.wait_until(
                lambda item=cid: transition.probe([
                    "exec", item, "python", "-c",
                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)",
                ])[0] == 0,
                "historical 2+2 backend health failed",
            )
        player = self._prove_second_previous_backend(second_backend)
        self._prove_second_previous_worker(second_worker, player)
        previous_payload = self._release_payload("previous", old_image, self.previous_pair)
        self.previous_pair_payload = previous_payload
        _pair_write(self.previous_pair_receipt, previous_payload)
        writer_inventory = inventory(
            self.project, old_image,
            [transition._container(cid) for cid in self.previous_pair],
        )
        write_receipt(self.previous_writer_receipt, writer_inventory)
        self.previous_writer_inventory = writer_inventory
        self._require_previous_pair()
        self.evidence.append("historical_2x2_release_observed",
                             previous_sha=PREVIOUS_SHA, previous_image_id=old_image,
                             archive_sha256=_IMAGE_META[old_image]["archive_sha256"])

    def _prove_second_previous_backend(self, backend):
        username = "g5_pair_previous_" + uuid4().hex[:12]
        payload = {"username": username, "email": username + "@example.com",
                   "password": "G5-Pair-Previous-2026!"}
        _direct_backend_call(
            self.images["previous"], self.project,
            transition._container_ip(backend, self.project), "register", payload,
        )
        if self.admin.sql(
                f"SELECT count(*) FROM users WHERE username='{username}';", transition.DATABASE,
        ) != "1":
            raise StateError("secondary historical backend write was not committed")
        verify = self.admin.sql(
            f"SELECT verification_token FROM users WHERE username='{username}';",
            transition.DATABASE,
        )
        address = transition._container_ip(backend, self.project)
        _direct_backend_call(
            self.images["previous"], self.project, address, "verify", {"token": verify},
        )
        access = _direct_backend_call(
            self.images["previous"], self.project, address, "login",
            {"username": username, "password": payload["password"]},
        ).get("access_token")
        if not isinstance(access, str) or not access:
            raise StateError("secondary historical backend authentication failed")
        return {"user": int(self.admin.sql(
            f"SELECT id FROM users WHERE username='{username}';", transition.DATABASE,
        )), "token": access}

    def _prove_second_previous_worker(self, worker, player):
        row = transition._container(worker)
        if row.get("State", {}).get("Running") is not True:
            raise StateError("secondary historical worker is not running")
        world_id = int(self.admin.sql(
            "SELECT id FROM worlds WHERE name='Mundo 1';", transition.DATABASE,
        ))
        _direct_backend_call(
            self.images["previous"], self.project,
            transition._container_ip(_secondary_backend_id(self.previous_pair, self.previous),
                                     self.project),
            "join", {"world": world_id, "token": player["token"]},
        )
        user_id = player["user"]
        transition.run(["pause", self.previous_worker])
        try:
            _queue_id, _level = transition._prove_queue(
                self.images["previous"], self.project, self.nginx_address,
                self.admin, user_id, world_id, player["token"],
            )
        finally:
            transition.run(["unpause", self.previous_worker])

    def _release_payload(self, kind, image_id, members):
        metadata = _IMAGE_META.get(image_id)
        if not isinstance(metadata, dict):
            raise StateError("release archive identity was not recorded")
        project = self.project if kind == "previous" else self.project + "-candidate"
        rows = [transition._container(cid) for cid in members]
        inventory_payload = _validate_inventory(
            project, image_id, rows, running=(kind == "previous"),
        )
        return {
            "version": 1,
            "release": kind,
            "source_sha": metadata["sha"],
            "archive_sha256": metadata["archive_sha256"],
            "image_id": image_id,
            "runtime_config_sha256": metadata["runtime_sha256"],
            "dockerfile_sha256": metadata["dockerfile_sha256"],
            "base_image": metadata["base_reference"],
            "inventory": inventory_payload,
        }

    def _require_previous_pair(self):
        _pair_verify(self.previous_pair_receipt, self.previous_pair_payload)
        rows = _require_service_ids(self.project, self.previous_pair)
        verify_receipt(self.previous_writer_receipt, self.previous_writer_inventory)
        states = [row.get("State", {}) for row in rows]
        if all(state.get("Running") is True for state in states):
            records = inventory(self.project, self.images["previous"], rows)
            if records != self.previous_writer_inventory:
                raise StateError("historical writer receipt changed")
        elif all(state.get("Running") is False for state in states):
            assert_fenced(self.previous_writer_inventory, rows)
        else:
            raise StateError("historical 2+2 writers are in a mixed state")

    def close_admission(self):
        self._require_previous_pair()
        return super().close_admission()

    def fence_database_writes(self):
        self._require_previous_pair()
        return super().fence_database_writes()

    def stop_writers(self):
        self._require_previous_pair()
        return super().stop_writers()

    def verify_drain(self):
        result = super().verify_drain()
        self._require_previous_pair()
        if self.candidate_pair:
            self._require_candidate_pair()
        return result

    def _create_candidate(self, image_id):
        self.candidate_cgroup_version = _cgroup_version()
        super()._create_candidate(image_id, pin_oom_policy=True)
        for service in ("backend", "worker"):
            cid = _pair_container(
                self.project, self.project + "-candidate", self.project, service, image_id,
                "secondary", self.database_address,
            )
            self.candidate_pair[cid] = service
        all_candidate = {
            self.candidate_id: "backend",
            self.candidate_worker: "worker",
            **self.candidate_pair,
        }
        if len(all_candidate) != 4:
            raise StateError("candidate replica identities are not unique")
        rows = [transition._container(cid) for cid in all_candidate]
        for row in rows:
            _require_explicit_oom_policy(row)
        payload = _validate_inventory(
            self.project + "-candidate", image_id, rows, running=False,
        )
        self.candidate_originals = {
            cid: OriginalContainer.capture(transition._container(cid),
                                           self.project + "-candidate", service)
            for cid, service in all_candidate.items()
        }
        self.candidate_receipt_payload = self._release_payload(
            "candidate", image_id, all_candidate,
        )
        if self.candidate_receipt_payload["inventory"] != payload:
            raise StateError("candidate inventory changed during receipt creation")
        self._require_candidate_pair()

    def _require_candidate_pair(self):
        if not self.candidate_pair or self.candidate_receipt_payload is None:
            raise StateError("candidate 2+2 identities are incomplete")
        expected = {
            self.candidate_id: "backend", self.candidate_worker: "worker",
            **self.candidate_pair,
        }
        if len(expected) != 4:
            raise StateError("duplicate candidate replica identity")
        rows = _require_service_ids(self.project + "-candidate", expected, strict=True)
        states = [row.get("State", {}) for row in rows]
        if all(state.get("Running") is True for state in states):
            live = _validate_inventory(
                self.project + "-candidate", self.images["candidate"], rows, running=True,
            )
        elif all(state.get("Running") is False for state in states):
            live = _validate_inventory(
                self.project + "-candidate", self.images["candidate"], rows, running=False,
            )
        else:
            raise StateError("candidate 2+2 replicas are in a mixed state")
        if _cgroup_version() != self.candidate_cgroup_version:
            raise StateError("candidate cgroup version changed")
        projected = _expected_candidate_inventory(
            self.candidate_receipt_payload["inventory"], self.candidate_originals,
            rows, self.candidate_cgroup_version,
        )
        if live != projected:
            for row in rows:
                cid = row["Id"]
                original = _expected_candidate_original(
                    self.candidate_originals[cid], row["State"]["Status"],
                    self.candidate_cgroup_version,
                )
                actual = OriginalContainer.capture(row, self.project + "-candidate",
                                                   original.service)
                drift = _replica_drift(original, actual)
                if drift:
                    print("candidate inventory drift service=" + original.service
                          + " fields=" + ",".join(drift), file=sys.stderr)
            raise StateError("candidate replica inventory changed")

    def verify_candidate_readonly(self, identity):
        result = super().verify_candidate_readonly(identity)
        if result is not True:
            return False
        self._require_candidate_pair()
        previous_meta = _IMAGE_META[self.images["previous"]]
        candidate_meta = _IMAGE_META[self.images["candidate"]]
        release_pair(
            identity.previous_sha, identity.candidate_sha,
            previous_meta["archive_sha256"], candidate_meta["archive_sha256"],
            self.images["previous"], self.images["candidate"],
        )
        return True

    def publish_candidate(self, identity):
        self._require_candidate_pair()
        super().publish_candidate(identity)
        payload = {
            "operation_id": identity.operation_id,
            "previous_sha": identity.previous_sha,
            "candidate_sha": identity.candidate_sha,
            "previous_image_id": self.images["previous"],
            "candidate_image_id": self.images["candidate"],
            "previous_archive_sha256": _IMAGE_META[self.images["previous"]]["archive_sha256"],
            "candidate_archive_sha256": _IMAGE_META[self.images["candidate"]]["archive_sha256"],
            "previous_replicas": sorted(self.previous_pair),
            "candidate_replicas": sorted(
                [self.candidate_id, self.candidate_worker, *self.candidate_pair]
            ),
            "candidate_cgroup_version": self.candidate_cgroup_version,
            "candidate_staged_receipt_sha256": hashlib.sha256(json.dumps(
                self.candidate_receipt_payload, sort_keys=True, separators=(",", ":"),
                allow_nan=False,
            ).encode()).hexdigest(),
            "network_id": self.network_id,
            "database": transition.DATABASE,
        }
        _pair_write(self.candidate_pair_receipt, payload)
        self.pair_release_payload = payload
        self._require_release_pair(identity)

    def _require_release_receipt(self, identity):
        super()._require_release_receipt(identity)
        self._require_release_pair(identity)

    def _require_release_pair(self, identity):
        payload = self.pair_release_payload
        if (payload["previous_sha"] != identity.previous_sha
                or payload["candidate_sha"] != identity.candidate_sha
                or payload["previous_image_id"] != self.images["previous"]
                or payload["candidate_image_id"] != self.images["candidate"]
                or payload["network_id"] != self.network_id
                or payload["candidate_cgroup_version"] != self.candidate_cgroup_version
                or payload["candidate_staged_receipt_sha256"] != hashlib.sha256(json.dumps(
                    self.candidate_receipt_payload, sort_keys=True, separators=(",", ":"),
                    allow_nan=False,
                ).encode()).hexdigest()):
            raise StateError("release pair publication identity mismatch")
        _pair_verify(self.candidate_pair_receipt, payload)
        self._require_previous_pair()
        self._require_candidate_pair()

    def _candidate_running(self, cid, service):
        row = transition._container(cid)
        if _cgroup_version() != self.candidate_cgroup_version:
            raise StateError("candidate cgroup version changed")
        expected = _expected_candidate_original(
            self.candidate_originals[cid], "running", self.candidate_cgroup_version,
        )
        actual = OriginalContainer.capture(row, self.project + "-candidate", service)
        state = row.get("State", {})
        networks = row.get("NetworkSettings", {}).get("Networks")
        failures = _replica_drift(expected, actual)
        if expected != actual and not failures:
            failures.append("encoded-configuration")
        if actual.policy_name != "no" or actual.policy_maximum_retry_count != 0:
            failures.append("restart-policy")
        if row.get("HostConfig", {}).get("PortBindings") not in (None, {}):
            failures.append("port-bindings")
        if row.get("HostConfig", {}).get("NetworkMode") != self.project:
            failures.append("network-mode")
        if (not isinstance(networks, dict) or set(networks) != {self.project}
                or not isinstance(networks.get(self.project), dict)
                or networks[self.project].get("NetworkID") != self.network_id):
            failures.append("network-id")
        if (state.get("Running") is not True or state.get("Paused") is not False
                or state.get("Restarting") is not False or state.get("Status") != "running"):
            failures.append("runtime-state")
        if failures:
            print("candidate start verification service=" + service
                  + " fields=" + ",".join(failures), file=sys.stderr)
            raise StateError("candidate replica identity or runtime changed")
        return True

    def _reopen_candidate(self, identity):
        self._reopen_stage = "closed-barrier"
        self.evidence.append("candidate_2x2_reopen_started")
        self.verify_drain()
        self._require_release_receipt(identity)
        require_committed_receipt_locked(self.store, identity)
        if not all(
            self._candidate_container(cid, stopped=True)
            for cid in (self.candidate_id, self.candidate_worker)
        ):
            raise StateError("candidate primary identity changed before activation")
        for cid in self.candidate_pair:
            row = transition._container(cid)
            if row.get("State", {}).get("Status") != "created":
                raise StateError("secondary candidate started before COMMITTED")

        self._reopen_stage = "sql-reopen"
        self.admin.execute_committed(
            f'ALTER DATABASE "{transition.DATABASE}" CONNECTION LIMIT '
            f'{self.original_db.connection_limit};'
        )
        transition._require_inventory(
            self.admin, self.evidence, fenced=True,
            reopening_limit=self.original_db.connection_limit,
        )
        self.admin.execute_committed(f'ALTER ROLE "{transition.APP}" LOGIN;')
        transition._require_inventory(self.admin, self.evidence, fenced=False)

        if self.scenario == "replace":
            # Move the injected failure after authenticated HTTP and worker
            # commits; run the inherited successful path without its earlier
            # pre-start injection.
            scenario = self.scenario
            self.scenario = "success"
        else:
            scenario = None
        try:
            self._reopen_stage = "candidate-start"
            for cid in (self.candidate_id, self.candidate_worker, *self.candidate_pair):
                if transition._container(cid)["State"].get("Running") is not True:
                    transition.run(["start", cid])
            services = {
                self.candidate_id: "backend",
                self.candidate_worker: "worker",
                **self.candidate_pair,
            }
            # Sample all four exact identities before strict checks; the
            # platform is pinned by the pre-start receipt.
            cgroup_version = _cgroup_version()
            if cgroup_version != self.candidate_cgroup_version:
                raise StateError("candidate cgroup version changed")
            _log_candidate_oom_transition(
                self.candidate_originals,
                {cid: transition._container(cid) for cid in services},
                cgroup_version,
            )
            if not all(self._candidate_running(cid, service)
                       for cid, service in services.items()):
                raise StateError("candidate 2+2 replicas failed identity verification")
            for cid in (self.candidate_id, *[
                    key for key, value in self.candidate_pair.items() if value == "backend"]):
                transition.wait_until(
                    lambda item=cid: transition.probe([
                        "exec", item, "python", "-c",
                        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)",
                    ])[0] == 0,
                    "candidate backend health failed",
                )
            self.candidate_address = transition._container_ip(self.candidate_id, self.project)
            self._check_old_stopped()
            if any(transition._container(cid)["State"].get("Running") is not False
                   for cid in self.previous_pair):
                raise StateError("historical release was restarted during replacement")
            self._reopen_stage = "edge-route"
            self._route_nginx_to_candidate()
            transition._require_inventory(self.admin, self.evidence, fenced=False)
            self._open_edge()
            transition._api_version(
                self.images["candidate"], self.project, self.nginx_address, 401,
            )
            transition._app_call(
                self.images["candidate"], self.project, self.nginx_address,
                "socket", {"token": self.access_token, "user": self.user_id},
            )
            self._reopen_stage = "secondary-backend"
            self._prove_second_candidate_backend()
            self._reopen_stage = "secondary-worker"
            secondary_worker = next(
                cid for cid, service in self.candidate_pair.items() if service == "worker"
            )
            primary_worker = self.candidate_worker
            transition.run(["pause", primary_worker])
            try:
                queue_id, level = transition._prove_queue(
                    self.images["candidate"], self.project, self.nginx_address,
                    self.admin, self.user_id, self.world_id, self.access_token,
                )
                self._candidate_queue = (queue_id, level)
                self.player_worker_verified = True
            finally:
                transition.run(["unpause", primary_worker])
            self._reopen_stage = "committed-write-verification"
            self._postcommit_write_proof = self._candidate_writes_persisted()
            if not self._postcommit_write_proof:
                raise StateError("postcommit candidate writes were not durable")
            self.evidence.append(
                "candidate_2x2_http_worker_verified",
                candidate_replicas=sorted(
                    [self.candidate_id, self.candidate_worker, *self.candidate_pair]
                ),
                secondary_worker=secondary_worker,
            )
            self._reopen_stage = "final-inventory"
            transition._require_inventory(self.admin, self.evidence, fenced=False)
            self._reopen_stage = "verified"
        finally:
            if scenario is not None:
                self.scenario = scenario
        if scenario == "replace":
            transition._inject_scenario_fault(
                self.evidence, "replace", "candidate-replacement",
                migration_started=True,
            )

    def _prove_second_candidate_backend(self):
        backend = next(cid for cid, service in self.candidate_pair.items()
                       if service == "backend")
        username = "g5_pair_candidate_" + uuid4().hex[:12]
        payload = {"username": username, "email": username + "@example.com",
                   "password": "G5-Pair-Candidate-2026!"}
        _direct_backend_call(
            self.images["candidate"], self.project,
            transition._container_ip(backend, self.project), "register", payload,
        )
        count = self.admin.sql(
            f"SELECT count(*) FROM users WHERE username='{username}';", transition.DATABASE,
        )
        if count != "1":
            raise StateError("secondary candidate backend HTTP write did not persist")
        verification = self.admin.sql(
            f"SELECT verification_token FROM users WHERE username='{username}';",
            transition.DATABASE,
        )
        address = transition._container_ip(backend, self.project)
        _direct_backend_call(
            self.images["candidate"], self.project, address, "verify",
            {"token": verification},
        )
        login = _direct_backend_call(
            self.images["candidate"], self.project, address, "login",
            {"username": username, "password": payload["password"]},
        ).get("access_token")
        if not isinstance(login, str) or not login:
            raise StateError("secondary candidate backend authentication failed")
        _direct_backend_call(
            self.images["candidate"], self.project, address, "join",
            {"world": self.world_id, "token": login},
        )
        self.candidate_secondary_user = username

    def _candidate_writes_persisted(self):
        if not self.candidate_secondary_user or not self.player_worker_verified:
            return False
        evidence = self._candidate_queue
        if (not isinstance(evidence, tuple) or len(evidence) != 2
                or any(type(value) is not int or value <= 0 for value in evidence)):
            return False
        queue_id, level = evidence
        if self.admin.sql(
                f"SELECT count(*) FROM users u JOIN cities c ON c.owner_id=u.id "
                f"WHERE u.username='{self.candidate_secondary_user}' AND u.is_verified "
                f"AND c.world_id={self.world_id};", transition.DATABASE,
        ) != "1":
            return False
        return self.admin.sql(
            f"SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM building_queue WHERE id={queue_id}) "
            f"AND (SELECT count(*) FROM cities c JOIN buildings b ON b.city_id=c.id "
            f"WHERE c.owner_id={self.user_id} AND c.world_id={self.world_id} "
            f"AND b.name='warehouse' AND b.level={level})=1 THEN 1 ELSE 0 END;",
            transition.DATABASE,
        ) == "1"

    def _restrict_after_failure(self):
        failures = []
        active_error = sys.exc_info()[1]
        # Fixed labels and exception classes only, never SQL/HTTP arguments.
        print("release-pair reclosure stage=" + self._reopen_stage
              + " error_type=" + type(active_error).__name__, file=sys.stderr)

        def attempt(name, action):
            try:
                action()
            except BaseException as exc:
                failures.append(name + ":" + type(exc).__name__)

        attempt("edge.close", self.edge.close)
        attempt("database.limit", lambda: self.admin.execute_committed(
            f'ALTER DATABASE "{transition.DATABASE}" CONNECTION LIMIT 0;'))
        attempt("role.nologin", lambda: self.admin.execute_committed(
            f'ALTER ROLE "{transition.APP}" NOLOGIN;'))
        attempt("database.terminate", lambda: self.admin.execute_committed(
            f"SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
            f"WHERE datname='{transition.DATABASE}' AND pid<>pg_backend_pid();"))
        writers = set(self.previous_pair)
        writers.update((self.candidate_id, self.candidate_worker))
        writers.update(self.candidate_pair)
        valid_writers = {cid for cid in writers
                         if isinstance(cid, str) and _CONTAINER_ID.fullmatch(cid)}
        if writers != valid_writers:
            failures.append("writer.invalid_identity")
        for cid in sorted(valid_writers):
            attempt("writer.disable_restart", lambda item=cid: transition.run(["update", "--restart=no", item]))
        for cid in sorted(valid_writers):
            try:
                running = transition._container(cid).get("State", {}).get("Running") is True
            except BaseException as exc:
                failures.append("writer.inspect:" + type(exc).__name__)
                running = True
            if running:
                attempt("writer.stop", lambda item=cid: transition.run(["stop", "--time", "10", item]))
        attempt("edge.verify", self.edge.assert_closed)
        attempt("database.verify", self.sql.assert_closed)
        for cid in sorted(valid_writers):
            try:
                row = transition._container(cid)
                state = row.get("State", {})
                if (state.get("Running") is not False
                        or state.get("Status") not in {"created", "exited"}
                        or row.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") != "no"):
                    failures.append("writer.state")
            except BaseException as exc:
                failures.append("writer.verify:" + type(exc).__name__)
        try:
            if (self.admin.sql(
                    f"SELECT datconnlimit FROM pg_database WHERE datname='{transition.DATABASE}';",
                    "postgres") != "0"
                    or self.admin.sql(
                    f"SELECT rolcanlogin FROM pg_roles WHERE rolname='{transition.APP}';",
                    "postgres") != "f"):
                failures.append("database.attributes")
        except BaseException as exc:
            failures.append("database.attributes:" + type(exc).__name__)
        if self.candidate_pair:
            try:
                if self.candidate_pair_receipt.exists() and hasattr(self, "pair_release_payload"):
                    _pair_verify(self.candidate_pair_receipt, self.pair_release_payload)
                    if (self.pair_release_payload["candidate_image_id"]
                            != self.images["candidate"]
                            or self.pair_release_payload["previous_image_id"]
                            != self.images["previous"]):
                        raise StateError("release pair publication identity changed")
            except BaseException as exc:
                failures.append("publication.verify:" + type(exc).__name__)
            attempt("previous.inventory", self._require_previous_pair)
            attempt("candidate.inventory", self._require_candidate_pair)
            try:
                self._postcommit_write_proof = _require_retained_writes(
                    self._postcommit_write_proof, self._candidate_writes_persisted
                )
            except BaseException as exc:
                failures.append("committed.writes:" + type(exc).__name__)
        if failures:
            print("release-pair reclosure blocked: " + ",".join(failures), file=sys.stderr)
            raise StateError("2+2 release reclosure could not be verified")
        self.evidence.append("release_pair_failure_reclosure_verified",
                             writers=len(writers),
                             committed_writes_preserved=self._postcommit_write_proof)


def run_case(scenario, workspace):
    """Run a separate-archive release transition using the existing G5 lifecycle."""
    if scenario not in {"success", "replace"}:
        raise StateError("release-pair fixture supports only success and postcommit replace")
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("CI") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise StateError("release-pair fixture requires GitHub-hosted CI")
    path = Path(workspace)
    if (not path.is_absolute() or path.resolve() != path or not path.is_dir()
            or path.stat().st_uid != os.geteuid()
            or stat.S_IMODE(path.stat().st_mode) != 0o700
            or path == ROOT or ROOT in path.parents):
        raise StateError("workspace must be a caller-owned mode-0700 directory outside checkout")
    if PREVIOUS_SHA != "eafc5bbd5fdc9caad698db48cbb8ad80df942f0e":
        raise StateError("historical release SHA differs from reviewed source")
    if subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "-e", PREVIOUS_SHA + "^{commit}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            check=False,
    ).returncode != 0:
        raise StateError("historical release object is absent; refusing network fetch")
    _IMAGE_META.clear()
    old_builder = transition._build_image
    old_port = transition.TransitionPort
    transition._build_image = _build_archive_image
    transition.TransitionPort = PairTransitionPort
    try:
        transition._fixture(scenario, path, approved_recovery=False)
    finally:
        transition._build_image = old_builder
        transition.TransitionPort = old_port


def main():
    if len(sys.argv) != 3:
        print("usage: python -m ops.ci_g5_release_pair {success,replace} WORKSPACE",
              file=sys.stderr)
        return 2
    try:
        run_case(sys.argv[1], sys.argv[2])
    except (StateError, transition.StateError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
