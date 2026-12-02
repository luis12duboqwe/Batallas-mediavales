"""Retention must tolerate concurrent publication/cleanup, not unrelated errors."""
import os
import pytest

from ops import prune_postgres_backups as retention

NOW = 2_000_000_000
DAY = 86400


def _file(path, age):
    path.write_text("fixture")
    os.utime(path, (NOW - age, NOW - age))
    return path


def test_retention_scope_and_exact_whole_day_boundary(tmp_path):
    expired = _file(tmp_path / "game-expired.dump", 8 * DAY)
    checksum = _file(tmp_path / "game-expired.dump.sha256", 8 * DAY)
    fresh = _file(tmp_path / "game-fresh.dump", 8 * DAY - 1)
    foreign = _file(tmp_path / "other-expired.dump", 20 * DAY)
    nested = tmp_path / ".game-stage"
    nested.mkdir()
    inner = _file(nested / "game-nested.dump", 20 * DAY)
    link = tmp_path / "game-link.dump"
    link.symlink_to(foreign)
    directory = tmp_path / "game-directory.dump"
    directory.mkdir()
    retention.prune(tmp_path, "game", 7, now=NOW)
    assert not expired.exists() and not checksum.exists()
    assert all(p.exists() for p in (fresh, foreign, inner, link, directory))


def test_concurrent_unlink_is_benign(tmp_path, monkeypatch):
    first = _file(tmp_path / "game-expired.dump", 9 * DAY)
    second = _file(tmp_path / "game-expired.dump.sha256", 9 * DAY)
    original = os.unlink

    def concurrent_unlink(name, *, dir_fd):
        if name == first.name:
            original(name, dir_fd=dir_fd)
        original(name, dir_fd=dir_fd)

    monkeypatch.setattr(retention.os, "unlink", concurrent_unlink)
    retention.prune(tmp_path, "game", 7, now=NOW)
    assert not first.exists() and not second.exists()


def test_disappearing_staging_entry_is_never_statted(tmp_path, monkeypatch):
    old = _file(tmp_path / "game-old.dump", 9 * DAY)
    stage = tmp_path / ".game-20261201.disappearing"
    stage.mkdir()
    real_scandir = os.scandir

    class VanishedStage:
        name = stage.name

        def stat(self, **kwargs):
            raise AssertionError("private staging entry must never be statted")

    class Snapshot:
        def __init__(self, fd):
            with real_scandir(fd) as entries:
                self.entries = [entry for entry in entries if entry.name != stage.name]
            stage.rmdir()

        def __enter__(self):
            return iter([VanishedStage(), *self.entries])

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(retention.os, "scandir", Snapshot)
    retention.prune(tmp_path, "game", 7, now=NOW)
    assert not old.exists()


def test_disappearing_published_entry_is_benign(tmp_path, monkeypatch):
    first = _file(tmp_path / "game-first.dump", 9 * DAY)
    second = _file(tmp_path / "game-second.dump", 9 * DAY)
    real_scandir = os.scandir

    class Snapshot:
        def __init__(self, fd):
            self.scan = real_scandir(fd)

        def __enter__(self):
            entries = list(self.scan)
            first.unlink()
            return iter(entries)

        def __exit__(self, *args):
            self.scan.close()
            return False

    monkeypatch.setattr(retention.os, "scandir", Snapshot)
    retention.prune(tmp_path, "game", 7, now=NOW)
    assert not first.exists() and not second.exists()


def test_permission_failure_is_not_suppressed(tmp_path, monkeypatch):
    old = _file(tmp_path / "game-old.dump", 9 * DAY)

    def deny(*args, **kwargs):
        raise PermissionError("retention denied")

    monkeypatch.setattr(retention.os, "unlink", deny)
    with pytest.raises(PermissionError, match="retention denied"):
        retention.prune(tmp_path, "game", 7, now=NOW)
    assert old.exists()


@pytest.mark.parametrize("database,days", [("", 7), ("../game", 7), ("game", 0)])
def test_invalid_retention_inputs(tmp_path, database, days):
    with pytest.raises(ValueError):
        retention.prune(tmp_path, database, days)
