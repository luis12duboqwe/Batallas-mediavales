"""Hosted-only, disposable process-death rehearsal before G5 mutation.

This is evidence collection only. It never resumes, restores or reopens G5.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import sys

from ops.g5_activation_fence import DEPLOY_LOCK, MARKER
from ops.g5_edge_admission import _STATUS as EDGE_STATUS
from ops.g5_cutover_lifecycle import G5Lifecycle
from ops.g5_cutover_prepare import G5Preparation
from ops.g5_cutover_state import CutoverStore, MANIFEST, Phase, StateError


ROOT = Path(__file__).resolve().parents[1]
STAGES = (
    "activation",
    "admission",
    "sql-fence",
    "stop",
    "backup-fsync",
    "prepared",
    "before-migrating",
)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def require_hosted() -> None:
    if any(os.environ.get(key) != value for key, value in (
        ("CI", "true"),
        ("GITHUB_ACTIONS", "true"),
        ("RUNNER_ENVIRONMENT", "github-hosted"),
        ("G5_PREMUTATION_RECOVERY_LIVE", "1"),
    )):
        raise StateError("pre-mutation rehearsal requires opted-in GitHub-hosted CI")
    if not Path("/var/run/docker.sock").is_socket():
        raise StateError("pre-mutation rehearsal requires local disposable Docker")


def _file_identity(path: str | Path) -> dict:
    path = os.fspath(path)
    fd = os.open(path, _FILE_FLAGS)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise StateError("unsafe recovery evidence file")
        initial = (
            info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns,
        )
        digest = hashlib.sha256()
        size = 0
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            digest.update(block)
            size += len(block)
        final = os.fstat(fd)
        current = os.stat(path, follow_symlinks=False)
        final_stamp = (
            final.st_dev, final.st_ino, final.st_mode, final.st_uid, final.st_nlink,
            final.st_size, final.st_mtime_ns, final.st_ctime_ns,
        )
        if (initial != final_stamp or size != info.st_size
                or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)):
            raise StateError("recovery evidence file was replaced")
        return {
            "device": info.st_dev,
            "inode": info.st_ino,
            "mode": stat.S_IMODE(info.st_mode),
            "owner": info.st_uid,
            "links": info.st_nlink,
            "size": size,
            "sha256": digest.hexdigest(),
        }
    finally:
        os.close(fd)


def _write_json(path: Path, payload: dict) -> None:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        offset = 0
        while offset < len(encoded):
            written = os.write(fd, encoded[offset:])
            if written <= 0:
                raise StateError("recovery evidence write failed")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _read_marker(host_root: str, operation_id: str) -> dict:
    path = Path(host_root) / ".ops-state" / MARKER
    identity = _file_identity(path)
    if identity["size"] > 512:
        raise StateError("invalid activation marker size")
    fd = os.open(path, _FILE_FLAGS)
    try:
        raw = os.read(fd, 513)
        if _file_identity(path) != identity:
            raise StateError("activation marker changed during read")
    finally:
        os.close(fd)
    expected = f"version=1\noperation_id={operation_id}\n".encode("ascii")
    if raw != expected:
        raise StateError("activation marker identity mismatch")
    return identity


def inspect_preparation(host_root: str, backup_root: str, operation_id: str) -> dict:
    """Report durable state without treating missing evidence as proof of safety."""
    marker = _read_marker(host_root, operation_id)
    store = CutoverStore(host_root)
    try:
        manifest = store.show()
    except StateError as exc:
        if str(exc) != "cutover manifest is missing":
            raise
        return {"classification": "UNRESOLVED_NO_MANIFEST", "marker": marker}
    if manifest.identity.operation_id != operation_id:
        raise StateError("manifest operation identity mismatch")
    if Path(manifest.identity.backup_path).parent != Path(backup_root):
        raise StateError("manifest backup root identity mismatch")
    backup = _file_identity(manifest.identity.backup_path)
    if backup["sha256"] != manifest.identity.backup_sha256:
        raise StateError("manifest backup identity mismatch")
    if manifest.phase is not Phase.PREPARED:
        raise StateError("unexpected phase in pre-mutation rehearsal")
    return {
        "classification": "UNRESOLVED_PREPARED",
        "marker": marker,
        "manifest_file": _file_identity(Path(host_root) / ".ops-state" / MANIFEST),
        "manifest": manifest.payload(),
        "backup": backup,
    }


@contextmanager
def _exclusive_deploy_lease(host_root: str):
    """Reconcile observations under the same durable lock, without resuming."""
    store = CutoverStore(host_root)
    with store._state_directory() as directory:
        fd = os.open(DEPLOY_LOCK, _FILE_FLAGS | os.O_RDWR, dir_fd=directory)
        try:
            before = os.fstat(fd)
            current = os.stat(DEPLOY_LOCK, dir_fd=directory, follow_symlinks=False)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
                    or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                    or (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino)):
                raise StateError("unsafe or replaced deploy.lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StateError("another deployment or reconciliation holds the lock") from exc
            current = os.stat(DEPLOY_LOCK, dir_fd=directory, follow_symlinks=False)
            final = os.fstat(fd)
            before_stamp = (
                before.st_dev, before.st_ino, before.st_mode, before.st_uid, before.st_nlink
            )
            after_stamp = (
                final.st_dev, final.st_ino, final.st_mode, final.st_uid, final.st_nlink
            )
            if (before_stamp != after_stamp
                    or (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino)):
                raise StateError("deploy.lock changed during reconciliation")
            yield
            current = os.stat(DEPLOY_LOCK, dir_fd=directory, follow_symlinks=False)
            final = os.fstat(fd)
            after_stamp = (
                final.st_dev, final.st_ino, final.st_mode, final.st_uid, final.st_nlink
            )
            if (before_stamp != after_stamp
                    or (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino)):
                raise StateError("deploy.lock changed during reconciliation")
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _record_event(root: Path, name: str) -> None:
    fd = os.open(root / "fault-events", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (name + "\n").encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _die(root: Path, stage: str) -> None:
    _record_event(root, stage)
    os.kill(os.getpid(), signal.SIGKILL)
    raise AssertionError("SIGKILL unexpectedly returned")


class _OwnedProcessGroup:
    """Keep an owned group leader alive whenever signaling its process group."""

    def __init__(self, sentinel: subprocess.Popen, pgid: int):
        self.sentinel = sentinel
        self.pgid = pgid

    @classmethod
    def start(cls, workspace: Path, stage: str):
        sentinel = subprocess.Popen(
            [
                sys.executable, "-m", "ops.ci_g5_premutation_recovery",
                "--sentinel", str(workspace), stage,
            ],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, start_new_session=True,
        )
        group = cls(sentinel, sentinel.pid)
        group._require_live_leader()
        return group

    def _require_live_leader(self) -> None:
        if self.sentinel.poll() is not None:
            raise StateError("owned process-group sentinel has exited")
        try:
            actual = os.getpgid(self.sentinel.pid)
        except ProcessLookupError as exc:
            raise StateError("owned process-group sentinel disappeared") from exc
        if actual != self.pgid:
            raise StateError("owned process-group identity changed")

    def signal(self, signum: int) -> None:
        self._require_live_leader()
        os.killpg(self.pgid, signum)

    def wait_result(self, timeout: float) -> dict:
        self._require_live_leader()
        if self.sentinel.stdout is None:
            raise StateError("owned process-group sentinel has no result pipe")
        ready, _, _ = select.select([self.sentinel.stdout], [], [], timeout)
        if not ready:
            raise subprocess.TimeoutExpired("premutation sentinel", timeout)
        line = self.sentinel.stdout.readline()
        try:
            result = json.loads(line)
        except (ValueError, TypeError):
            raise StateError("owned process-group sentinel returned invalid result") from None
        if (not isinstance(result, dict) or set(result) != {"returncode"}
                or type(result["returncode"]) is not int):
            raise StateError("owned process-group sentinel returned invalid result")
        return result

    def close(self) -> None:
        if self.sentinel.poll() is not None:
            return
        self._require_live_leader()
        if self.sentinel.stdin is None:
            raise StateError("owned process-group sentinel has no control pipe")
        self.sentinel.stdin.write("stop\n")
        self.sentinel.stdin.flush()
        self.sentinel.stdin.close()
        try:
            self.sentinel.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.signal(signal.SIGKILL)
            self.sentinel.wait(timeout=10)


def _sentinel(workspace: str, stage: str) -> int:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(
        [
            sys.executable, "-m", "ops.ci_g5_premutation_recovery",
            "--child", workspace, stage,
        ],
        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(json.dumps({"returncode": child.wait()}), flush=True)
    for line in sys.stdin:
        if line == "stop\n":
            return 0
    return 0


class _LifecyclePort:
    def __init__(self, preparation, root: Path):
        self.preparation = preparation
        self.root = root

    def __getattr__(self, name):
        return getattr(self.preparation, name)

    def verify_continuity(self, _identity):
        return self.preparation.verify_drain()

    def migrate(self, _identity):
        _record_event(self.root, "migration-entered")
        raise StateError("mutation boundary unexpectedly reached")

    def verify_candidate_readonly(self, _identity):
        raise StateError("candidate verification is outside the pre-mutation drill")

    def publish_candidate(self, _identity):
        raise StateError("candidate publication is outside the pre-mutation drill")

    def reopen_writers(self, _identity):
        raise StateError("writer reopening is outside the pre-mutation drill")

    def restore_previous(self, _identity, _verified_fd):
        raise StateError("snapshot restoration is outside the pre-mutation drill")

    def verify_previous_readonly(self, _identity):
        raise StateError("previous-release restore is outside the pre-mutation drill")


def _mount_identity(row):
    """Compare mount identities by destination, not Docker's incidental order."""
    mounts = row.get("Mounts")
    if not isinstance(mounts, list):
        raise StateError("fixture mount inventory unavailable")
    items = []
    for mount in mounts:
        if (not isinstance(mount, dict) or not isinstance(mount.get("Destination"), str)
                or not mount["Destination"].startswith("/")
                or not isinstance(mount.get("Type"), str)
                or type(mount.get("RW")) is not bool):
            raise StateError("fixture mount inventory ambiguous")
        items.append({key: mount.get(key) for key in
                      ("Type", "Name", "Source", "Destination", "RW", "Driver", "Mode", "Propagation")})
    if len({item["Destination"] for item in items}) != len(items):
        raise StateError("fixture mount destinations ambiguous")
    return sorted(items, key=lambda item: item["Destination"])


def _child(workspace: str, stage: str) -> int:
    require_hosted()
    # The sentinel ignores SIGTERM to retain group ownership, but the
    # coordinator and its descendants must be terminable on timeout.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    if stage not in STAGES:
        raise StateError("unknown fault stage")
    from ops import ci_g5_actual_multiwriter as fixture

    root_box: dict[str, object] = {}
    original_init = fixture.Preparation.__init__

    def save_identity(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        root = Path(self.request.host_root).parent
        root_box["root"] = root
        root_box["operation_id"] = self.request.operation_id
        # Capture a ready-state baseline; the supervisor independently probes
        # every container again after the coordinator dies.
        containers = {}
        for cid in sorted(self.ids):
            row = fixture.inspect_container(cid)
            labels = row.get("Config", {}).get("Labels", {})
            containers[cid] = {
                "service": labels.get("com.docker.compose.service"),
                "image": row.get("Image"),
                "state": row.get("State", {}).get("Status"),
                "mounts": _mount_identity(row),
            }
        data = {
            "version": 1,
            "stage": stage,
            "operation_id": self.request.operation_id,
            "previous_sha": self.request.previous_sha,
            "candidate_sha": self.request.candidate_sha,
            "project": self.request.compose_project,
            "database": self.request.postgres_db,
            "host_root": self.request.host_root,
            "backup_root": self.request.backup_root,
            "database_container": self.database,
            "network": self.network,
            "container_ids": sorted(self.ids),
            "containers": containers,
            "roles": self.original_db.__dict__,
            "replica_receipt": self.receipt,
            "replica_receipt_identity": _file_identity(self.receipt),
            "replicas": self.records,
            "confirmed_rows": self.admin.sql(
                "SELECT (SELECT count(*) FROM users WHERE username LIKE 'g5_multiwriter_%'),"
                "(SELECT count(*) FROM cities c JOIN users u ON u.id=c.owner_id "
                "WHERE u.username LIKE 'g5_multiwriter_%'),"
                "(SELECT count(*) FROM buildings b JOIN cities c ON c.id=b.city_id "
                "JOIN users u ON u.id=c.owner_id WHERE u.username LIKE 'g5_multiwriter_%'),"
                "(SELECT count(*) FROM messages WHERE subject='fixture' AND \"read\"=true),"
                "(SELECT version_num FROM alembic_version);",
                self.request.postgres_db,
            ),
        }
        _write_json(root / "recovery-evidence.json", data)

    fixture.Preparation.__init__ = save_identity
    for method, fail_stage in (
        ("close_admission", "admission"),
        ("fence_database_writes", "sql-fence"),
        ("stop_writers", "stop"),
        ("capture_snapshot", "backup-fsync"),
    ):
        original = getattr(fixture.Preparation, method)

        def make_wrapper(original_method, fault, method_name):
            def wrapped(self, *args, **kwargs):
                root = root_box["root"]
                if method_name == "close_admission" and stage == "activation":
                    _die(root, stage)
                result = original_method(self, *args, **kwargs)
                if stage == fault:
                    _die(root, fault)
                return result
            return wrapped

        setattr(fixture.Preparation, method, make_wrapper(original, fail_stage, method))

    original_store_prepare = CutoverStore.prepare

    def prepare_and_die(self, *args, **kwargs):
        result = original_store_prepare(self, *args, **kwargs)
        if stage == "prepared":
            _die(root_box["root"], stage)
        return result

    CutoverStore.prepare = prepare_and_die
    original_advance = CutoverStore.advance

    def advance_and_maybe_die(self, identity, expected, target):
        if (stage == "before-migrating" and expected is Phase.PREPARED
                and target is Phase.MIGRATING):
            _die(root_box["root"], stage)
        return original_advance(self, identity, expected, target)

    CutoverStore.advance = advance_and_maybe_die
    def lifecycle_prepare(self, request, port):
        if request.operation_id != root_box["operation_id"]:
            raise StateError("fixture operation identity changed")
        return G5Lifecycle().execute(
            request, _LifecyclePort(port, root_box["root"])
        )

    # Keep the actual fixture object untouched apart from this test-local adapter.
    G5Preparation.prepare = lifecycle_prepare
    fixture.run_case(workspace)
    raise StateError("fault injection did not terminate the child")


def _validate_http_observation(stage: str, closed: bool, code: int, stdout: str, stderr: str) -> int:
    if stage not in STAGES or type(code) is not int:
        raise StateError("invalid edge probe result")
    statuses = EDGE_STATUS.findall(stdout + "\n" + stderr)
    expected = "503" if closed else "200"
    expected_exit = code != 0 if closed else code == 0
    print(
        f"edge-probe stage={stage} expected={expected} "
        f"observed={','.join(statuses) if statuses else 'missing'} exit={code}"
    )
    if statuses != [expected] or not expected_exit:
        raise StateError(
            f"edge admission mismatch stage={stage} expected_status={expected} "
            f"observed_statuses={','.join(statuses) if statuses else 'missing'} exit={code}"
        )
    return int(statuses[0])


def _probe_admission(fixture, nginx_id: str, stage: str, closed: bool) -> int:
    code, stdout, stderr = fixture.probe([
        "exec", nginx_id, "wget", "-S", "-O", "/dev/null", "-T", "3",
        "http://127.0.0.1/api/health",
    ])
    return _validate_http_observation(stage, closed, code, stdout, stderr)


def _verify_case(evidence_path: Path, stage: str) -> dict:
    from ops import ci_g5_actual_multiwriter as fixture
    from ops.ci_g5_actual_migration import ADMIN, APP
    from ops.g5_cutover_prepare import G5Preparation, PreparationRequest

    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    if evidence.get("version") != 1 or evidence.get("stage") != stage:
        raise StateError("fixture evidence identity mismatch")
    host_root, backup_root = evidence["host_root"], evidence["backup_root"]
    project, operation = evidence["project"], evidence["operation_id"]
    if _read_marker(host_root, operation) != inspect_preparation(
        host_root, backup_root, operation
    )["marker"]:
        raise StateError("activation marker identity changed during inspection")
    lock_path = Path(host_root) / ".ops-state" / DEPLOY_LOCK
    lock_identity = _file_identity(lock_path)
    with _exclusive_deploy_lease(host_root):
        inspected = inspect_preparation(host_root, backup_root, operation)
        ids = set(evidence["container_ids"])
        if fixture.checked_ids(project) != ids:
            raise StateError("owned fixture container inventory changed")
        states = {}
        for cid, original in evidence["containers"].items():
            if original["state"] != "running":
                raise StateError("writer fixture was not fully running before activation")
            row = fixture.inspect_container(cid)
            labels = row.get("Config", {}).get("Labels", {})
            if (row.get("Id") != cid or row.get("Image") != original["image"]
                    or labels.get("com.docker.compose.project") != project
                    or labels.get("medievol.g5.edge-fixture") != project
                    or labels.get("com.docker.compose.service") != original["service"]):
                raise StateError("database, writer, or image identity changed")
            mounts = _mount_identity(row)
            if mounts != original["mounts"]:
                raise StateError(f"fixture mount identity changed for service {original['service']}")
            states[cid] = row.get("State", {}).get("Status")
            if original["service"] == "database":
                db_mounts = [
                    mount for mount in original["mounts"]
                    if mount["Type"] == "volume"
                    and mount["Destination"] == "/var/lib/postgresql/data"
                    and isinstance(mount["Name"], str)
                    and mount["Name"]
                ]
                if len(db_mounts) != 1:
                    raise StateError("disposable PostgreSQL volume identity is ambiguous")

        stopped = stage in ("stop", "backup-fsync", "prepared", "before-migrating")
        for cid, original in evidence["containers"].items():
            service = original["service"]
            if service in {"backend", "worker"}:
                if states[cid] != ("exited" if stopped else "running"):
                    raise StateError("writer process state differs from observed boundary")
            elif states[cid] != "running":
                raise StateError("database or edge fixture stopped unexpectedly")

        closed = stage != "activation"
        nginx_id = next(
            cid for cid, item in evidence["containers"].items()
            if item["service"] == "nginx"
        )
        _probe_admission(fixture, nginx_id, stage, closed)

        admin = fixture.Admin(evidence["database_container"])
        roles = evidence["roles"]
        fenced = stage in ("sql-fence", "stop", "backup-fsync", "prepared", "before-migrating")
        db_after = admin.sql(
            "SELECT d.oid,a.oid,m.oid,d.datconnlimit,a.rolcanlogin,"
            "current_setting('server_version_num') FROM pg_database d "
            "CROSS JOIN pg_roles a CROSS JOIN pg_roles m "
            f"WHERE d.datname='{evidence['database']}' AND a.rolname='{APP}' "
            f"AND m.rolname='{ADMIN}';"
        ).split("|")
        if (len(db_after) != 6
                or tuple(map(int, db_after[:3])) != (
                    roles["database_oid"], roles["app_role_oid"], roles["maintenance_role_oid"]
                )
                or db_after[3] != ("0" if fenced else str(roles["connection_limit"]))
                or db_after[4] != ("f" if fenced else "t")
                or int(db_after[5]) != roles["server_version_num"]):
            raise StateError("SQL writer fence state differs from boundary")

        confirmed_after = admin.sql(
            "SELECT (SELECT count(*) FROM users WHERE username LIKE 'g5_multiwriter_%'),"
            "(SELECT count(*) FROM cities c JOIN users u ON u.id=c.owner_id "
            "WHERE u.username LIKE 'g5_multiwriter_%'),"
            "(SELECT count(*) FROM buildings b JOIN cities c ON c.id=b.city_id "
            "JOIN users u ON u.id=c.owner_id WHERE u.username LIKE 'g5_multiwriter_%'),"
            "(SELECT count(*) FROM messages WHERE subject='fixture' AND \"read\"=true),"
            "(SELECT version_num FROM alembic_version);",
            evidence["database"],
        )
        if confirmed_after != evidence["confirmed_rows"]:
            raise StateError("independent confirmed-write witness changed")
        fixture.verify_receipt(evidence["replica_receipt"], evidence["replicas"])
        if _file_identity(evidence["replica_receipt"]) != evidence["replica_receipt_identity"]:
            raise StateError("2+2 replica receipt identity changed")
        if stage in ("backup-fsync", "prepared", "before-migrating"):
            archive = Path(backup_root) / "cutover.dump"
            if not archive.is_file():
                raise StateError("fsynced snapshot is missing")
        else:
            if (Path(backup_root) / "cutover.dump").exists():
                raise StateError("snapshot exists before its recorded stage")
        if stage == "backup-fsync":
            if inspected["classification"] != "UNRESOLVED_NO_MANIFEST":
                raise StateError("backup-only interruption unexpectedly has a manifest")
        elif stage in ("prepared", "before-migrating"):
            if inspected["classification"] != "UNRESOLVED_PREPARED":
                raise StateError("PREPARED identity or phase was not preserved")
            manifest = inspected["manifest"]
            if (manifest["identity"]["previous_sha"] != evidence["previous_sha"]
                    or manifest["identity"]["candidate_sha"] != evidence["candidate_sha"]
                    or manifest["identity"]["compose_project"] != project
                    or manifest["identity"]["postgres_db"] != evidence["database"]):
                raise StateError("PREPARED release or runtime identity changed")
        elif inspected["classification"] != "UNRESOLVED_NO_MANIFEST":
            raise StateError("pre-PREPARED interruption unexpectedly has a manifest")

        events = (evidence_path.parent / "fault-events").read_text().splitlines()
        if events != [stage] or "migration-entered" in events:
            raise StateError("fault journal shows an unexpected mutation boundary")
        result = {
            "stage": stage,
            "classification": inspected["classification"],
            "admission": "closed" if closed else "measured-open",
            "sql_fenced": fenced,
            "writers_stopped": stopped,
            "container_states": states,
            "confirmed_rows": confirmed_after,
            "mutation_entered": False,
        }
    request = PreparationRequest(
        host_root, backup_root, operation, evidence["previous_sha"],
        evidence["candidate_sha"], project, evidence["database"],
    )
    try:
        G5Preparation().prepare(request, object())
    except StateError:
        pass
    else:
        raise StateError("new preparation unexpectedly bypassed the durable lockout")
    if _read_marker(host_root, operation) != inspected["marker"]:
        raise StateError("activation marker was changed by the refused retry")
    if _file_identity(lock_path) != lock_identity:
        raise StateError("deploy.lock identity changed during refused retry")
    if inspect_preparation(host_root, backup_root, operation) != inspected:
        raise StateError("manifest or backup identity changed during refused retry")
    return result


def _cleanup_owned_case(evidence_path: Path) -> None:
    _file_identity(evidence_path)
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    project = evidence.get("project")
    network = evidence.get("network")
    ids = evidence.get("container_ids")
    if (not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project)
            or not isinstance(network, str) or not re.fullmatch(r"[0-9a-f]{64}", network)
            or not isinstance(ids, list) or not ids
            or any(not isinstance(cid, str) or not re.fullmatch(r"[0-9a-f]{64}", cid)
                   for cid in ids)):
        raise StateError("refusing cleanup with ambiguous fixture identities")
    from ops import ci_g5_actual_multiwriter as fixture
    from ops.ci_g5_multiwriter_commit import _cleanup_image

    fixture.cleanup(project, network, set(ids))
    _cleanup_image(project, "bm-g5-multiwriter:" + project)
    import shutil
    shutil.rmtree(evidence_path.parent)


def run_stage(workspace: str, stage: str) -> dict:
    require_hosted()
    if stage not in STAGES:
        raise StateError("unknown fault stage")
    base = Path(workspace)
    if (not base.is_absolute() or base.resolve() != base or base == ROOT
            or ROOT in base.parents):
        raise StateError("workspace must be canonical and outside the checkout")
    info = base.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise StateError("workspace must be caller-owned mode 0700")
    group = _OwnedProcessGroup.start(base, stage)
    try:
        try:
            child_result = group.wait_result(timeout=2400)
        except subprocess.TimeoutExpired:
            group.signal(signal.SIGTERM)
            try:
                group.wait_result(timeout=30)
            except subprocess.TimeoutExpired:
                group.signal(signal.SIGKILL)
                group.sentinel.wait(timeout=30)
            raise StateError(
                "fault fixture timed out; inspect the retained disposable workspace"
            ) from None
        if child_result["returncode"] != -signal.SIGKILL:
            raise StateError(
                f"fault fixture did not SIGKILL at {stage}; "
                f"exit={child_result['returncode']}"
            )
        group.signal(signal.SIGTERM)
        evidence_files = list(base.glob("g5-multiwriter-*/recovery-evidence.json"))
        if len(evidence_files) != 1:
            raise StateError("could not identify exactly one owned disposable fixture")
        try:
            result = _verify_case(evidence_files[0], stage)
        except BaseException:
            try:
                _cleanup_owned_case(evidence_files[0])
            except Exception as exc:
                print(
                    f"pre-mutation fixture retained for inspection: "
                    f"{evidence_files[0].parent}: {exc}",
                    file=sys.stderr,
                )
            raise
        _cleanup_owned_case(evidence_files[0])
        return result
    finally:
        group.close()


def run(workspace: str) -> list[dict]:
    require_hosted()
    return [run_stage(workspace, stage) for stage in STAGES]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 3 and argv[0] == "--sentinel":
        return _sentinel(argv[1], argv[2])
    if len(argv) == 3 and argv[0] == "--child":
        return _child(argv[1], argv[2])
    if len(argv) != 1:
        print("usage: python -m ops.ci_g5_premutation_recovery WORKSPACE", file=sys.stderr)
        return 2
    for result in run(argv[0]):
        print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
