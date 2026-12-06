"""One explicit immutable same-Case dependency bind for the model Agent."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

VIEW = 'readonly-frozen-bind-v1'
TARGET = '/workspace/work/repo/dependencies'
LABELS = ('team_id', 'run_id', 'case_id')


def physical_directory(value):
    path = Path(value)
    if (not path.is_absolute() or '..' in path.parts or path.is_symlink()
            or any(p.is_symlink() for p in path.parents)
            or (os.name == 'posix' and any(c in str(path) for c in ':,\r\n\x00'))
            or not stat.S_ISDIR(path.stat().st_mode)):
        raise ValueError('Physical absolute dependency-view directory required')
    return path


def dependency_source(value, case_id):
    """Parent owns the full frozen-tree check. No binary scan/copy/hash here."""
    path = physical_directory(value)
    manifest = path.parent/'manifest.json'
    info = manifest.lstat()
    if (path.name != 'dependencies' or manifest.is_symlink() or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or not 0 < info.st_size <= 1024**2
            or json.loads(manifest.read_text(encoding='utf-8')).get('case_id') != case_id):
        raise ValueError('Only this parent-verified frozen Case dependency directory is allowed')
    return path


def mountpoint(workspace, source):
    workspace = physical_directory(workspace)
    point = physical_directory(workspace/'work/repo/dependencies')
    if (source.is_relative_to(workspace) or workspace.is_relative_to(source)
            or next(point.iterdir(), None) is not None):
        raise ValueError('Separate frozen source and empty physical dependency mountpoint required')
    return point


def bind_args(value, workspace, case_id):
    if value is None:
        return []
    source = dependency_source(value, case_id)
    mountpoint(workspace, source)
    return ['--mount', f'type=bind,source={source},target={TARGET},readonly']


def inspect_model(metadata, root, runtime, agent, workspace, image, *,
                  frozen_dependencies, case_id, hosted_inspect):
    mounts = metadata['Mounts']
    if (not isinstance(mounts, list) or any(not isinstance(m, dict) for m in mounts)
            or len({m['Destination'] for m in mounts}) != len(mounts)):
        raise ValueError('Duplicate/invalid Agent mount destinations rejected')
    security = metadata['HostConfig'].get('SecurityOpt', [])
    allowed = {'no-new-privileges', 'no-new-privileges=true', 'no-new-privileges:true'}
    if not security or any(value not in allowed for value in security):
        raise ValueError('Only the current Hosted default-seccomp/no-new-privileges policy is allowed')
    host=metadata['HostConfig']
    if (host.get('Tmpfs')!={'/tmp':'rw,nosuid,nodev,size=64m'}
            or host.get('LogConfig',{}).get('Type')!='none'
            or any(m['Type']=='tmpfs' and m['Destination']!='/tmp' for m in mounts)):
        raise ValueError('Exact current Hosted tmpfs/no-logging policy required')
    extra = [m for m in mounts if m['Destination'] == TARGET]
    if frozen_dependencies is None:
        if extra:
            raise ValueError('Unexpected dependency bind without a frozen source')
        return hosted_inspect(metadata, root, runtime, agent, workspace, image)
    source = dependency_source(frozen_dependencies, case_id)
    mountpoint(workspace, source)
    if (len(extra) != 1 or extra[0].get('Type') != 'bind' or extra[0].get('Source') != str(source)
            or extra[0].get('RW') is not False or extra[0].get('Propagation') != 'rprivate'):
        raise ValueError('Exactly one same-Case readonly private frozen-dependency bind required')
    # Run EVERY original check, after narrowing only this verified extension.
    narrowed = {**metadata, 'Mounts': [m for m in mounts if m is not extra[0]]}
    audit = hosted_inspect(narrowed, root, runtime, agent, workspace, image)
    return {**audit, 'binary_dependencies_available_to_agent': True,
            'binary_dependencies_readonly': True, 'binary_dependencies_view': VIEW,
            'frozen_dependencies_source': str(source), 'frozen_dependencies_target': TARGET}


def verified_view(audit, source):
    facts = audit.get('docker_config', {})
    return (isinstance(facts, dict) and facts.get('binary_dependencies_available_to_agent') is True
            and facts.get('binary_dependencies_readonly') is True and facts.get('binary_dependencies_view') == VIEW
            and facts.get('frozen_dependencies_source') == str(source)
            and facts.get('frozen_dependencies_target') == TARGET)
