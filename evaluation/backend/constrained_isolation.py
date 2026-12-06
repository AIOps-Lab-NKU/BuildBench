"""Truthful, separately approved shared-kernel container isolation attestation.

This is not a VM attestation and is never an unsafe-validator bypass. Local
document digests detect changes, not establish trust: approval/evidence files
must be organizer-owned and inaccessible to participant writes.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from backend.runtime_baseline import physical_path, sha256_file
from backend.runtime_validator import CaseResources, digest_json
from backend.runtime_admission import AdmissionPolicy
from backend.single_host_validator import CAPS, PROFILE

MODE = 'constrained_container'
FORMAL_MODEL_POLICY = 'formal-observe-only-v1'
STATEMENT = ('Untrusted builds share the host kernel in reviewed constrained '
             'containers. This is not VM isolation and does not provide a separate kernel boundary.')
CONTEXT_KEYS = ('validator_image_digest', 'protocol_config_hash',
                'runtime_implementation_sha256', 'launcher_implementation_sha256',
                'apparmor_policy_sha256', 'resource_policy_sha256', 'node_fingerprint',
                'formal_model_policy')
CHECKS = frozenset({'exact_mounts_verified', 'apparmor_enforced', 'seccomp_enforced',
                   'no_network', 'no_docker_socket', 'hidden_store_not_mounted',
                   'resource_enforcement', 'cleanup_verified', 'readonly_input_verified',
                   'default_factories_reviewed'})
MOUNT_POLICY = [
    {'target':'/case', 'scope':'single_case', 'readonly':True, 'optional':False},
    {'target':'/result', 'scope':'dedicated_case_output', 'readonly':False, 'optional':False},
    {'target':'/repair.diff', 'scope':'platform_canonical_patch', 'readonly':True, 'optional':True},
    {'target':'/case/dependencies', 'scope':'same_case_dependencies', 'readonly':True, 'optional':True},
]
BOUNDARY = {
    'schema_version':'constrained-container-0.1', 'isolation_mode':MODE,
    'provider':'reviewed_sandbox_validator', 'shared_kernel':True, 'vm_isolation':False,
    'kvm_acceleration':False, 'isolation_statement':STATEMENT,
    'privileged':False, 'readonly_rootfs':True, 'no_new_privileges':True,
    'network_mode':'none', 'seccomp':'docker-default', 'apparmor_profile':PROFILE,
    'docker_socket_exposed_to_agent':False, 'host_docker_socket_mounted_in_validator':False,
    'hidden_case_store_mounted_in_validator':False, 'gateway_socket_mounted_in_validator':False,
    'worker_reused_between_cases':False, 'container_discarded':True,
    'job_input_scope':'single_case', 'output_scope':'dedicated_directory',
    'pid_namespace':'private', 'ipc_namespace':'private', 'devices':[],
    'cap_drop':['ALL'], 'cap_add':list(CAPS), 'mount_policy':MOUNT_POLICY,
}


def backend_file(name):
    import backend
    for directory in backend.__path__:
        candidate = Path(directory) / name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    raise ValueError('Reviewed backend implementation is incomplete')


def launcher_implementation_digest():
    files = ('single_host_validator.py', 'runtime_validator.py', 'formal_source.py',
             'formal_source_tool.py', 'formal_model.py', 'formal_model_policy.py', 'formal_model_process.py',
             'runtime_preflight.py', 'constrained_isolation.py')
    files += ('formal_dependency_view.py',)
    return digest_json({name:sha256_file(backend_file(name)) for name in files})


def resource_policy_payload(profiles, admission):
    unique = {digest_json(asdict(profile)):asdict(profile) for profile in profiles}
    value = {'case_profiles':[unique[key] for key in sorted(unique)], 'admission':asdict(admission)}
    validate_resource_policy(value)
    return value


def validate_resource_policy(value):
    if not isinstance(value, dict) or set(value) != {'case_profiles','admission'}:
        raise ValueError('Explicit Case and admission limits required')
    profiles = value['case_profiles']
    if not isinstance(profiles, list) or not 1 <= len(profiles) <= 300 or not isinstance(value['admission'], dict):
        raise ValueError('Bounded nonempty resource profile inventory required')
    admission = AdmissionPolicy(**value['admission'])
    admission.validate()
    previous = None
    for row in profiles:
        if not isinstance(row, dict):
            raise ValueError('Resource limits must be structured')
        resource = CaseResources(**row)
        resource.validate()
        if asdict(resource) != row or asdict(admission) != value['admission']:
            raise ValueError('Complete exact resource profiles required')
        current = digest_json(row)
        if previous is not None and current <= previous:
            raise ValueError('Resource profiles must be unique and canonically sorted')
        previous = current
        demand = resource.demand()
        if (demand.cpus > admission.cpu_budget or demand.memory_bytes > admission.memory_budget
                or demand.disk_bytes > admission.disk_budget):
            raise ValueError('A Case profile cannot fit the approved admission budgets')


def file_security_error(info, *, uid, posix):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 2*1024**2):
        return 'Approval/evidence must be a bounded independent regular file'
    if posix and (info.st_uid not in (0,uid) or info.st_mode & 0o022):
        return 'Approval/evidence must be organizer-owned and not group/world writable'
    return None


def _read_trusted(path):
    path = physical_path(path, directory=False)
    before = path.lstat()
    uid = getattr(os,'getuid',lambda:0)()
    problem = file_security_error(before,uid=uid,posix=os.name=='posix')
    if problem:
        raise ValueError(problem)
    descriptor = os.open(path, os.O_RDONLY | getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_NONBLOCK',0))
    with os.fdopen(descriptor,'rb') as stream:
        actual = os.fstat(stream.fileno())
        if (actual.st_dev,actual.st_ino) != (before.st_dev,before.st_ino):
            raise ValueError('Approval changed during inspection')
        raw = stream.read(2*1024**2+1)
    if len(raw) > 2*1024**2 or path.is_symlink():
        raise ValueError('Approval exceeded its bound or changed into a link')
    def object_pairs(pairs):
        output = {}
        for key,value in pairs:
            if key in output:
                raise ValueError('Duplicate JSON approval field')
            output[key] = value
        return output
    return json.loads(raw.decode('utf-8'),object_pairs_hook=object_pairs)


def validate_constrained_attestation(*, attestation_path, context):
    """Return a participant-safe readiness error. Does not grant approval."""
    try:
        if not attestation_path or set(context) != set(CONTEXT_KEYS):
            raise ValueError('Constrained-container identity is incomplete')
        for key,value in context.items():
            pattern = r'sha256:[a-f0-9]{64}' if key == 'validator_image_digest' else r'[a-f0-9]{64}'
            if key == 'formal_model_policy':
                if value != FORMAL_MODEL_POLICY:
                    raise ValueError('A reviewed, explicit formal model-call policy is required')
            elif not isinstance(value,str) or not re.fullmatch(pattern,value):
                raise ValueError('Constrained-container digest identity is incomplete')
        from backend.formal_runtime import implementation_digest
        if (context['runtime_implementation_sha256'] != implementation_digest()
                or context['launcher_implementation_sha256'] != launcher_implementation_digest()):
            raise ValueError('Current runtime/launcher implementation differs from approval')
        path = Path(attestation_path)
        payload = _read_trusted(path)
        fields = (set(BOUNDARY) | set(CONTEXT_KEYS) | {'resource_policy','approved_by','approved_at',
                  'expires_at','evidence_file','evidence_sha256','document_sha256'})
        if not isinstance(payload,dict) or set(payload) != fields:
            raise ValueError('Constrained-container approval has unsupported or missing fields')
        for key,value in {**BOUNDARY,**context}.items():
            # bools must not be accepted as 0/1; nested policies are exact too.
            if json.dumps(payload.get(key),sort_keys=True) != json.dumps(value,sort_keys=True):
                raise ValueError('Constrained-container approval does not match ' + key)
        unsigned = dict(payload)
        document = unsigned.pop('document_sha256')
        if not isinstance(document,str) or not hmac.compare_digest(document,digest_json(unsigned)):
            raise ValueError('Constrained-container document digest is invalid')
        validate_resource_policy(payload['resource_policy'])
        if digest_json(payload['resource_policy']) != context['resource_policy_sha256']:
            raise ValueError('Approved resource limits differ from configuration')
        now = datetime.now(timezone.utc)
        approved = datetime.fromisoformat(payload['approved_at'].replace('Z','+00:00'))
        expires = datetime.fromisoformat(payload['expires_at'].replace('Z','+00:00'))
        if (not isinstance(payload['approved_by'],str) or not payload['approved_by'].strip()
                or approved.tzinfo is None or expires.tzinfo is None
                or not approved <= now < expires or expires <= approved):
            raise ValueError('Constrained-container review metadata is invalid or expired')
        name = payload['evidence_file']
        if (not isinstance(name,str) or PurePosixPath(name).name != name
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*\.json',name)):
            raise ValueError('Review evidence must be an adjacent bounded JSON file')
        evidence_path = path.parent/name
        evidence = _read_trusted(evidence_path)
        if (not isinstance(payload['evidence_sha256'],str)
                or not hmac.compare_digest(payload['evidence_sha256'],sha256_file(evidence_path))):
            raise ValueError('Constrained-container review evidence digest mismatch')
        if (not isinstance(evidence,dict) or set(evidence) != set(CONTEXT_KEYS)|{'schema_version','checks'}
                or evidence['schema_version'] != 'constrained-container-evidence-0.1'
                or any(evidence.get(key) != value for key,value in context.items())
                or not isinstance(evidence['checks'],dict) or set(evidence['checks']) != CHECKS
                or any(value is not True for value in evidence['checks'].values())):
            raise ValueError('Constrained-container enforcement evidence is incomplete')
        return None
    except (OSError,UnicodeError,ValueError,TypeError,AttributeError,KeyError):
        # Never echo approval paths or untrusted document values into the API.
        return 'Constrained-container isolation approval cannot be verified; operator review is required.'
