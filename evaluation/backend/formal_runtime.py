"""Proposal executor for frozen formal Cases; dispatch remains a separate owner.

No server/store/queue imports, feature toggles, automatic paid retry or unsafe
Validator fallback. Integration must explicitly select this shared-kernel mode.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import importlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading

from backend.evaluation_runner import DockerAgentConfig, FormalCaseRunner, _initial_log
from backend.formal_model import FormalModelAgentExecutor, FormalModelSettings
from backend.formal_source import DVSourceAdapter, SourcePackagingConfig, SourcePackagingContainer
from backend.constrained_isolation import (
    FORMAL_MODEL_POLICY, MODE, backend_file, launcher_implementation_digest, resource_policy_payload,
)
from backend.runtime_admission import AdmissionController
from backend.runtime_baseline import FrozenBaselines, physical_path, sha256_file
from backend.runtime_validator import CaseResources, FrozenEnvironmentValidator, arch, digest_json
from backend.single_host_validator import write_json
from backend.submissions import ArchiveLimits, make_agent_read_only, safe_extract_zip
from backend.security import validate_isolation_attestation


def implementation_digest():
    """Includes the proposed source hooks AND the reused safety components."""
    names = ('formal_runtime', 'runtime_admission', 'runtime_baseline', 'runtime_validator', 'runtime_preflight',
             'constrained_isolation', 'security', 'evaluation_models', 'database',
             'evaluation_store', 'evaluation_scheduler', 'evaluation_worker', 'build_gateway',
             'formal_source', 'evaluation_runner', 'canonical_patch', 'source_projection',
             'single_host_validator', 'formal_model', 'formal_model_policy', 'development_validation_source',
             'development_validation_artifacts', 'formal_artifacts', 'submissions')
    names += ('formal_dependency_view', 'formal_dependency_control', 'formal_dependency_agent')
    names += ('formal_environment',)
    paths = {name + '.py': Path(importlib.import_module('backend.' + name).__file__)
             for name in names}
    paths.update({name: backend_file(name) for name in (
        'formal_model_process.py', 'formal_source_tool.py', 'formal_worker.py',
        'formal_worker_main.py')})
    return digest_json({name: sha256_file(path) for name, path in paths.items()})


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,199}', value):
        raise ValueError('Explicit safe task identity required')
    return value


class TrackedModelAttempt:
    def __init__(self, executor):
        self.executor, self.started = executor, False

    def run(self, **kwargs):
        self.started = True
        return self.executor.run(**kwargs)


@dataclass(frozen=True)
class _CheckedHost:
    facts: dict
    runtime_sha256: str
    launcher_sha256: str
    resource_policy_sha256: str


def require_cleanup_audit(path, flags):
    physical_path(path, directory=False)
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 2 * 1024**2):
        raise RuntimeError('Runtime cleanup audit is not a bounded independent file')
    payload = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(payload, dict) or any(payload.get(flag) is not True for flag in flags):
        raise RuntimeError('Runtime cleanup is uncertain; stop admission and review without retry')
    return payload


@dataclass(frozen=True)
class FrozenCase:
    snapshot_id: str
    case_id: str
    root: Path
    tree_sha256: str
    source_arch: str
    target_arch: str
    resources: CaseResources
    validator_image: str | None = None


@dataclass(frozen=True)
class FrozenAgent:
    team_id: str
    submission_id: str
    archive: Path
    archive_sha256: str


@dataclass(frozen=True)
class RuntimeConfig:
    kit_root: Path
    model: FormalModelSettings
    agent_image: str
    validator_image: str
    source_packaging_image: str
    model_runtime_sha256: str
    case_set_version: str
    case_set_digest: str
    protocol_config_hash: str
    agent_view_mode: str
    isolation_attestation: Path
    apparmor_policy_sha256: str
    model_call_policy: str
    projection_mode: str = 'none'
    validator_attestations: dict[str, Path] | None = None


class FormalRuntimeExecutor:
    """Implements existing CaseExecutor.prepare/run, without owning dispatch.

    live_identity() MUST be an organizer host preflight, not an echo of static
    acceptance fields. It returns node_fingerprint, image IDs, implementation
    and model-runtime hashes (see README). Tests inject all process boundaries.
    No native/cross switch is inferred or accepted without reviewed evidence.
    """
    def __init__(self, config: RuntimeConfig, *, cases, resolve_agent, acceptances,
                 live_identity, admission: AdmissionController,
                 model_factory=FormalModelAgentExecutor,
                 validator_factory=FrozenEnvironmentValidator,
                 packager_factory=SourcePackagingContainer,
                 runner_factory=FormalCaseRunner, entrypoint_checker=None):
        self.config, self.cases = config, dict(cases)
        self.resolve_agent, self.acceptances = resolve_agent, tuple(acceptances)
        self.live_identity, self.admission = live_identity, admission
        self.model_factory, self.validator_factory = model_factory, validator_factory
        self.packager_factory, self.runner_factory = packager_factory, runner_factory
        self.entrypoint_checker = entrypoint_checker or self._entrypoint
        self.baselines = FrozenBaselines()
        self._attempts, self._attempt_lock = set(), threading.Lock()
        self._prepare_identity = threading.local()
        if config.agent_view_mode != 'source-and-metadata-v1' or config.projection_mode not in ('none', 'copy-merge-v1'):
            raise ValueError('Runtime proposal requires the explicitly accepted lean source contract')
        if config.model_call_policy != FORMAL_MODEL_POLICY:
            raise ValueError('No unapproved per-Case model-call minimum; choose and approve the explicit formal policy')
        if not self.cases or any(key != case.snapshot_id for key, case in self.cases.items()):
            raise ValueError('Frozen snapshot-ID registry required')
        if len({case.case_id for case in self.cases.values()}) != len(self.cases):
            raise ValueError('Duplicate Case IDs rejected')

    def _entrypoint(self, agent_dir):
        environment = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}
        environment['PYTHONDONTWRITEBYTECODE'] = '1'
        result = subprocess.run([sys.executable, '-B', '-m', 'runner.check_agent',
                                 '--agent', str(agent_dir), '--entrypoint'],
                                cwd=physical_path(self.config.kit_root), env=environment,
                                capture_output=True, text=True, encoding='utf-8', errors='replace',
                                check=True, timeout=60)
        entry = tuple(line.strip() for line in result.stdout.splitlines() if line.strip())
        if not entry or entry[0] not in ('python', 'python3'):
            raise ValueError('Official managed Python entrypoint required')
        return entry

    def _agent(self, evaluation):
        expected = {'case_set_version': self.config.case_set_version,
                    'case_set_digest': self.config.case_set_digest,
                    'protocol_config_hash': self.config.protocol_config_hash,
                    'runtime_image_digest': self.config.agent_image,
                    'validator_image_digest': self.config.validator_image}
        if any(evaluation.get(key) != value for key, value in expected.items()):
            raise ValueError('Evaluation is not pinned to this accepted runtime/Case set')
        agent = self.resolve_agent(evaluation)
        if (agent.team_id != evaluation.get('owner_id') or agent.submission_id != evaluation.get('submission_id')
                or agent.archive_sha256 != evaluation.get('submission_sha256')):
            raise ValueError('Final immutable submission identity mismatch')
        for value in (agent.team_id, agent.submission_id, evaluation.get('evaluation_id')):
            identity(value)
        try:
            archive = physical_path(agent.archive, directory=False)
            if sha256_file(archive) != agent.archive_sha256:
                raise ValueError('Original Agent ZIP changed')
        except (OSError,ValueError):
            self.admission.drain()
            raise
        return agent

    def _fresh_host(self):
        self.baselines.verify(self.config.model.runtime_root, self.config.model_runtime_sha256)
        current = self.live_identity()
        required = {'validator_image': self.config.validator_image, 'agent_image': self.config.agent_image,
                    'source_packaging_image': self.config.source_packaging_image,
                    'implementation_sha256': implementation_digest(),
                    'model_runtime_sha256': self.config.model_runtime_sha256}
        if any(current.get(key) != value for key, value in required.items()):
            raise ValueError('Fresh runtime preflight disagrees with frozen configuration')
        launcher = launcher_implementation_digest()
        if (current.get('launcher_implementation_sha256') != launcher
                or current.get('apparmor_policy_sha256') != self.config.apparmor_policy_sha256):
            raise ValueError('Fresh launcher/AppArmor identity differs from reviewed implementation')
        resource_policy = resource_policy_payload(
            [item.resources for item in self.cases.values()],self.admission.policy)
        checked = _CheckedHost(current, required['implementation_sha256'], launcher, digest_json(resource_policy))
        self._check_isolation_attestations(checked)
        return checked

    def _check_isolation_attestations(self, current):
        attestations = self.config.validator_attestations or {
            self.config.validator_image: self.config.isolation_attestation
        }
        if self.config.validator_attestations and set(current.facts.get('case_validator_images', [])) != set(attestations):
            raise ValueError('Live host does not match the accepted Case Validator images')
        for image, attestation in attestations.items():
            error = validate_isolation_attestation(isolation_mode=MODE, attestation_path=attestation,
                validator_image_digest=image, protocol_config_hash=self.config.protocol_config_hash,
                runtime_implementation_sha256=current.runtime_sha256,
                launcher_implementation_sha256=current.launcher_sha256,
                apparmor_policy_sha256=self.config.apparmor_policy_sha256,
                resource_policy_sha256=current.resource_policy_sha256,
                node_fingerprint=current.facts['node_fingerprint'], formal_model_policy=self.config.model_call_policy)
            if error:
                raise ValueError(error)

    def check_case(self, case, *, current=None):
        # Reuse is internal to one preparation pass and this thread only; an
        # acceptance document (or an old dict of claimed facts) is not a probe.
        if current is None:
            current = self._fresh_host()
        elif current is not getattr(self._prepare_identity,'current',None):
            raise ValueError('Only this active preparation may reuse a checked host identity')
        for value in (case.snapshot_id,case.case_id):
            identity(value)
        case.resources.validate()
        arch(case.source_arch)
        target = arch(case.target_arch)
        self.baselines.verify(case.root,case.tree_sha256)
        spec = json.loads((case.root/'manifest.json').read_text(encoding='utf-8'))
        if (spec.get('case_id') != case.case_id
                or arch(spec.get('target_arch') or spec.get('build',{}).get('architecture')) != target
                or spec.get('build',{}).get('timeout_seconds') != case.resources.build_timeout_seconds):
            raise ValueError('Frozen Case identity/architecture/time budget mismatch')
        _initial_log(case.root)
        matches = []
        for acceptance in self.acceptances:
            if (arch(acceptance.target_arch) == target
                    and (case.validator_image is None or acceptance.validator_image == case.validator_image)
                    and acceptance.resource_profile_sha256 == digest_json(asdict(case.resources))
                    and acceptance.agent_view_mode == self.config.agent_view_mode
                    and acceptance.projection_mode == self.config.projection_mode):
                matches.append(acceptance)
        if len(matches) != 1:
            raise ValueError('Exactly one reviewed capability acceptance is required for this Case/profile')
        core_keys = ('validator_image','agent_image','source_packaging_image',
                     'implementation_sha256','model_runtime_sha256','node_fingerprint')
        facts = {key:current.facts[key] for key in core_keys}
        if case.validator_image is not None:
            if case.validator_image not in current.facts.get('case_validator_images', []):
                raise ValueError('Case Validator is absent from the accepted live image set')
            facts['validator_image'] = case.validator_image
        matches[0].require(current=facts,
                           target=target, resources=case.resources,
                           agent_view=self.config.agent_view_mode, projection=self.config.projection_mode)
        return matches[0]

    def prepare(self, evaluation):
        self._agent(evaluation)
        self.config.model.validate()
        physical_path(self.config.kit_root)
        if not callable(getattr(self.live_identity,'verify_unchanged',None)):
            raise ValueError('Prepare requires a live host probe with a fresh fingerprint witness')
        try:
            current = self._fresh_host()
        except Exception:
            self.admission.drain()
            raise
        self._prepare_identity.current = current
        try:
            for case in self.cases.values():
                self.check_case(case,current=current)
            self.live_identity.verify_unchanged(current.facts)
            # Configuration/code approval must still be valid at the end of a
            # potentially lengthy full-baseline scan. No Docker calls here.
            self._check_isolation_attestations(current)
        except BaseException:
            self.admission.drain()
            raise
        finally:
            del self._prepare_identity.current
        # Does not reserve a model call, pull images, launch builds or mutate a queue.

    def run(self, *, claim, evaluation, attempt_root):
        agent = self._agent(evaluation)
        case = self.cases[str(claim['case_snapshot_id'])]
        if (claim.get('evaluation_id') != evaluation.get('evaluation_id')
                or type(claim.get('attempt_count')) is not int or claim['attempt_count'] != 1
                or type(claim.get('case_ordinal')) is not int or claim['case_ordinal'] <= 0):
            raise ValueError('Only a first, identity-bound queued attempt is permitted; review interrupted costs')
        attempt_id = identity(claim.get('case_run_id'))
        attempt_root = physical_path(attempt_root)
        if any(attempt_root.iterdir()):
            raise ValueError('Fresh private attempt directory required')
        with self.admission.reserve(attempt_id, case.resources.demand()) as waited:
            # The one fresh per-attempt probe is AFTER any capacity wait and
            # BEFORE paid startup, not a snapshot from up to 30 minutes ago.
            try:
                agent = self._agent(evaluation)
                acceptance = self.check_case(case)
            except Exception:
                self.admission.drain()
                raise
            with self._attempt_lock:
                if attempt_id in self._attempts:
                    raise ValueError('Paid Case attempt must never be replayed automatically')
                self._attempts.add(attempt_id)
            marker = attempt_root / 'runtime-invocation.json'
            with marker.open('x', encoding='utf-8') as stream:
                json.dump({'case_run_id': attempt_id, 'automatic_retries': 0}, stream)
            marker.chmod(0o600)
            evidence = {'scope': 'formal-runtime-proposal', 'case_run_id': attempt_id,
                        'case_id': case.case_id, 'snapshot_id': case.snapshot_id,
                        'full_frozen_case_sha256': case.tree_sha256, 'archive_sha256': agent.archive_sha256,
                        'submission_id': agent.submission_id, 'team_id': agent.team_id,
                        'acceptance_id': acceptance.acceptance_id,
                        'capability_evidence_sha256': acceptance.evidence_sha256,
                        'implementation_sha256': implementation_digest(),
                        'launcher_implementation_sha256': launcher_implementation_digest(),
                        'isolation_mode': MODE, 'shared_kernel': True,
                        'formal_model_policy': self.config.model_call_policy,
                        'model_usage_used_as_repair_score': False,
                        'resources': asdict(case.resources), 'admission_wait_seconds': waited,
                        'automatic_retries': 0, 'build_feedback_attempt_limit': 0,
                        'agent_view_mode': self.config.agent_view_mode,
                        'projection_mode': self.config.projection_mode, 'state': 'preparing'}
            audit = attempt_root / 'runtime-audit.json'
            write_json(audit, evidence)
            try:
                extracted = attempt_root / 'agent'
                safe_extract_zip(agent.archive, extracted, ArchiveLimits())
                make_agent_read_only(extracted)
                entrypoint = self.entrypoint_checker(extracted)
                if not entrypoint or entrypoint[0] not in ('python', 'python3'):
                    raise ValueError('Managed Python Agent entrypoint required')
                resources = case.resources
                model = TrackedModelAttempt(self.model_factory(DockerAgentConfig(
                    self.config.agent_image, tuple(entrypoint), resources.agent_timeout_seconds,
                    memory='1g', cpus='1', pids_limit=128, workspace_bytes=resources.workspace_bytes),
                    self.config.model, team_id=agent.team_id,
                    run_id=str(evaluation['evaluation_id']), case_id=case.case_id,
                    model_call_policy=self.config.model_call_policy,
                    frozen_dependencies=physical_path(case.root/'dependencies')))
                validator = self.validator_factory(resources.sandbox(case.validator_image or self.config.validator_image),
                    case.root, self.baselines, case.tree_sha256)
                packager = self.packager_factory(SourcePackagingConfig(self.config.source_packaging_image))
                source = DVSourceAdapter(packager, agent_view_mode=self.config.agent_view_mode,
                    enable_source_projection=self.config.projection_mode == 'copy-merge-v1', readonly_dependencies=True)
                runner = self.runner_factory(model, validator, build_attempt_limit=0, source_adapter=source)
                evidence['state'] = 'running'
                write_json(audit, evidence)
                result = runner.run(case_run_id=attempt_id, case_ordinal=claim['case_ordinal'],
                    case_dir=case.root, agent_dir=extracted, output_dir=attempt_root / 'result',
                    case_metadata={'source_arch': case.source_arch, 'target_arch': case.target_arch})
                if model.started:
                    model_audit = require_cleanup_audit(attempt_root/'result/model-access.json', (
                        'task_credential_revoked', 'disposable_container_removed', 'model_runtime_removed'))
                    if model_audit.get('status') == 'model_usage_uncertain':
                        raise RuntimeError('Provider usage is uncertain; stop new starts and review without paid retry')
                for name in ('source-adapter/prepare.boundary.json',
                             'source-final/assembly.boundary.json', 'final-validation.boundary.json'):
                    boundary = attempt_root/'result/.internal'/name
                    if boundary.exists() or boundary.is_symlink():
                        require_cleanup_audit(boundary, ('container_removed',))
                evidence.update(state='completed', result=result.to_dict())
                return result
            except BaseException as error:
                # No exception handler resubmits, hides model costs or fabricates
                # success. Cleanup uncertainty stops new starts on this host.
                evidence.update(state='needs_operator_review', error_type=type(error).__name__)
                self.admission.drain()
                raise
            finally:
                try:
                    self.baselines.verify(case.root, case.tree_sha256)
                    if sha256_file(agent.archive) != agent.archive_sha256:
                        raise ValueError('Original Agent archive changed during attempt')
                    self.baselines.verify(self.config.model.runtime_root, self.config.model_runtime_sha256)
                    evidence['original_materials_unchanged'] = True
                except BaseException:
                    evidence.update(state='needs_operator_review', original_materials_unchanged=False)
                    self.admission.drain()
                    raise
                finally:
                    write_json(audit, evidence)
