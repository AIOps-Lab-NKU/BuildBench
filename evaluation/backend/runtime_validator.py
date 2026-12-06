"""Capability-gated extension of the constrained Validator, not a VM bypass."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from backend.runtime_admission import Demand, GIB
from backend.runtime_baseline import physical_path, verify_metadata_view
from backend.formal_artifacts import (
    ArtifactIdentityError, FormalArtifactInfrastructureError, verify_formal_artifacts,
)
from backend.single_host_validator import PROFILE, SandboxConfig, SandboxValidator, physical, write_json

REQUIRED_CHECKS = frozenset({
    'boundary_verified', 'readonly_baseline_verified', 'source_replay_verified',
    'artifacts_verified', 'timeout_cleanup_verified', 'no_network_verified',
    'guest_arch_verified', 'dependencies_bootstrap_verified',
    'source_formats_verified', 'model_cleanup_verified', 'quota_verified',
})


def digest_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def arch(value):
    normalized = {'arm64': 'aarch64', 'amd64': 'x86_64'}.get(value, value)
    if normalized not in ('aarch64', 'x86_64', 'riscv64'):
        raise ValueError('Unsupported architecture; explicit capability acceptance required')
    return normalized


@dataclass(frozen=True)
class CaseResources:
    cpus: int = 2
    memory_bytes: int = 12 * GIB
    scratch_bytes: int = 8 * GIB
    output_bytes: int = GIB
    pids: int = 512
    build_timeout_seconds: int = 14400
    agent_timeout_seconds: int = 900
    workspace_bytes: int = GIB
    disk_bytes: int = 16 * GIB

    def validate(self):
        # Keep the existing constrained upper bounds; new profiles need their
        # own acceptance rather than an implicit widening of container policy.
        self.sandbox('sha256:' + '0' * 64).validate()
        if (type(self.agent_timeout_seconds) is not int or not 1 <= self.agent_timeout_seconds <= 3600
                or type(self.build_timeout_seconds) is not int or not 1 <= self.build_timeout_seconds <= 86400
                or type(self.workspace_bytes) is not int or not 0 < self.workspace_bytes <= 4 * GIB
                or type(self.disk_bytes) is not int or self.disk_bytes < self.workspace_bytes + self.output_bytes):
            raise ValueError('Explicit bounded Case resources required')

    def sandbox(self, image):
        return SandboxConfig(image, timeout_seconds=self.build_timeout_seconds + 300,
                             memory_bytes=self.memory_bytes, scratch_bytes=self.scratch_bytes,
                             cpus=self.cpus, pids=self.pids, output_bytes=self.output_bytes)

    def demand(self):
        self.validate()
        # Packager (2CPU/4GiB), Agent (1CPU/1GiB) and build are sequential.
        # tmpfs is charged WITHIN build memory, not extra "free" disk capacity.
        return Demand(max(2, self.cpus), max(4 * GIB, self.memory_bytes) + GIB,
                      self.disk_bytes)


@dataclass(frozen=True)
class CapabilityAcceptance:
    acceptance_id: str
    reviewer: str
    node_fingerprint: str
    host_arch: str
    target_arch: str
    execution_mode: str
    validator_image: str
    agent_image: str
    source_packaging_image: str
    implementation_sha256: str
    model_runtime_sha256: str
    resource_profile_sha256: str
    agent_view_mode: str
    projection_mode: str
    evidence_sha256: str
    checks: dict
    expires_at: str

    def require(self, *, current, target, resources, agent_view, projection, now=None):
        if (not self.acceptance_id or not self.reviewer
                or self.execution_mode not in ('native', 'binfmt-qemu')
                or self.agent_view_mode != agent_view or self.projection_mode != projection
                or self.resource_profile_sha256 != digest_json(asdict(resources))
                or set(self.checks) != REQUIRED_CHECKS
                or any(value is not True for value in self.checks.values())):
            raise ValueError('Incomplete or mismatched capability acceptance')
        for name in ('node_fingerprint', 'implementation_sha256', 'model_runtime_sha256',
                     'resource_profile_sha256', 'evidence_sha256'):
            if not re.fullmatch(r'[a-f0-9]{64}', getattr(self, name)):
                raise ValueError('Capability evidence must be pinned by SHA-256')
        for name in ('validator_image', 'agent_image', 'source_packaging_image'):
            if not re.fullmatch(r'sha256:[a-f0-9]{64}', getattr(self, name)):
                raise ValueError('Capability requires exact local image identities')
        expected = {name: getattr(self, name) for name in (
            'node_fingerprint', 'validator_image', 'agent_image', 'source_packaging_image',
            'implementation_sha256', 'model_runtime_sha256')}
        if current != expected:
            raise ValueError('Accepted host/runtime implementation has drifted')
        if arch(self.target_arch) != arch(target):
            raise ValueError('Target architecture has not passed acceptance')
        if (self.execution_mode == 'native') != (arch(self.host_arch) == arch(target)):
            raise ValueError('Acceptance emulation/native identity mismatch')
        expiry = datetime.fromisoformat(self.expires_at.replace('Z', '+00:00'))
        if expiry.tzinfo is None or expiry <= (now or datetime.now(timezone.utc)):
            raise ValueError('Capability acceptance has expired')


class FrozenEnvironmentValidator(SandboxValidator):
    """Only one additional allowed mount: immutable Case dependencies.

    All original parent inspect checks still run. Additional mounts are checked
    exactly, then removed ONLY from the metadata copy passed to the parent
    whose allowed-mount inventory predates this explicit extension.
    """
    def __init__(self, config, baseline, guard, baseline_digest, *, templates=None):
        super().__init__(config)
        self.baseline = physical_path(baseline)
        self.guard, self.baseline_digest = guard, baseline_digest
        self.templates = templates

    def _dependency_mount(self, case_root):
        if case_root != self.baseline and (self.baseline / 'dependencies').exists():
            return physical(self.baseline / 'dependencies')
        return None

    def command(self, name, case_root, task_root, patch):
        command = super().command(name, case_root, task_root, patch)
        deps = self._dependency_mount(case_root)
        if deps:
            index = command.index('--entrypoint')
            command[index:index] = ['--mount', f'type=bind,source={deps},target=/case/dependencies,readonly']
        return command

    def inspect(self, metadata, case_root, task_root, patch):
        allowed_security = {'no-new-privileges', 'no-new-privileges=true',
                            'no-new-privileges:true', 'apparmor=' + PROFILE}
        security = metadata['HostConfig'].get('SecurityOpt', [])
        if (not security or any(value not in allowed_security for value in security)
                or metadata['HostConfig'].get('LogConfig', {}).get('Type') != 'none'):
            raise ValueError('Default seccomp, accepted AppArmor and bounded/no daemon logging required')
        deps = self._dependency_mount(case_root)
        additions = [row for row in metadata['Mounts'] if row['Destination'] == '/case/dependencies']
        if deps:
            if (len(additions) != 1 or additions[0].get('Type') != 'bind'
                    or additions[0].get('Source') != str(deps) or additions[0].get('RW') is not False):
                raise ValueError('Exact readonly frozen-dependency mount required')
        elif additions:
            raise ValueError('Unexpected dependency mount')
        if len({row['Destination'] for row in metadata['Mounts']}) != len(metadata['Mounts']):
            raise ValueError('Duplicate mount destinations rejected')
        narrowed = {**metadata, 'Mounts': [row for row in metadata['Mounts'] if row not in additions]}
        audit = super().inspect(narrowed, case_root, task_root, patch)
        return {**audit, 'readonly_dependencies_from_frozen_baseline': bool(deps),
                'full_frozen_case_sha256': self.baseline_digest}

    def validate(self, case_dir, patch_path, output_dir):
        if self.templates is not None:
            if patch_path is not None:
                raise ValueError('Formal Debian template selection requires a clean assembled Case')
            self.guard.verify(self.baseline, self.baseline_digest)
            verify_metadata_view(self.baseline, case_dir)
            image, reason = self.templates.select(self.baseline, case_dir)
            validator = FrozenEnvironmentValidator(
                replace(self.config, image=image or self.config.image),
                self.baseline, self.guard, self.baseline_digest)
            write_json(output_dir.parent / (output_dir.name + '.environment-cache.json'),
                       {'selection': reason, 'cold_parent_image': self.config.image,
                        'selected_image': validator.config.image})
            return validator.validate(case_dir, patch_path, output_dir)
        self.guard.verify(self.baseline, self.baseline_digest)
        verify_metadata_view(self.baseline, case_dir)
        try:
            result = super().validate(case_dir, patch_path, output_dir)
            if result.get('status') == 'succeeded':
                try:
                    boundary_path = output_dir.parent / (output_dir.name + '.boundary.json')
                    if (boundary_path.is_symlink() or not boundary_path.is_file()
                            or boundary_path.stat().st_size > 1024 ** 2):
                        raise FormalArtifactInfrastructureError('Missing bounded host boundary receipt')
                    boundary = json.loads(boundary_path.read_text(encoding='utf-8'))
                    checked = verify_formal_artifacts(self.baseline, output_dir, result, boundary)
                    write_json(output_dir.parent / (output_dir.name + '.artifact-identity.json'),
                               {'verified': True, 'binaries': checked})
                except ArtifactIdentityError as error:
                    result = {**result, 'status': 'failed', 'artifact_validation_passed': False,
                              'message': 'Final binary identity/ISA check failed: ' + str(error),
                              'formal_artifact_policy': getattr(error, 'formal_artifact_policy', None)}
                except (FormalArtifactInfrastructureError, OSError, ValueError) as error:
                    result = {**result, 'status': 'infrastructure_error',
                              'artifact_validation_passed': False,
                              'message': 'Official binary identity/ISA could not be checked: ' + type(error).__name__,
                              'formal_artifact_policy': getattr(error, 'formal_artifact_policy', None)}
                if result.get('status') != 'succeeded':
                    write_json(output_dir.parent / (output_dir.name + '.artifact-identity.json'),
                               {'verified': False, 'status': result['status'], 'message': result['message'],
                                'policy': result.get('formal_artifact_policy')})
                    write_json(output_dir / 'build-result.json', result)
            return result
        finally:
            self.guard.verify(self.baseline, self.baseline_digest)
