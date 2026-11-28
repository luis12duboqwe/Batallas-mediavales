"""Disposable hosted-CI-only actual multiwriter preparation laboratory."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat

from ops.ci_g5_actual_reopen import OriginalContainer, _receipt_parent
from ops.g5_cutover_state import StateError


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
