"""Verify frozen materials once; never put dependency payloads in Agent trees."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import threading


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024**2), b''):
            digest.update(block)
    return digest.hexdigest()


def physical_path(path, *, directory=True):
    path = Path(path)
    if (not path.is_absolute() or '..' in path.parts or path.is_symlink()
            or any(parent.is_symlink() for parent in path.parents)
            or (not path.is_dir() if directory else not path.is_file())):
        raise ValueError('Physical absolute organizer path required')
    return path.resolve()


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, stat.S_IMODE(info.st_mode), info.st_nlink)


def _scan(root, *, hash_files=False):
    rows, hashes = {}, {}
    rows['.'] = _identity(root.stat())
    def walk(directory):
        with os.scandir(directory) as entries:
            names = sorted(item.name for item in entries)
        for name in names:
            if len(rows) >= 200_000:
                raise ValueError('Frozen Case entry bound exceeded')
            path = directory / name
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                rows[relative] = _identity(info)
                walk(path)
            elif stat.S_ISREG(info.st_mode):
                rows[relative] = _identity(info)
                if hash_files:
                    hashes[relative] = sha256_file(path)
                    if _identity(path.lstat()) != rows[relative]:
                        raise ValueError('Frozen file changed during verification')
            else:
                raise ValueError('Frozen Case contains a link or special entry')
    walk(root)
    return rows, hashes


class FrozenBaselines:
    """Lifetime cache, NOT an on-disk stat-only trust shortcut.

    Parent retains organizer ownership and a read-only Case store. No Agent or
    build receives writable mounts to this tree. Fresh process => full rehash.
    Live before/after stat checks detect accidental organizer/cache mutation;
    hostile same-UID host writers are outside this shared-kernel trust model.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._verified = {}

    def verify(self, root, digest):
        root = physical_path(root)
        with self._lock:
            key = str(root)
            if key in self._verified:
                old_digest, identity = self._verified[key]
                if digest != old_digest or _scan(root)[0] != identity:
                    raise ValueError('Frozen Case changed after preflight')
                return
            identity, hashes = _scan(root, hash_files=True)
            actual = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
            if actual != digest or _scan(root)[0] != identity:
                raise ValueError('Frozen Case digest/identity mismatch')
            self._verified[key] = (digest, identity)


def verify_metadata_view(baseline, view):
    """Before readonly final build: all non-input metadata must be exact.

    `dependencies/` is either the immutable original, or an empty mountpoint
    covered by the exact readonly bind from the original Case. Never silently
    omit unknown environment directories. Only this explicit name is external.
    """
    baseline, view = Path(baseline), Path(view)
    if view == baseline:
        return
    old_names = {p.name for p in baseline.iterdir()} - {'input'}
    new_names = {p.name for p in view.iterdir()} - {'input'}
    if old_names != new_names:
        raise ValueError('Final build metadata inventory changed')
    for name in sorted(old_names):
        original, candidate = baseline / name, view / name
        if name == 'dependencies':
            if (candidate.is_symlink() or not candidate.is_dir()
                    or any(candidate.iterdir()) or not original.is_dir()):
                raise ValueError('Dependency mountpoint must be an empty physical directory')
        elif original.is_dir():
            physical_path(candidate)
            before = _scan(original, hash_files=True)[1]
            after = _scan(candidate, hash_files=True)[1]
            if before != after:
                raise ValueError('Final build metadata changed')
        elif (candidate.is_symlink() or not candidate.is_file()
              or sha256_file(original) != sha256_file(candidate)):
            raise ValueError('Final build metadata changed')
