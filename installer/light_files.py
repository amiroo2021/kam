"""Short-lived cutover of ordinary files and links. Never snapshots runtime data."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from pathlib import Path

from installer.kamlib import sha256_file
from installer.light_discovery import need


def stamp(path):
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if not path.exists():
        return None
    need(path.is_file() and path.stat().st_nlink == 1, "not a private regular file: " + str(path))
    return "file:" + sha256_file(path)


def desired(value):
    return (
        "link:" + str(value)
        if isinstance(value, Path)
        else "file:" + hashlib.sha256(value).hexdigest()
    )


def safe_parents(p):
    need(
        p.is_absolute() and ".." not in p.parts and not any(a.is_symlink() for a in p.parents),
        "unsafe parent: " + str(p),
    )
    for parent in p.parents:
        if parent.exists():
            meta = parent.stat()
            need(
                meta.st_uid in (0, os.geteuid())
                and (not meta.st_mode & 0o022 or meta.st_mode & stat.S_ISVTX),
                "writable or foreign managed parent: " + str(parent),
            )


class Cutover:
    def __init__(self, base):
        self.backup = Path(tempfile.mkdtemp(prefix=".cutover-", dir=base))
        self.original = {}
        self.changed = []
        self.dirs = []

    def save(self, path):
        safe_parents(path)
        before = stamp(path)
        copy = self.backup / "files" / path.relative_to("/")
        meta = None
        if before:
            copy.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            meta = path.lstat()
            shutil.copy2(path, copy, follow_symlinks=False)
            need(stamp(copy) == before, "backup mismatch: " + str(path))
        self.original[path] = (before, copy, meta)

    def write(self, path, value, mode=0o644):
        before, _, meta = self.original[path]
        safe_parents(path)
        need(stamp(path) == before, "file changed during preflight: " + str(path))
        if desired(value) == before:
            return
        missing = []
        parent = path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700 if mode == 0o600 else 0o755)
            self.dirs.append(directory)
        # Same directory ensures atomic rename even across mounted filesystems.
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            new = Path(tmp) / "new"
            if isinstance(value, Path):
                new.symlink_to(value)
            else:
                new.write_bytes(value)
                new.chmod(
                    stat.S_IMODE(meta.st_mode) if meta and stat.S_ISREG(meta.st_mode) else mode
                )
                if meta:
                    os.chown(new, meta.st_uid, meta.st_gid)
            os.replace(new, path)
            self.changed.append((path, desired(value)))
        need(stamp(path) == desired(value), "write verification failed: " + str(path))

    def restore(self):
        for path, installed in reversed(self.changed):
            need(
                stamp(path) == installed,
                "refusing to overwrite concurrent edit during rollback: " + str(path),
            )
            before, copy, meta = self.original[path]
            if before is None:
                path.unlink(missing_ok=True)
            else:
                with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
                    new = Path(tmp) / "original"
                    shutil.copy2(copy, new, follow_symlinks=False)
                    os.chown(new, meta.st_uid, meta.st_gid, follow_symlinks=False)
                    os.replace(new, path)
            need(stamp(path) == before, "restore verification failed: " + str(path))
        for directory in reversed(self.dirs):
            if not any(directory.iterdir()):
                directory.rmdir()

    def close(self):
        shutil.rmtree(self.backup)
