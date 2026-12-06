"""Debian source adapter for the isolated formal Runner, reusing DV assembly.

Raw Case -> normalized editable Case -> canonical patch -> clean replay -> DV
source package/roundtrip -> independent constrained build. No Agent ZIP edits,
no path guessing, no source/build commands execute on the server host.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time

from backend.canonical_patch import CanonicalPatchError, generate_canonical_patch
from backend.development_validation_source import inspect_source_input
from backend.single_host_validator import physical, write_json

IGNORED = ('.pc', '.git', '__pycache__')


class SourceInfrastructureError(RuntimeError): pass


def checked_tree(root: Path, *, ignored=IGNORED, limit=2*1024**3):
    """No traversal through links; only contained relative source links survive."""
    if root.is_symlink() or not root.is_dir(): raise ValueError('Physical source tree required')
    base = root.resolve()
    source = base / 'input'
    if source.is_symlink(): raise ValueError('Editable input root must not be a symbolic link')
    result, total = {}, 0
    for count, path in enumerate(sorted(root.rglob('*'))):
        if count >= 100000: raise ValueError('Source tree entry limit exceeded')
        relative = path.relative_to(root)
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(path)
            if (not relative.parts or relative.parts[0] != 'input' or os.path.isabs(target)
                    or not path.resolve().is_relative_to(source.resolve())):
                raise ValueError('Source symbolic link escapes editable input')
            item = ('link', target)
        elif stat.S_ISREG(info.st_mode):
            total += info.st_size
            if total > limit: raise ValueError('Source tree size limit exceeded')
            if any(p in ignored for p in relative.parts): continue
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024*1024), b''): digest.update(block)
            item = ('file', digest.hexdigest(), bool(info.st_mode & 0o111))
        elif stat.S_ISDIR(info.st_mode): continue
        else: raise ValueError('Source tree contains a special file')
        if not any(p in ignored for p in relative.parts): result[relative.as_posix()] = item
    return result


@dataclass(frozen=True)
class SourcePackagingConfig:
    image: str
    timeout_seconds: int = 1200
    output_bytes: int = 2*1024**3
    def validate(self):
        if (not re.fullmatch(r'sha256:[a-f0-9]{64}', self.image)
                or type(self.timeout_seconds) is not int or not 0 < self.timeout_seconds <= 1800
                or type(self.output_bytes) is not int or not 0 < self.output_bytes <= 4*1024**3):
            raise ValueError('Pinned packaging image and explicit bounded limits required')


class SourcePackagingContainer:
    def __init__(self, config: SourcePackagingConfig):
        config.validate(); self.config = config
        if os.name != 'nt' and os.getuid() == 0:
            raise ValueError('Source packaging launcher must use an unprivileged organizer identity')
        self.module_root = Path(__file__).resolve().parent

    def docker(self, args, timeout=30):
        result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout, check=False)
        if result.returncode: raise SourceInfrastructureError('Scoped source-container operation failed: ' + args[0])
        return result.stdout

    def command(self, name, operation, baseline, submitted, output):
        args = ['create', '--name', name, '--pull', 'never', '--log-driver', 'none', '--network', 'none',
            '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--user', f'{os.getuid()}:{os.getgid()}', '--memory', str(4*1024**3), '--memory-swap', str(4*1024**3),
            '--cpus', '2', '--pids-limit', '256', '--ulimit', 'nofile=1024:1024',
            '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=67108864', '-w', '/',
            '-e', 'HOME=/tmp', '-e', 'LC_ALL=C.UTF-8', '-e', 'PYTHONPATH=/opt/bb-source',
            '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', 'PYTHONNOUSERSITE=1',
            '--mount', f'type=bind,source={baseline},target=/baseline,readonly',
            '--mount', f'type=bind,source={output},target=/output']
        if submitted: args += ['--mount', f'type=bind,source={submitted},target=/submitted,readonly']
        for filename in ('formal_source_tool.py', 'development_validation_source.py'):
            path = physical(self.module_root / filename, False)
            args += ['--mount', f'type=bind,source={path},target=/opt/bb-source/{filename},readonly']
        return args + ['--entrypoint', 'python3', self.config.image, '/opt/bb-source/formal_source_tool.py', operation]

    def inspect(self, row, baseline, submitted, output):
        h, c = row['HostConfig'], row['Config']
        expected = {'/baseline': (str(baseline), False), '/output': (str(output), True)}
        if submitted: expected['/submitted'] = (str(submitted), False)
        for name in ('formal_source_tool.py', 'development_validation_source.py'):
            expected['/opt/bb-source/' + name] = (str(self.module_root / name), False)
        actual = {m['Destination']: (m['Source'], m['RW']) for m in row['Mounts'] if m['Type'] == 'bind'}
        if (actual != expected or any(m['Type'] not in ('bind', 'tmpfs') for m in row['Mounts'])
                or h['Privileged'] or h['NetworkMode'] != 'none' or not h['ReadonlyRootfs'] or h.get('CapAdd')
                or 'ALL' not in h['CapDrop'] or not any(s.startswith('no-new-privileges') for s in h['SecurityOpt'])
                or h.get('Devices') or h.get('DeviceCgroupRules') or h.get('PidMode') or h.get('IpcMode') == 'host'
                or h['Memory'] != 4*1024**3 or h['MemorySwap'] != 4*1024**3 or h['NanoCpus'] != 2*10**9
                or h['PidsLimit'] != 256 or row['Image'] != self.config.image
                or h.get('Tmpfs') != {'/tmp':'rw,nosuid,nodev,noexec,size=67108864'}
                or h.get('LogConfig', {}).get('Type') != 'none'
                or c['User'] != f'{os.getuid()}:{os.getgid()}'):
            raise SourceInfrastructureError('Source packaging container policy mismatch')
        return {'network': 'none', 'privileged': False, 'capabilities': [], 'docker_socket_mounted': False,
                'exact_mounts_verified': True, 'image': self.config.image}

    def run(self, operation, baseline, output, submitted=None):
        if operation not in ('prepare', 'assemble'): raise ValueError('Unknown source operation')
        baseline = physical(baseline)
        if submitted: submitted = physical(submitted)
        parent = physical(output.parent)
        if output.exists() or output.is_symlink(): raise ValueError('Fresh source operation output required')
        output.mkdir(mode=0o700)
        name = 'bb-formal-source-' + secrets.token_hex(12)
        audit = {'operation': operation, 'container_name': name, 'container_removed': False, 'automatic_retries': 0}
        boundary = parent / (output.name + '.boundary.json')
        log_path = parent / (output.name + '.log')
        started = time.monotonic(); process = None; worker = None; overflow = threading.Event()
        def drain(pipe, log):
            total = 0
            try:
                while True:
                    chunk = pipe.read(65536)
                    if not chunk: break
                    left = max(0, 16*1024**2-total)
                    if left: log.write(chunk[:left]); log.flush(); total += min(left, len(chunk))
                    if len(chunk) > left: overflow.set()
            finally: pipe.close()
        try:
            self.docker(self.command(name, operation, baseline, submitted, output))
            audit.update(self.inspect(json.loads(self.docker(['inspect', name]))[0], baseline, submitted, output))
            write_json(boundary, audit)
            with log_path.open('xb') as log:
                process = subprocess.Popen(['docker', 'start', '-a', name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                worker = threading.Thread(target=drain, args=(process.stdout, log), daemon=True); worker.start()
                try:
                    while process.poll() is None:
                        if time.monotonic()-started > self.config.timeout_seconds or overflow.is_set():
                            raise SourceInfrastructureError('Source operation time/log safety limit exceeded')
                        total = 0
                        for count, path in enumerate(output.rglob('*')):
                            if count > 100000: raise SourceInfrastructureError('Source output entry limit exceeded')
                            try:
                                if path.is_file() and not path.is_symlink(): total += path.lstat().st_size
                            except (FileNotFoundError, NotADirectoryError):
                                continue  # dpkg-source creates/removes temporary extraction files.
                        if total > self.config.output_bytes: raise SourceInfrastructureError('Source output safety limit exceeded')
                        time.sleep(.25)
                    process.wait(timeout=10); worker.join(timeout=10)
                    if worker.is_alive(): raise SourceInfrastructureError('Source operation log did not stop')
                except BaseException:
                    self.docker(['rm', '-f', name], timeout=180)
                    process.wait(timeout=10); worker.join(timeout=10)
                    raise
            state = json.loads(self.docker(['inspect', '--format', '{{json .State}}', name]))
            if state.get('Running') or state.get('OOMKilled'): raise SourceInfrastructureError('Source operation did not finish cleanly')
            result = output / 'operation-result.json'
            if result.is_symlink() or not result.is_file() or result.stat().st_size > 1024**2:
                raise SourceInfrastructureError('Missing bounded source operation result')
            value = json.loads(result.read_text())
            audit['status'] = value.get('status')
            if value.get('status') == 'succeeded' and state['ExitCode'] != 0:
                raise SourceInfrastructureError('Source operation exit/result mismatch')
            return value
        finally:
            try:
                if self.docker(['ps', '-aq', '--filter', 'name=^/'+name+'$']).strip():
                    self.docker(['rm', '-f', name], timeout=180)
                if process: process.wait(timeout=10)
                if worker: worker.join(timeout=10)
                audit['container_removed'] = True
            finally:
                audit['elapsed_seconds'] = round(time.monotonic()-started, 2); write_json(boundary, audit)
            if not audit['container_removed']: raise SourceInfrastructureError('Source container cleanup not confirmed')


@dataclass(frozen=True)
class PreparedSourceCase:
    root: Path
    normalized: bool
    task_metadata: dict


class DVSourceAdapter:
    def __init__(self, packager, *, enable_source_projection=False,
                 agent_view_mode='legacy-full-case', readonly_dependencies=False):
        if agent_view_mode not in ('legacy-full-case', 'source-and-metadata-v1'):
            raise ValueError('Explicit supported Agent-view contract required')
        self.packager = packager
        self.enable_source_projection = enable_source_projection
        self.agent_view_mode = agent_view_mode
        if type(readonly_dependencies) is not bool or (readonly_dependencies and not self.lean_view):
            raise ValueError('Readonly dependency binds require the explicit lean host source view')
        self.readonly_dependencies = readonly_dependencies

    @property
    def lean_view(self):
        return self.agent_view_mode == 'source-and-metadata-v1'

    def snapshot_original(self, original, destination):
        if self.lean_view:
            # The executor must verify and retain this organizer-owned frozen
            # tree. It is never mounted writable into the Agent container.
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            return original
        if any(path.is_symlink() for path in original.rglob('*')):
            raise ValueError('Case snapshot contains a symbolic link')
        shutil.copytree(original, destination)
        return destination

    def copy_metadata(self, original, destination):
        excluded = {'input', 'dependencies'} if self.lean_view else {'input'}
        shutil.copytree(original, destination, ignore=lambda directory, names:
            list(excluded) if Path(directory) == original else [])
        if self.lean_view and (original / 'dependencies').exists():
            (destination / 'dependencies').mkdir()

    def copy_agent_case(self, prepared, destination):
        if self.lean_view or prepared.normalized:
            checked_tree(prepared.root)
        if not prepared.normalized and any(path.is_symlink() for path in prepared.root.rglob('*')):
            raise ValueError('Case snapshot contains a symbolic link')
        # Ordinary independent files only, including the optional dual source
        # views. Do not use os.link/copy-on-write assumptions for Agent files.
        shutil.copytree(prepared.root, destination, symlinks=prepared.normalized)

    def project_agent_view(self, prepared, worktree):
        if not self.enable_source_projection or not prepared.normalized:
            return None
        from backend.source_projection import RootInputProjection
        return RootInputProjection.create(prepared.root, worktree)

    @staticmethod
    def independent_build(validator, case, patch, output):
        payload = validator.validate(case, patch, output)
        # Match Development Validation: organizer-frozen dependency resolution
        # has not tested the repair and must not become a scored source failure.
        if payload.get('status') == 'unresolvable':
            payload = {**payload, 'status': 'infrastructure_error', 'raw_validator_status': 'unresolvable',
                       'message': 'Official frozen build dependencies could not be resolved before source compilation.'}
        return payload

    def prepare(self, original, stage):
        manifest = json.loads((original / 'manifest.json').read_text())
        recipe = str(manifest.get('build', {}).get('recipe') or '')
        if not recipe.endswith('.dsc'):
            prepared = original
            if self.lean_view:
                stage.mkdir(mode=0o700)
                prepared = stage / 'editable-original'
                self.copy_metadata(original, prepared)
                shutil.copytree(original / 'input', prepared / 'input')
                checked_tree(prepared)
            return PreparedSourceCase(prepared, False, {
                'source_layout': 'case-input', 'source_root': '/workspace/work/repo/input',
                **self.view_metadata()})
        stage.mkdir(mode=0o700)
        prepared = stage / 'editable-original'
        operation = self.packager.run('prepare', original, stage / 'prepare')
        if operation.get('status') != 'succeeded':
            raise SourceInfrastructureError(str(operation.get('message') or 'Official source preparation failed'))
        # No hardlinks: the immutable base and Agent workspace must never share
        # writable inodes. The official raw Case remains separate throughout.
        self.copy_metadata(original, prepared)
        shutil.copytree(stage / 'prepare/input', prepared / 'input', symlinks=True)
        checked_tree(prepared)
        metadata = operation['result']
        return PreparedSourceCase(prepared, True, {'source_layout': metadata['source_layout'],
            'source_root': metadata['source_root'], 'source_recipe': recipe,
            'source_format': metadata['format'], 'allowed_paths': ['input/**'],
            'ignored_bookkeeping': list(IGNORED), **self.view_metadata()})

    def view_metadata(self):
        if not self.lean_view:
            return {}
        extra = {}
        if self.readonly_dependencies:
            from backend.formal_dependency_view import VIEW, TARGET
            extra = {'binary_dependencies_view': VIEW, 'binary_dependencies_root': TARGET,
                     'binary_dependencies_readonly': True}
        return {'agent_view_contract': self.agent_view_mode,
                'environment_metadata_root': '/workspace/work/repo',
                'binary_dependencies_available_to_agent': self.readonly_dependencies,
                'binary_dependencies_available_to_final_validator': True, **extra}

    def generate_patch(self, prepared, worktree):
        try: checked_tree(worktree)
        except (OSError, ValueError, RuntimeError) as error: raise CanonicalPatchError(str(error)) from error
        return generate_canonical_patch(prepared.root, worktree, allow_unchanged_symlinks=prepared.normalized,
                                        ignored_parts=IGNORED if prepared.normalized else ('.git', '__pycache__'))

    def validate_final(self, prepared, original, worktree, patch_path, output, validator):
        if not prepared.normalized: return self.independent_build(validator, original, patch_path, output)
        started = time.monotonic()
        stage = output.parent / 'source-final'; stage.mkdir(mode=0o700)
        evidence = {'schema_version': '0.1', 'source_layout': 'unpacked-debian-source',
                    'canonical_patch_sha256': hashlib.sha256(patch_path.read_bytes()).hexdigest(),
                    'clean_replay_verified': False, 'roundtrip_verified': False}
        evidence_path = output.parent.parent / 'source-repair.json'
        try:
            expected = self.generate_patch(prepared, worktree)
            if expected.text.encode() != patch_path.read_bytes(): raise SourceInfrastructureError('Platform patch changed before replay')
            clean = stage / 'clean-source'
            shutil.copytree(prepared.root, clean, symlinks=True)
            environment = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
            environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                               GIT_CEILING_DIRECTORIES=str(clean.parent), GIT_CONFIG_COUNT='0')
            for flags in (['--check'], []):
                result = subprocess.run(['git', '-c', 'core.hooksPath='+os.devnull, '-c', 'core.fsmonitor=false',
                    'apply', '--whitespace=nowarn', *flags, str(patch_path.resolve())], cwd=clean, env=environment,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=60)
                if result.returncode: raise SourceInfrastructureError('Platform canonical patch failed clean replay')
            if checked_tree(clean) != checked_tree(worktree): raise SourceInfrastructureError('Clean replay changed or lost source modifications')
            evidence['clean_replay_verified'] = True
            operation = self.packager.run('assemble', original, stage / 'assembly', submitted=clean)
            if operation.get('status') != 'succeeded':
                return {'status': operation.get('status') if operation.get('status') in ('invalid_patch', 'infrastructure_error') else 'infrastructure_error',
                        'message': str(operation.get('message') or 'Source assembly failed'),
                        'duration_seconds': int(time.monotonic()-started)}
            assembly = operation['result']
            if assembly.get('roundtrip_verified') is not True: raise SourceInfrastructureError('Source assembly omitted roundtrip proof')
            built_case = stage / 'assembled-case'
            self.copy_metadata(original, built_case)
            shutil.copytree(stage / 'assembly/input', built_case / 'input', symlinks=True)
            checked_tree(built_case)
            inspect_source_input(original, built_case, verify_hashes=True)
            evidence.update(roundtrip_verified=True, assembly=assembly,
                            built_case_digest=hashlib.sha256(json.dumps(checked_tree(built_case), sort_keys=True).encode()).hexdigest(),
                            built_case_digest_scope='source-and-metadata-excluding-dependencies' if self.lean_view else 'full-case')
            # The target Validator sees clean assembled materials only, never
            # the Agent worktree. No compressed binary Git patch is invented.
            return self.independent_build(validator, built_case, None, output)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            evidence['error_type'] = type(error).__name__
            return {'status': 'infrastructure_error', 'message': 'Source replay/assembly failed: '+str(error)[:300],
                    'duration_seconds': int(time.monotonic()-started)}
        finally: write_json(evidence_path, evidence)
