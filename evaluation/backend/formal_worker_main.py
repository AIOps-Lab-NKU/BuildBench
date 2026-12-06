"""Start the accepted formal consumer; default operation is read-only preflight."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import fields
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import shutil
import sys
import threading

from backend.evaluation_models import EvaluationConfig, stable_digest
from backend.formal_runtime import FrozenAgent, FrozenCase, RuntimeConfig, FormalRuntimeExecutor
from backend.formal_environment import EnvironmentTemplates
from backend.formal_model import FormalModelSettings
from backend.formal_model_policy import model_factory
from backend.formal_worker import OfficialEvaluationStore, OfficialWorkerPolicy, DrainingWorkerPool
from backend.runtime_admission import AdmissionController, AdmissionPolicy, LinuxResources
from backend.runtime_baseline import physical_path, sha256_file
from backend.runtime_preflight import HostIdentityProbe
from backend.runtime_validator import CaseResources, CapabilityAcceptance, FrozenEnvironmentValidator, arch
from backend.single_host_validator import PROFILE


DIRECTIONS = {(source, target) for source in ('aarch64', 'x86_64', 'riscv64')
              for target in ('aarch64', 'x86_64', 'riscv64') if source != target}
HISTORICAL_FAILURE_BASIS = 'reviewed-historical-target-package-failure'


def bounded_json(path, maximum=8 * 1024**2):
    path = physical_path(path, directory=False)
    if path.stat().st_size > maximum:
        raise ValueError('Organizer configuration exceeds its size bound')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate organizer configuration field')
            result[key] = value
        return result
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique)


def validate_selection(rows, public, scope='official-hidden-300'):
    if scope not in ('official-hidden-300', 'official-hidden-150'):
        raise ValueError('Unknown official Case-set scope')
    count = 150 if scope == 'official-hidden-150' else 300
    if len(rows) != count or len({r['case_id'] for r in rows}) != count:
        raise ValueError(f'Exactly {count} unique accepted hidden Cases required')
    if len({r['snapshot_id'] for r in rows if 'snapshot_id' in r}) not in (0, count):
        raise ValueError('Case snapshot IDs must be unique')
    directions = [(arch(r['source_arch']), arch(r['target_arch'])) for r in rows]
    packages = [r['package_name'].casefold() for r in rows]
    if count == 300 and len(set(packages)) != count:
        raise ValueError('The accepted hidden set must use 300 distinct packages')
    if count == 150 and len(set(zip(packages, directions))) != count:
        raise ValueError('The accepted 150-Case set requires unique package/direction pairs')
    public_ids = set(public['case_ids'])
    public_packages = {name.casefold() for name in public['package_names']}
    if len(public_ids) != 200 or not public_packages:
        raise ValueError('Public development exclusion proof is incomplete')
    if any(r['case_id'] in public_ids or r['package_name'].casefold() in public_packages for r in rows):
        raise ValueError('Hidden Case set overlaps the public development set')
    counts = Counter(directions)
    if set(counts) != DIRECTIONS:
        raise ValueError('All six ISA directions must be represented')
    if count == 300 and set(counts.values()) != {50}:
        raise ValueError('Each of the six ISA directions must contain exactly 50 Cases')


def load_runtime(manifest, *, database):
    scope = manifest.get('scope')
    if (manifest.get('schema_version') != 'buildbench.formal-runtime.v1'
            or scope not in ('official-hidden-300', 'official-hidden-150')):
        raise ValueError('Explicit accepted formal runtime manifest required')
    evaluation = dict(manifest['evaluation'])
    if set(evaluation) != {f.name for f in fields(EvaluationConfig)}:
        raise ValueError('Complete exact Evaluation configuration required')
    evaluation['case_ids'] = tuple(evaluation['case_ids'])
    configuration = EvaluationConfig(**evaluation)
    if not configuration.enabled or configuration.allow_unsafe_validator or configuration.feedback_policy != 'hidden':
        raise ValueError('Accepted private evaluation without unsafe bypass required')
    if manifest.get('automatic_retries') != 0 or manifest.get('build_feedback_attempt_limit') != 0:
        raise ValueError('Formal execution must preserve the accepted no-retry/no-build-feedback protocol')
    if (not isinstance(configuration.validator_image_digest, str)
            or re.fullmatch(r'sha256:[a-f0-9]{64}', configuration.validator_image_digest) is None
            or not isinstance(configuration.isolation_apparmor_policy_sha256, str)
            or re.fullmatch(r'[a-f0-9]{64}', configuration.isolation_apparmor_policy_sha256) is None):
        raise ValueError('Exact Validator image and AppArmor policy SHA-256 pins required')
    pins = {'validator_image_digest': configuration.validator_image_digest,
            'apparmor_profile': PROFILE,
            'apparmor_policy_sha256': configuration.isolation_apparmor_policy_sha256}
    if any(manifest.get(key) != value for key, value in pins.items()):
        raise ValueError('Runtime material pins differ from Evaluation configuration or actual runtime profile')
    rows = manifest['cases']
    exclusion_path = Path(manifest['public_exclusion_file'])
    if sha256_file(exclusion_path) != manifest['public_exclusion_sha256']:
        raise ValueError('Public exclusion proof changed')
    validate_selection(rows, bounded_json(exclusion_path), scope)
    if tuple(r['snapshot_id'] for r in rows) != configuration.case_ids:
        raise ValueError('Runtime Case order differs from the official queue configuration')
    case_binding = [{'snapshot_id': r['snapshot_id'], 'case_id': r['case_id'],
                     'tree_sha256': r['tree_sha256']} for r in rows]
    template_registry = None
    validator_attestations = {}
    if scope == 'official-hidden-150':
        template_registry = Path(manifest['environment_template_registry'])
        template_digest = manifest['environment_template_registry_sha256']
        if sha256_file(template_registry) != template_digest:
            raise ValueError('Frozen environment template registry changed')
        for binding, row in zip(case_binding, rows, strict=True):
            binding['validator_image'] = row['validator_image']
        case_binding = {'cases': case_binding, 'environment_template_registry_sha256': template_digest}
        validator_attestations = {
            image: Path(path) for image, path in manifest['validator_image_attestations'].items()
        }
        required_images = {r['validator_image'] for r in rows} | {configuration.validator_image_digest}
        if (validator_attestations.keys() != required_images
                or validator_attestations[configuration.validator_image_digest] != Path(configuration.isolation_attestation)
                or any(re.fullmatch(r'sha256:[a-f0-9]{64}', image) is None for image in required_images)):
            raise ValueError('Exact per-image isolation acceptances required for the 150-Case runtime')
    case_set_digest = stable_digest(case_binding)
    if case_set_digest != configuration.case_set_digest:
        raise ValueError('Accepted Case-set digest mismatch')
    materials_path = Path(manifest['material_acceptance_file'])
    if sha256_file(materials_path) != manifest['material_acceptance_sha256']:
        raise ValueError('Material acceptance evidence changed')
    materials = bounded_json(materials_path)
    if (not isinstance(materials, dict) or materials.get('schema_version') != 'material-freeze-proposal-v1'
            or materials.get('evidence_scope') != 'material-evidence-only-not-runtime-or-isolation-acceptance'
            or any(materials.get(key) != value for key, value in pins.items())):
        raise ValueError('Policy-bound material schema and matching top-level runtime pins required')
    facts = materials.get('cases', {})
    required = ('source_hashes_verified', 'dependencies_payload_verified', 'resolver_passed',
                'target_baseline_reached_real_build', 'target_baseline_source_failure_confirmed')
    if (materials.get('scope') != 'accepted-before-participant-execution'
            or not isinstance(facts, dict)
            or set(facts) != {r['case_id'] for r in rows}
            or any(not isinstance(facts[r['case_id']], dict)
                   or any(facts[r['case_id']].get(k) is not True for k in required) for r in rows)):
        raise ValueError('Every selected Case needs complete environment and negative-baseline evidence')
    for row in rows:
        fact = facts[row['case_id']]
        case_pins = dict(pins)
        if scope == 'official-hidden-150':
            case_pins['validator_image_digest'] = row['validator_image']
        if (not isinstance(row['tree_sha256'], str)
                or re.fullmatch(r'[a-f0-9]{64}', row['tree_sha256']) is None
                or fact.get('frozen_tree_sha256') != row['tree_sha256']
                or any(fact.get(key) != value for key, value in case_pins.items())):
            raise ValueError('Every Case material tree/image/profile/policy must match the frozen runtime')
        historical = (scope == 'official-hidden-150'
                      and fact.get('target_failure_evidence_basis') == HISTORICAL_FAILURE_BASIS)
        if historical:
            if not all(isinstance(fact.get(key), str) and re.fullmatch(r'[a-f0-9]{64}', fact[key])
                       for key in ('initial_target_log_sha256', 'manual_approval_record_sha256')):
                raise ValueError('Historical target failure requires the exact reviewed log and approval')
        elif (fact.get('validator_image_binding') != 'exact-baseline-boundary-image'
              or fact.get('target_policy_binding') != 'root-observer-before-after-and-boundary-profile'
              or fact.get('target_baseline_bootstrap_completed') is not True
              or fact.get('target_baseline_bootstrap_evidence_basis') not in (
                    'normal-debootstrap-completion-before-package-build-v1',
                    'debootstrap-not-required-by-config-or-runtime-marker-v1')):
            raise ValueError('Every Case material tree/image/profile/policy must match the frozen runtime')
    cases = {}
    case_root = physical_path(Path(manifest['case_root']))
    for row in rows:
        case_pins = dict(pins)
        case_image = row.get('validator_image') if scope == 'official-hidden-150' else None
        if case_image is not None:
            case_pins['validator_image_digest'] = case_image
        resources = CaseResources(**row['resources'])
        resources.validate()
        path = physical_path(case_root / row['case_id'])
        if not path.is_relative_to(case_root):
            raise ValueError('Case snapshot escaped the accepted root')
        source_manifest = bounded_json(path / 'manifest.json')
        if (source_manifest.get('case_id') != row['case_id'] or source_manifest.get('package_type') != 'deb'
                or not str(source_manifest.get('build', {}).get('recipe', '')).endswith('.dsc')):
            raise ValueError('This accepted hidden set requires Debian source and binary artifact verification')
        environment = bounded_json(path / 'environment.json')
        if (environment.get('environment_scope') != scope
                or environment.get('case_id') != row['case_id']
                or arch(environment.get('source_arch')) != arch(row['source_arch'])
                or arch(environment.get('target_arch')) != arch(row['target_arch'])
                or any(environment.get(key) != value for key, value in case_pins.items())):
            raise ValueError('Frozen Case environment metadata differs from its official runtime pins/identity')
        fact = facts[row['case_id']]
        if scope == 'official-hidden-150' and fact.get('target_failure_evidence_basis') == HISTORICAL_FAILURE_BASIS:
            log = physical_path(path / 'target/failure/build.log', directory=False)
            if (environment.get('initial_target_log_basis') != HISTORICAL_FAILURE_BASIS
                    or environment.get('initial_target_log') != 'target/failure/build.log'
                    or log.stat().st_size > 256 * 1024**2
                    or sha256_file(log) != fact['initial_target_log_sha256']):
                raise ValueError('Frozen Agent initial build log differs from the reviewed target failure')
        cases[row['snapshot_id']] = FrozenCase(row['snapshot_id'], row['case_id'], path,
            row['tree_sha256'], row['source_arch'], row['target_arch'], resources,
            validator_image=case_image)
    model_options = dict(manifest['model'])
    if scope == 'official-hidden-150' and model_options.setdefault('upstream_model', 'gpt-6.1-sol') != 'gpt-6.1-sol':
        raise ValueError('The official 150-Case runtime requires gpt-6.1-sol')
    model_options['runtime_root'] = Path(model_options['runtime_root'])
    model_options['key_file'] = Path(model_options['key_file'])
    model = FormalModelSettings(**model_options)
    model.validate()
    settings = RuntimeConfig(kit_root=Path(manifest['kit_root']), model=model,
        agent_image=configuration.runtime_image_digest, validator_image=configuration.validator_image_digest,
        source_packaging_image=manifest['source_packaging_image'],
        model_runtime_sha256=manifest['model_runtime_sha256'],
        case_set_version=configuration.case_set_version, case_set_digest=configuration.case_set_digest,
        protocol_config_hash=configuration.protocol_config_hash, agent_view_mode=manifest['agent_view_mode'],
        projection_mode=manifest['source_projection_mode'],
        isolation_attestation=Path(configuration.isolation_attestation),
        apparmor_policy_sha256=configuration.isolation_apparmor_policy_sha256,
        model_call_policy=configuration.formal_model_policy,
        validator_attestations=validator_attestations)
    output = physical_path(Path(manifest['output_root']))
    policy = AdmissionPolicy(**manifest['admission'])
    admission = AdmissionController(policy, LinuxResources(output))
    submission_root = physical_path(Path(manifest['submission_root']))
    def agent(evaluation):
        # Identity/proof was pinned by atomic dispatch; bytes are rechecked by
        # the runtime immediately before each immutable attempt.
        sid = str(evaluation['submission_id'])
        if not sid or any(c not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-' for c in sid):
            raise ValueError('Invalid immutable submission identity')
        archive = submission_root / sid / 'agent-submission.zip'
        return FrozenAgent(str(evaluation['owner_id']), sid, archive, str(evaluation['submission_sha256']))
    probe = HostIdentityProbe(settings, apparmor_policy=Path(manifest['apparmor_policy']),
        apparmor_profiles_evidence=Path(manifest['apparmor_profiles_evidence']),
        targets={r['target_arch'] for r in rows}, binfmt_names=manifest.get('binfmt_names'),
        artifact_tools=manifest['artifact_tools'])
    if probe._trusted_file(probe.apparmor_policy) != configuration.isolation_apparmor_policy_sha256:
        raise ValueError('Actual root-owned AppArmor policy bytes differ from the accepted material/config pin')
    tools = probe._artifact_tool_identity()
    if tools is None:
        raise ValueError('Reviewed formal artifact tools are required before execution')
    # The payload scanner must load the exact library observed by the host probe.
    configured_library = os.environ.get('BB_FORMAL_ARTIFACT_LIBARCHIVE')
    if configured_library not in (None, tools['libarchive']['path']):
        raise ValueError('Artifact parser environment differs from the accepted library')
    os.environ['BB_FORMAL_ARTIFACT_LIBARCHIVE'] = tools['libarchive']['path']
    executable = shutil.which('dpkg-deb')
    if executable is None or Path(executable).resolve() != Path(tools['dpkg_deb']['path']):
        raise ValueError('Host dpkg-deb differs from the accepted executable')
    validator_factory = FrozenEnvironmentValidator
    if template_registry is not None:
        templates = EnvironmentTemplates(bounded_json(template_registry), cases.values(),
                                         configuration.validator_image_digest)
        validator_factory = partial(FrozenEnvironmentValidator, templates=templates)
    executor = FormalRuntimeExecutor(settings, cases=cases, resolve_agent=agent,
        acceptances=[CapabilityAcceptance(**r) for r in manifest['architecture_acceptances']],
        live_identity=probe, admission=admission,
        validator_factory=validator_factory,
        model_factory=model_factory(concurrency=manifest['model_concurrency'], on_infrastructure=admission.drain))
    error = configuration.readiness_error()
    if error:
        raise ValueError(error)
    # Reuse the executor's full-byte guard so later prepare/attempt checks keep
    # their mutation protection without an unnecessary second full hash pass.
    for case in executor.cases.values():
        executor.baselines.verify(case.root, case.tree_sha256)
    return configuration, executor, output, admission


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args()
    if sha256_file(args.manifest) != args.manifest_sha256:
        parser.error('Accepted runtime manifest changed')
    manifest = bounded_json(args.manifest)
    if args.execute and manifest.get('scope') == 'official-hidden-150':
        from backend.final_submissions import DEADLINE
        if manifest.get('not_before_utc') != DEADLINE.isoformat() or datetime.now(timezone.utc) < DEADLINE:
            parser.error('The 150-Case formal worker can execute only after the final submission deadline')
    database = os.environ.get('BB_DATABASE_URL', '')
    if args.execute and not database.startswith(('postgresql://', 'postgres://')):
        parser.error('Production PostgreSQL queue is required; no fallback database is allowed')
    configuration, executor, output, admission = load_runtime(manifest, database=database)
    if not args.execute:
        current = executor._fresh_host()
        executor._prepare_identity.current = current
        try:
            for case in executor.cases.values():
                executor.check_case(case, current=current)
            executor.live_identity.verify_unchanged(current.facts)
        finally:
            del executor._prepare_identity.current
        print(json.dumps({'status': 'preflight_passed', 'cases': len(executor.cases), 'model_calls': 0, 'builds': 0}))
        return
    import fcntl
    lock = os.open(output / 'worker.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = OfficialEvaluationStore(database, competition_id=manifest['competition_id'], configuration=configuration)
        store.require_no_interrupted_attempts()
        stop = threading.Event()
        worker = OfficialWorkerPolicy(output, concurrency=manifest['worker_concurrency'])
        if worker.concurrency > admission.policy.max_concurrency:
            raise ValueError('Worker fanout must not exceed the accepted admission ceiling')
        pool = DrainingWorkerPool(store=store, executor=executor, config=worker,
            evaluation_config=configuration, stop_event=stop)
        signal.signal(signal.SIGTERM, pool.signal_shutdown)
        signal.signal(signal.SIGINT, pool.signal_shutdown)
        pool.run_forever()
    finally:
        os.close(lock)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('Formal worker requires organizer review: ' + type(error).__name__, file=sys.stderr)
        raise SystemExit(2)
