"""Read-only host probe for accepted images/AppArmor/binfmt. No build launches."""
from __future__ import annotations

import os
import json
import hashlib
from collections import deque
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import platform
import re
import stat
import subprocess
from types import MappingProxyType

from backend.runtime_baseline import FrozenBaselines, physical_path, sha256_file
from backend.runtime_validator import arch, digest_json
from backend.single_host_validator import PROFILE


def _interpreter_stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _interpreter_owner(info):
    return {'device': info.st_dev, 'inode': info.st_ino, 'uid': info.st_uid,
            'gid': info.st_gid, 'mode': stat.S_IMODE(info.st_mode)}


def _interpreter_path(value):
    return (isinstance(value, str) and 0 < len(value) <= 4096
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _binfmt_name(value):
    return (isinstance(value, str) and value not in ('register', 'status')
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', value) is not None)


class HostIdentityProbe:
    """Must be called by the unprivileged organizer service on the real host.

    A live probe cannot grant acceptance: real constrained guest-architecture,
    bootstrap, replay, artifact, cleanup and quota tests are separate evidence.
    """
    def __init__(self, config, *, apparmor_policy: Path, targets,
                 apparmor_profiles_evidence: Path | None = None,
                 binfmt_names: dict[str, str] | None = None,
                 artifact_tools: dict | None = None):
        self.config, self.apparmor_policy = config, apparmor_policy
        self.apparmor_profiles_evidence = apparmor_profiles_evidence
        self.targets = tuple(sorted({arch(target) for target in targets}))
        self.artifact_tools = artifact_tools
        names = {target: 'qemu-' + target for target in ('aarch64', 'x86_64', 'riscv64')}
        if binfmt_names is not None:
            if not isinstance(binfmt_names, dict):
                raise ValueError('Organizer binfmt_names must be a per-target dictionary')
            seen = set()
            for target, name in binfmt_names.items():
                if not isinstance(target, str) or not _binfmt_name(name):
                    raise ValueError('Invalid organizer binfmt target or safe handler name')
                target = arch(target)
                if target in seen:
                    raise ValueError('Duplicate architecture alias in organizer binfmt_names')
                seen.add(target)
                names[target] = name
        if len(set(names.values())) != len(names):
            raise ValueError('Distinct target architectures need distinct binfmt handler names')
        self.binfmt_names = MappingProxyType(names)
        self.guard = FrozenBaselines()
        self._file_cache = {}

    def _trusted_file(self, path):
        return self._trusted_input(path)[0]

    def _trusted_input(self, path, *, maximum=None):
        # Only a verified atomic pathname replacement returns None. Invalid
        # metadata, in-place mutation, I/O failures and JSON policy failures
        # never enter this retry path. No sleep or publisher wait is added.
        for _ in range(3):
            value = self._trusted_input_once(path, maximum=maximum)
            if value is not None:
                return value
        raise ValueError('Host security input was repeatedly atomically replaced')

    def _trusted_input_once(self, path, *, maximum):
        path = physical_path(path, directory=False)

        def trusted(info):
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or stat.S_IMODE(info.st_mode) & 0o022):
                raise ValueError('Root-owned non-writable regular host security input required')
            if maximum is not None and info.st_size > maximum:
                raise ValueError('AppArmor profile observation is too large')
            return _interpreter_stamp(info)

        def same_content_identity(old, new):
            return (old.st_dev, old.st_ino, old.st_mode, old.st_uid, old.st_gid,
                    old.st_size, old.st_mtime_ns) == (
                    new.st_dev, new.st_ino, new.st_mode, new.st_uid, new.st_gid,
                    new.st_size, new.st_mtime_ns)

        def unlink_only(old, new):
            # os.replace unlinks the old named inode while its reader FD
            # remains open. Only this nlink/ctime change is retryable, and
            # only after a different trusted pathname inode is observed.
            return (same_content_identity(old, new) and old.st_nlink == 1
                    and new.st_nlink == 0 and new.st_ctime_ns >= old.st_ctime_ns)

        before = path.stat()
        before_stamp = trusted(before)
        if os.name != 'posix' or not all(hasattr(os, name) for name in (
                'O_RDONLY', 'O_NOFOLLOW', 'O_NONBLOCK', 'O_CLOEXEC')):
            raise ValueError('Linux no-follow descriptor inspection required for host security inputs')
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            opened = os.fstat(descriptor)
            opened_stamp = trusted(opened)
            key = str(path)
            cached = self._file_cache.get(key) if maximum is None else None
            content = bytearray() if maximum is not None else None
            if cached is not None and cached[0] == opened_stamp:
                digest = cached[1]
            else:
                hasher, total = hashlib.sha256(), 0
                while block := os.read(descriptor, min(1024 * 1024, opened.st_size + 1 - total)):
                    total += len(block)
                    if total > opened.st_size:
                        raise ValueError('Host security input size changed during inspection')
                    hasher.update(block)
                    if content is not None:
                        content.extend(block)
                if total != opened.st_size:
                    raise ValueError('Host security input was truncated during inspection')
                digest = hasher.hexdigest()
            after = os.fstat(descriptor)
            after_stamp = trusted(after)
            if physical_path(path, directory=False) != path:
                raise ValueError('Host security input path changed during inspection')
            current = path.lstat()
            current_stamp = trusted(current)
            if before.st_dev != opened.st_dev or current.st_dev != opened.st_dev:
                raise ValueError('Host security input filesystem changed during inspection')
            replaced = ((current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                        or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino))
            if replaced:
                if (after_stamp != opened_stamp and not unlink_only(opened, after)):
                    raise ValueError('Host security input mutated during atomic replacement')
                if ((before.st_dev, before.st_ino) == (opened.st_dev, opened.st_ino)
                        and before_stamp != opened_stamp and not unlink_only(before, opened)):
                    raise ValueError('Host security input mutated while opening')
                self._file_cache.pop(key, None)
                return None
            if not before_stamp == opened_stamp == after_stamp == current_stamp:
                raise ValueError('Host security input changed in place during inspection')
            if maximum is None:
                self._file_cache[key] = opened_stamp, digest
            return digest, bytes(content) if content is not None else None
        finally:
            os.close(descriptor)

    def _trusted_interpreter(self, requested):
        """Resolve only root-trusted binfmt paths, without following unchecked links."""
        if (not _interpreter_path(requested) or not requested.startswith('/')
                or requested.startswith('//') or '..' in requested.split('/')
                or PurePosixPath(requested).as_posix() != requested):
            raise ValueError('Canonical absolute binfmt interpreter path required')
        if os.name != 'posix' or not all(hasattr(os, name) for name in
                ('O_PATH', 'O_NOFOLLOW', 'O_DIRECTORY', 'O_CLOEXEC', 'O_NONBLOCK')):
            raise ValueError('Linux no-follow descriptor inspection required for binfmt')
        path_flags = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptors, observations, links, directories = [], [], [], {}

        def retain(descriptor):
            descriptors.append(descriptor)
            return descriptor

        def observe(descriptor, parent, name, path):
            info = os.fstat(descriptor)
            observations.append((descriptor, parent, name, _interpreter_stamp(info)))
            if info.st_uid != 0:
                raise ValueError('Binfmt interpreter chain must be root-owned')
            # Linux ignores symlink mode bits (normally 0777). Its ownership
            # and the trusted, non-writable containing directory protect it.
            if not stat.S_ISLNK(info.st_mode) and stat.S_IMODE(info.st_mode) & 0o022:
                raise ValueError('Binfmt interpreter chain must not be group/world-writable')
            if stat.S_ISDIR(info.st_mode):
                directories[path] = _interpreter_owner(info)
            return info

        try:
            root = retain(os.open('/', path_flags | os.O_DIRECTORY))
            if not stat.S_ISDIR(observe(root, None, None, '/').st_mode):
                raise ValueError('Binfmt interpreter root must be a directory')
            parents = [('/', root)]
            pending = deque(requested.split('/')[1:])
            steps = 0
            while pending:
                steps += 1
                if steps > 256:
                    raise ValueError('Binfmt interpreter path exceeds traversal bound')
                name = pending.popleft()
                if name in ('', '.'):
                    continue
                if name == '..':
                    if len(parents) > 1:
                        parents.pop()
                    continue
                parent_path, parent = parents[-1]
                path = str(PurePosixPath(parent_path) / name)
                descriptor = retain(os.open(name, path_flags, dir_fd=parent))
                info = observe(descriptor, parent, name, path)
                if stat.S_ISLNK(info.st_mode):
                    if len(links) >= 32:
                        raise ValueError('Binfmt interpreter symlink cycle or depth exceeded')
                    # readlinkat(AT_EMPTY_PATH) reads this pinned O_PATH link,
                    # not a replacement selected through its original pathname.
                    target = os.readlink('', dir_fd=descriptor)
                    if not _interpreter_path(target) or target.startswith('//'):
                        raise ValueError('Invalid binfmt interpreter link target')
                    links.append({'path': path, 'target': target, **_interpreter_owner(info),
                                  'mtime_ns': info.st_mtime_ns, 'ctime_ns': info.st_ctime_ns})
                    if target.startswith('/'):
                        parents = parents[:1]
                    pending.extendleft(reversed(target.split('/')))
                    continue
                if pending:
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError('Non-directory in binfmt interpreter chain')
                    parents.append((path, descriptor))
                    continue
                if not stat.S_ISREG(info.st_mode) or not stat.S_IMODE(info.st_mode) & 0o111:
                    raise ValueError('Binfmt interpreter must end in a regular executable file')
                binary = retain(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
                                        | os.O_NONBLOCK, dir_fd=parent))
                opened = observe(binary, parent, name, path)
                stamp = _interpreter_stamp(info)
                if _interpreter_stamp(opened) != stamp:
                    raise ValueError('Binfmt interpreter changed while opening binary')
                key = ('binfmt-interpreter', path)
                cached = self._file_cache.get(key)
                if cached is not None and cached[0] == stamp:
                    digest = cached[1]
                else:
                    hasher = hashlib.sha256()
                    while chunk := os.read(binary, 1024 * 1024):
                        hasher.update(chunk)
                    digest = hasher.hexdigest()
                # Recheck every descriptor and its original directory entry;
                # trusting the final resolved pathname alone misses link swaps.
                for descriptor, parent, entry, before in observations:
                    current = (os.stat('/', follow_symlinks=False) if parent is None else
                               os.stat(entry, dir_fd=parent, follow_symlinks=False))
                    if (_interpreter_stamp(os.fstat(descriptor)) != before
                            or _interpreter_stamp(current) != before):
                        raise ValueError('Binfmt interpreter chain changed during inspection')
                self._file_cache[key] = stamp, digest
                return {'requested_path': requested, 'link_chain': links,
                        'resolved_path': path, 'binary_sha256': digest,
                        'binary_identity': {**_interpreter_owner(info), 'bytes': info.st_size,
                                            'mtime_ns': info.st_mtime_ns, 'ctime_ns': info.st_ctime_ns},
                        'directories': [{'path': item, **directories[item]}
                                        for item in sorted(directories)]}
            raise ValueError('Binfmt interpreter must end in a regular executable file')
        except OSError as error:
            raise ValueError('Binfmt interpreter chain unavailable or changed') from error
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def _binfmt_identity(self, target):
        name = self.binfmt_names[arch(target)]
        registration = Path('/proc/sys/fs/binfmt_misc') / name
        text = registration.read_text()
        lines = text.splitlines()
        interpreters = [line.split(' ', 1)[1] for line in lines if line.startswith('interpreter ')]
        flags = [line.split(':', 1)[1].strip() for line in lines if line.startswith('flags:')]
        if not lines or lines[0] != 'enabled' or len(interpreters) != 1 or len(flags) != 1 or 'F' not in flags[0]:
            raise ValueError('Cross-target binfmt not fixed/available for readonly chroot')
        interpreter = self._trusted_interpreter(interpreters[0])
        if registration.read_text() != text:
            raise ValueError('Binfmt registration changed during interpreter inspection')
        return {'mode': 'binfmt-qemu', 'name': name, 'registration': text,
                'interpreter_sha256': interpreter['binary_sha256'], 'interpreter': interpreter}

    def _binfmt_registry(self):
        """Observe every enabled kernel handler, retaining reported directory order."""
        root = Path('/proc/sys/fs/binfmt_misc')

        def info(path, *, directory=False):
            value = path.lstat()
            expected = stat.S_ISDIR if directory else stat.S_ISREG
            if (not expected(value.st_mode) or value.st_uid != 0
                    or stat.S_IMODE(value.st_mode) & 0o022):
                raise ValueError('Root-owned physical kernel binfmt inputs required')
            return value

        def entries():
            names = []
            for path in root.iterdir():
                name = path.name
                if path.parent != root or (name not in ('register', 'status') and not _binfmt_name(name)):
                    raise ValueError('Unsafe name in kernel binfmt registry')
                names.append(name)
                if len(names) > 258:
                    raise ValueError('Kernel binfmt handler count exceeds inspection bound')
            if len(names) != len(set(names)) or not {'register', 'status'} <= set(names):
                raise ValueError('Incomplete or inconsistent kernel binfmt directory')
            return names

        try:
            root_info = info(root, directory=True)
            status = root / 'status'
            status_info = info(status)
            if status.read_text(encoding='utf-8').strip() != 'enabled':
                raise ValueError('Kernel binfmt dispatch must be globally enabled')
            names = entries()
            enabled = []
            for name in names:
                if name in ('register', 'status'):
                    continue
                path = root / name
                before = info(path)
                text = path.read_text(encoding='utf-8')
                lines = text.splitlines()
                if (len(text) > 65536 or not lines or lines[0] not in ('enabled', 'disabled')
                        or _interpreter_stamp(info(path)) != _interpreter_stamp(before)):
                    raise ValueError('Kernel binfmt registration malformed or changed while reading')
                if lines[0] == 'enabled':
                    enabled.append({'name': name, 'registration': text, **_interpreter_owner(before),
                                    'mtime_ns': before.st_mtime_ns, 'ctime_ns': before.st_ctime_ns})
            if (entries() != names or status.read_text(encoding='utf-8').strip() != 'enabled'
                    or _interpreter_stamp(info(status)) != _interpreter_stamp(status_info)
                    or _interpreter_stamp(info(root, directory=True)) != _interpreter_stamp(root_info)):
                raise ValueError('Kernel binfmt registry changed during inspection')
            return {'schema_version': 'binfmt-registry-observation-0.1', 'status': 'enabled',
                    'enabled_registrations': enabled}
        except OSError as error:
            raise ValueError('Complete kernel binfmt registry inspection unavailable') from error

    def _active_profile(self, policy_sha256, boot_id):
        if self.apparmor_profiles_evidence is None:
            active = Path('/sys/kernel/security/apparmor/profiles').read_text().splitlines()
            if PROFILE + ' (enforce)' not in active:
                raise ValueError('Accepted AppArmor policy is not enforcing')
            return
        # Explicit root-published observation route, not a permission bypass or
        # a sudo command executed by the web/worker identity.
        _, content = self._trusted_input(self.apparmor_profiles_evidence, maximum=65536)
        value = json.loads(content.decode('utf-8'))
        expected = {'schema_version':'apparmor-profile-observation-0.1',
                    'profile':PROFILE, 'mode':'enforce', 'kernel_boot_id':boot_id,
                    'policy_sha256':policy_sha256}
        if (not isinstance(value,dict) or set(value) != set(expected)|{'observed_at'}
                or any(value.get(key) != item for key,item in expected.items())):
            raise ValueError('AppArmor observation does not match the current reviewed policy/kernel')
        stamp = datetime.fromisoformat(value['observed_at'].replace('Z','+00:00'))
        if stamp.tzinfo is None or not 0 <= (datetime.now(timezone.utc)-stamp).total_seconds() <= 30:
            raise ValueError('Root AppArmor profile observation is stale or from the future')

    def _node_identity(self):
        if os.name != 'posix' or os.getuid() == 0:
            raise ValueError('Unprivileged organizer identity on accepted Linux host required')
        host_arch = arch(platform.machine())
        policy_sha256 = self._trusted_file(self.apparmor_policy)
        boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        self._active_profile(policy_sha256,boot_id)
        cgroup_rows = Path('/proc/self/cgroup').read_text().splitlines()
        if len(cgroup_rows) != 1 or not cgroup_rows[0].startswith('0::'):
            raise ValueError('Accepted cgroup-v2 host required')
        registry = self._binfmt_registry()
        enabled = {item['name']: item['registration'] for item in registry['enabled_registrations']}
        modes = {}
        for target in self.targets:
            if target == host_arch:
                modes[target] = {'mode':'native'}
                continue
            if self.binfmt_names[target] not in enabled:
                raise ValueError('Selected binfmt handler absent from enabled kernel registry')
            selected = self._binfmt_identity(target)
            if enabled.get(selected['name']) != selected['registration']:
                raise ValueError('Selected binfmt handler absent or changed since kernel registry inspection')
            modes[target] = selected
        if self._binfmt_registry() != registry:
            raise ValueError('Kernel binfmt registry changed during host identity inspection')
        artifact_tools = self._artifact_tool_identity()
        return {'apparmor_policy_sha256':policy_sha256,
                'node_fingerprint':digest_json({
                    'machine_id_sha256':self._trusted_file(Path('/etc/machine-id')),
                    'host_arch':host_arch, 'kernel_release':platform.release(), 'kernel_boot_id':boot_id,
                    'apparmor_policy_sha256':policy_sha256,
                    'apparmor_profile':PROFILE, 'cgroup':'v2', 'target_execution':modes,
                    'binfmt_names':dict(self.binfmt_names), 'binfmt_registry':registry,
                    'artifact_tools':artifact_tools})}

    def _artifact_tool_identity(self):
        if self.artifact_tools is None:
            return None
        if (not isinstance(self.artifact_tools, dict)
                or set(self.artifact_tools) != {'dpkg_deb', 'libarchive'}):
            raise ValueError('Exact formal artifact tool inventory required')
        observed = {}
        for name, item in self.artifact_tools.items():
            if (not isinstance(item, dict) or set(item) != {'path', 'sha256', 'version'}
                    or not isinstance(item['path'], str) or not Path(item['path']).is_absolute()
                    or not isinstance(item['version'], str) or not item['version']
                    or re.fullmatch(r'[a-f0-9]{64}', str(item['sha256'])) is None):
                raise ValueError('Pinned physical artifact tool identity required')
            actual = self._trusted_file(Path(item['path']))
            if actual != item['sha256']:
                raise ValueError('Reviewed artifact inspection tool changed')
            observed[name] = {**item, 'sha256': actual}
        return observed

    def __call__(self):
        from backend.formal_runtime import implementation_digest
        from backend.constrained_isolation import launcher_implementation_digest
        facts = self._node_identity()
        images = {}
        host_arch = arch(platform.machine())
        docker_arch = {'aarch64':'arm64','x86_64':'amd64','riscv64':'riscv64'}[host_arch]
        for field in ('validator_image','agent_image','source_packaging_image'):
            requested = getattr(self.config, field)
            result = subprocess.run(['docker','image','inspect',requested,'--format','{{.Id}} {{.Os}} {{.Architecture}}'],
                capture_output=True,text=True,check=True,timeout=30,shell=False)
            if result.stdout.strip().split() != [requested,'linux',docker_arch]:
                raise ValueError('Pinned native host runtime image unavailable or architecture drifted')
            images[field] = requested
        if getattr(self.config, 'validator_attestations', None):
            case_images = sorted(self.config.validator_attestations)
            for requested in case_images:
                if requested in images.values():
                    continue
                result = subprocess.run(
                    ['docker', 'image', 'inspect', requested, '--format', '{{.Id}} {{.Os}} {{.Architecture}}'],
                    capture_output=True, text=True, check=True, timeout=30, shell=False)
                if result.stdout.strip().split() != [requested, 'linux', docker_arch]:
                    raise ValueError('Pinned Case Validator image unavailable or architecture drifted')
            images['case_validator_images'] = case_images
        self.guard.verify(self.config.model.runtime_root,self.config.model_runtime_sha256)
        return {**images, **facts, 'implementation_sha256':implementation_digest(),
                'launcher_implementation_sha256':launcher_implementation_digest(),
                'model_runtime_sha256':self.config.model_runtime_sha256}

    def verify_unchanged(self, current):
        """Cheap end-of-prepare witness: no image-inspect subprocesses."""
        facts = self._node_identity()
        if any(current.get(key) != value for key,value in facts.items()):
            raise ValueError('Host fingerprint changed during preparation')
        self.guard.verify(self.config.model.runtime_root,self.config.model_runtime_sha256)
