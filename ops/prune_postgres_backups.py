"""Prune published PostgreSQL backup files without traversing staging directories."""
import os
import stat
import sys
import time


def prune(directory, database, retention_days, *, now=None):
    if retention_days <= 0:
        raise ValueError("retention must be positive")
    if not database or "/" in database or "\x00" in database:
        raise ValueError("invalid database name")
    now = time.time() if now is None else now
    prefix = database + "-"
    # Preserve GNU find -mtime +N semantics: whole days, strictly greater than N.
    cutoff = now - (retention_days + 1) * 86400
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                name = entry.name
                # Filter names before stat. Private staging directories and
                # unrelated databases must never be inspected or traversed.
                if not name.startswith(prefix) or not name.endswith((".dump", ".dump.sha256")):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
                        os.unlink(name, dir_fd=fd)
                except FileNotFoundError:
                    # A concurrent retention pass can remove the same file.
                    # Permission, I/O and all other failures still propagate.
                    continue
    finally:
        os.close(fd)


if __name__ == "__main__":
    directory, database, days = sys.argv[1:]
    prune(directory, database, int(days))
