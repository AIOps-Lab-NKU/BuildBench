"""Opt-in, exit-time source projection prototype; NOT a coherent live filesystem.

Two ordinary-file views avoid symlink/hardlink and atomic-replace surprises.
Only a deterministic three-way merge may produce a new canonical input tree.
The original Case and Agent workspace are never overwritten during collection.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path, PurePosixPath
import posixpath
import stat

from backend.canonical_patch import CanonicalPatchError

IGNORE = frozenset({'.pc', '.git', '__pycache__'})
MAX_ENTRIES = 100_000
MAX_BYTES = 2 * 1024**3


class ProjectionError(CanonicalPatchError):
    pass


@dataclass(frozen=True)
class Entry:
    kind: str
    digest: str = ''
    executable: bool = False
    target: str = ''
    size: int = 0
    root: Path = field(default=Path('.'), compare=False)
    relative: str = field(default='', compare=False)


def _root_fd(path: Path):
    if os.name != 'posix' or not hasattr(os, 'O_NOFOLLOW'):
        raise ProjectionError('Source projection requires POSIX no-follow filesystem operations')
    absolute = Path(path).absolute()
    if '..' in absolute.parts:
        raise ProjectionError('Physical source paths cannot contain parent traversal')
    current = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
        return current
    except BaseException:
        os.close(current)
        raise


def _safe_link(relative, target, allowed_tops=None):
    if not target or '\\' in target or '\x00' in target or target.startswith('/'):
        raise ProjectionError('Source link must remain relative and contained')
    normalized = posixpath.normpath(str(PurePosixPath(relative).parent / target))
    if normalized == '..' or normalized.startswith('../'):
        raise ProjectionError('Source link escapes the source view')
    top = normalized.split('/')[0]
    if allowed_tops is not None and top not in allowed_tops:
        raise ProjectionError('Projected source link could resolve into Case metadata')
    return top


def snapshot(root: Path, *, tops=None, allow_links=True, link_tops=None):
    """Descriptor-relative traversal: do not follow contestant-controlled links."""
    result = {}
    total = 0
    visited = 0
    root = Path(root)
    anchor = _root_fd(root)
    def walk(fd, prefix):
        nonlocal total, visited
        with os.scandir(fd) as iterator:
            names = []
            for item in iterator:
                visited += 1
                if visited > MAX_ENTRIES:
                    raise ProjectionError('Source projection directory entry limit exceeded')
                names.append(item.name)
            names.sort()
        for name in names:
            if name in IGNORE or (not prefix and tops is not None and name not in tops):
                continue
            relative = prefix + name
            if len(result) >= MAX_ENTRIES:
                raise ProjectionError('Source projection entry limit exceeded')
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    result[relative] = Entry('dir', root=root, relative=relative)
                    walk(child, relative + '/')
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                stream_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(stream_fd, 'rb') as stream:
                    actual = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                            or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)):
                        raise ProjectionError('Source projection requires independent regular files')
                    total += actual.st_size
                    if total > MAX_BYTES:
                        raise ProjectionError('Source projection byte limit exceeded')
                    digest = hashlib.sha256()
                    remaining = actual.st_size
                    while remaining:
                        chunk = stream.read(min(1024**2, remaining))
                        if not chunk:
                            raise ProjectionError('Source changed while being inspected')
                        remaining -= len(chunk)
                        digest.update(chunk)
                    if stream.read(1):
                        raise ProjectionError('Source grew while being inspected')
                result[relative] = Entry('file', digest.hexdigest(), bool(actual.st_mode & 0o111),
                                         size=actual.st_size, root=root, relative=relative)
            elif stat.S_ISLNK(info.st_mode) and allow_links:
                target = os.readlink(name, dir_fd=fd)
                _safe_link(relative, target, link_tops)
                result[relative] = Entry('link', target=target, root=root, relative=relative)
            else:
                raise ProjectionError('Source projection rejects special files or metadata links')
    try:
        walk(anchor, '')
    finally:
        os.close(anchor)
    return result


def _top_names(root):
    fd = _root_fd(root)
    try:
        names = set()
        with os.scandir(fd) as iterator:
            for item in iterator:
                if len(names) >= MAX_ENTRIES:
                    raise ProjectionError('Source projection root entry limit exceeded')
                names.add(item.name)
        return names
    finally:
        os.close(fd)


def _open_entry(entry):
    current = _root_fd(entry.root)
    parts = PurePosixPath(entry.relative).parts
    try:
        for name in parts[:-1]:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
    finally:
        os.close(current)


def materialize(entries, destination):
    """Destination is fresh organizer-owned storage, inaccessible to the Agent."""
    for relative, entry in sorted(entries.items(), key=lambda item:(item[0].count('/'), item[0])):
        if entry.kind == 'dir':
            (destination / relative).mkdir(mode=0o755)
    for relative, entry in sorted(entries.items()):
        if entry.kind != 'file':
            continue
        target = destination / relative
        digest = hashlib.sha256()
        count = 0
        with os.fdopen(_open_entry(entry), 'rb') as source, target.open('xb') as output:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != entry.size:
                raise ProjectionError('Source changed before canonical collection')
            while count < entry.size:
                chunk = source.read(min(1024**2, entry.size-count))
                if not chunk:
                    break
                digest.update(chunk)
                output.write(chunk)
                count += len(chunk)
            if source.read(1) or count != entry.size or digest.hexdigest() != entry.digest:
                raise ProjectionError('Source bytes changed before canonical collection')
            if bool(os.fstat(source.fileno()).st_mode & 0o111) != entry.executable:
                raise ProjectionError('Source mode changed before canonical collection')
        target.chmod(0o755 if entry.executable else 0o644)
    for relative, entry in sorted(entries.items()):
        if entry.kind == 'link':
            os.symlink(entry.target, destination / relative)


def _validate_shape(entries):
    for relative in entries:
        for parent in PurePosixPath(relative).parents:
            if str(parent) == '.':
                break
            if parent.as_posix() not in entries or entries[parent.as_posix()].kind != 'dir':
                raise ProjectionError('Source view changes have incompatible parent paths')


class RootInputProjection:
    mode = 'copy-merge-v1'

    @classmethod
    def create(cls, baseline: Path, worktree: Path):
        self = cls()
        self.baseline, self.worktree = baseline, worktree
        self.original = snapshot(baseline / 'input')
        original_tops = {name.split('/')[0] for name in self.original}
        self.case_tops = frozenset(_top_names(baseline) - {'input'})
        source_tops = original_tops - self.case_tops - {'input'}
        links = [(relative.split('/')[0], _safe_link(relative, entry.target))
                 for relative, entry in self.original.items() if entry.kind == 'link']
        while True:
            blocked = {top for top, target in links if top in source_tops and target not in source_tops}
            if not blocked:
                break
            source_tops -= blocked
        self.source_tops = frozenset(source_tops)
        self.metadata = snapshot(baseline, tops=self.case_tops, allow_links=False)
        if (snapshot(worktree / 'input') != self.original
                or snapshot(worktree, tops=self.case_tops, allow_links=False) != self.metadata):
            raise ProjectionError('Agent view must start from the exact prepared Case')
        if _top_names(worktree) != _top_names(baseline):
            raise ProjectionError('Fresh worktree required before source projection')
        mirrored = {name: entry for name, entry in self.original.items()
                    if name.split('/')[0] in self.source_tops}
        materialize(mirrored, worktree)
        self.report = {'schema_version':'0.1', 'mode':self.mode, 'status':'prepared',
            'experimental':True, 'live_views_coherent':False,
            'canonical_prefix':'input/', 'projected_top_level_count':len(self.source_tops),
            'mirrored_source_bytes':sum(e.size for e in mirrored.values()),
            'nested_only_top_levels':sorted(original_tops - self.source_tops),
            'conflict_policy':'reject-different-dual-writes', 'agent_workspace_preserved':True}
        self.finished = False
        return self

    def normalize(self, destination: Path):
        if self.finished:
            raise ProjectionError('Source projection collection may run only once')
        self.finished = True
        try:
            if destination.exists() or destination.is_symlink():
                raise ProjectionError('Fresh canonical output required')
            if snapshot(self.baseline / 'input') != self.original:
                raise ProjectionError('Organizer source baseline changed')
            extra = _top_names(self.worktree) - self.source_tops - self.case_tops - {'input'} - IGNORE
            if extra:
                raise ProjectionError('Unmapped root-level change: ' + repr(sorted(extra)[0]))
            if snapshot(self.worktree, tops=self.case_tops, allow_links=False) != self.metadata:
                raise ProjectionError('Immutable Case metadata changed')
            canonical = snapshot(self.worktree / 'input')
            projected = snapshot(self.worktree, tops=self.source_tops, link_tops=self.source_tops)
            selected = {}
            counts = {'root_only_paths':0, 'input_only_paths':0, 'identical_dual_paths':0}
            for name in sorted(set(self.original) | set(canonical) | set(projected)):
                old, nested, root = self.original.get(name), canonical.get(name), projected.get(name)
                if name.split('/')[0] not in self.source_tops:
                    root = old
                for now in (nested, root):
                    if ((old is not None and old.kind == 'link') or (now is not None and now.kind == 'link')) and now != old:
                        raise ProjectionError('Changed source links are unsupported: ' + repr(name))
                if nested == old and root == old:
                    winner = old
                elif nested == old:
                    winner = root
                    counts['root_only_paths'] += 1
                elif root == old:
                    winner = nested
                    counts['input_only_paths'] += 1
                elif nested == root:
                    winner = nested
                    counts['identical_dual_paths'] += 1
                else:
                    raise ProjectionError('Conflicting root/input source changes: ' + repr(name))
                if winner is not None:
                    selected[name] = winner
            _validate_shape(selected)
            destination.mkdir(mode=0o700)
            materialize(self.metadata, destination)
            (destination / 'input').mkdir(mode=0o755)
            materialize(selected, destination / 'input')
            if snapshot(destination / 'input') != selected:
                raise ProjectionError('Collected canonical tree did not match the selected source')
            self.report.update(status='normalized', **counts)
            return destination
        except (OSError, ValueError, RuntimeError) as error:
            self.report.update(status='rejected', message=str(error)[:500])
            if isinstance(error, ProjectionError):
                raise
            raise ProjectionError('Source projection collection failed: '+str(error)[:300]) from error
