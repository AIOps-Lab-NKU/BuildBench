"""Inert local material fixtures; every process/model/host boundary is mocked."""
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import formal_worker_main as main
from backend.constrained_isolation import FORMAL_MODEL_POLICY
from backend.evaluation_models import EvaluationConfig, stable_digest
from backend.formal_worker_main import validate_selection, DIRECTIONS
from backend.runtime_baseline import _scan, physical_path, sha256_file
from backend.runtime_validator import CaseResources, REQUIRED_CHECKS


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True) + '\n', encoding='utf-8')


def tree_digest(path):
    hashes = _scan(path, hash_files=True)[1]
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.rows = []
        for source, target in sorted(DIRECTIONS):
            for i in range(50):
                self.rows.append({'case_id': f'{source}-{target}-{i}',
                    'package_name': f'pkg-{source}-{target}-{i}', 'source_arch': source, 'target_arch': target})
        self.public = {'case_ids': [f'public-{i}' for i in range(200)],
                       'package_names': [f'public-pkg-{i}' for i in range(188)]}

    def test_all_six_balanced_directions_and_unique_packages(self):
        validate_selection(self.rows, self.public)

    def test_incomplete_set_cannot_be_started(self):
        with self.assertRaises(ValueError):
            validate_selection(self.rows[:-4], self.public)

    def test_no_repeated_package_to_fill_a_direction(self):
        self.rows[-1]['package_name'] = self.rows[0]['package_name']
        with self.assertRaises(ValueError):
            validate_selection(self.rows, self.public)

    def test_public_overlap_is_rejected_by_package_too(self):
        self.rows[-1]['package_name'] = 'public-pkg-0'
        with self.assertRaises(ValueError):
            validate_selection(self.rows, self.public)

    def test_public_package_exclusion_casefolds_both_sides(self):
        for hidden, public in (('PUBLIC-pkg-0', 'public-pkg-0'), ('public-pkg-0', 'PUBLIC-PKG-0')):
            with self.subTest(hidden=hidden, public=public):
                self.rows[-1]['package_name'] = hidden
                self.public['package_names'][0] = public
                with self.assertRaisesRegex(ValueError, 'overlaps'):
                    validate_selection(self.rows, self.public)

    def test_casefold_package_variants_cannot_fill_the_unique_quota(self):
        self.rows[-1]['package_name'] = self.rows[0]['package_name'].upper()
        with self.assertRaisesRegex(ValueError, 'distinct packages'):
            validate_selection(self.rows, self.public)

    def test_balanced_total_alone_does_not_bypass_direction_quota(self):
        self.rows[-1]['source_arch'] = 'x86_64'
        self.rows[-1]['target_arch'] = 'aarch64'
        with self.assertRaises(ValueError):
            validate_selection(self.rows, self.public)

    def test_150_cases_allow_a_package_in_different_directions(self):
        cases = [r for i, r in enumerate(self.rows) if i % 50 < 25]
        cases[25]['package_name'] = cases[0]['package_name']
        validate_selection(cases, self.public, 'official-hidden-150')
        cases[1]['package_name'] = cases[0]['package_name']
        with self.assertRaisesRegex(ValueError, 'package/direction'):
            validate_selection(cases, self.public, 'official-hidden-150')


class MaterialLoaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = Path(__file__).resolve().parents[1] / 'test-scratch'
        scratch.mkdir(exist_ok=True)
        cls.addClassCleanup(lambda: scratch.rmdir() if scratch.exists() and not any(scratch.iterdir()) else None)
        cls.temporary = tempfile.TemporaryDirectory(dir=scratch)
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name).resolve()
        for name in ('cases', 'output', 'submissions', 'kit', 'model'):
            (cls.root / name).mkdir()
        cls.policy_file = cls.root / 'policy.fixture'
        cls.policy_file.write_bytes(b'INERT OFFLINE POLICY FIXTURE; NEVER LOAD\n')
        cls.image = 'sha256:' + '5' * 64
        cls.pins = {'validator_image_digest': cls.image, 'apparmor_profile': main.PROFILE,
                    'apparmor_policy_sha256': sha256_file(cls.policy_file)}
        cls.materials_path = cls.root / 'materials.json'
        public_path = cls.root / 'public.json'
        write_json(public_path, {'case_ids': [f'public-{i}' for i in range(200)],
                                'package_names': [f'public-pkg-{i}' for i in range(188)]})
        cls.rows, facts = [], {}
        resource = asdict(CaseResources())
        for source, target in sorted(DIRECTIONS):
            for i in range(50):
                cid = f'{source}-{target}-{i}'
                case = cls.root / 'cases' / cid
                case.mkdir()
                (case / 'input').mkdir()
                (case / 'input/source.dsc').write_bytes(b'INERT SOURCE FIXTURE; NOT A BUILD\n')
                write_json(case / 'manifest.json', {'case_id': cid, 'package_type': 'deb',
                    'build': {'recipe': 'input/source.dsc', 'architecture': target,
                              'timeout_seconds': resource['build_timeout_seconds']}})
                write_json(case / 'environment.json', {**cls.pins, 'case_id': cid,
                    'environment_scope': 'official-hidden-300', 'source_arch': source, 'target_arch': target})
                digest = tree_digest(case)
                cls.rows.append({'case_id': cid, 'package_name': f'pkg-{cid}', 'source_version': '1.0-1',
                    'source_arch': source, 'target_arch': target, 'resources': dict(resource),
                    'snapshot_id': 'CASE-' + stable_digest({'case_id': cid, 'tree_sha256': digest})[:40],
                    'tree_sha256': digest})
                facts[cid] = {**cls.pins, 'frozen_tree_sha256': digest,
                    'source_hashes_verified': True, 'dependencies_payload_verified': True, 'resolver_passed': True,
                    'target_baseline_reached_real_build': True, 'target_baseline_source_failure_confirmed': True,
                    'validator_image_binding': 'exact-baseline-boundary-image',
                    'target_policy_binding': 'root-observer-before-after-and-boundary-profile',
                    'target_baseline_bootstrap_completed': True,
                    'target_baseline_bootstrap_evidence_basis':
                        'normal-debootstrap-completion-before-package-build-v1'}
        configuration = EvaluationConfig(enabled=True, case_ids=tuple(r['snapshot_id'] for r in cls.rows),
            case_set_version='offline-loader-fixture', case_set_digest=cls.selection_digest(cls.rows),
            runtime_image_digest='sha256:' + '6' * 64, validator_image_digest=cls.image,
            protocol_version='0.1', protocol_config_hash='7' * 64, feedback_policy='hidden',
            validator_isolation='constrained_container', isolation_attestation=str(cls.root / 'attestation.fixture'),
            isolation_runtime_implementation_sha256='8' * 64, isolation_launcher_implementation_sha256='9' * 64,
            isolation_apparmor_policy_sha256=cls.pins['apparmor_policy_sha256'],
            isolation_resource_policy_sha256='a' * 64, isolation_node_fingerprint='b' * 64,
            formal_model_policy=FORMAL_MODEL_POLICY)
        cls.materials_template = {**cls.pins, 'schema_version': 'material-freeze-proposal-v1',
            'scope': 'accepted-before-participant-execution',
            'evidence_scope': 'material-evidence-only-not-runtime-or-isolation-acceptance', 'cases': facts}
        cls.tools = {name: {'path': str(cls.root / name), 'version': 'inert-fixture', 'sha256': 'c' * 64}
                     for name in ('libarchive', 'dpkg_deb')}
        for tool in cls.tools.values():
            Path(tool['path']).write_bytes(b'INERT TOOL FIXTURE; NEVER EXECUTE\n')
        cls.manifest_template = {**cls.pins, 'schema_version': 'buildbench.formal-runtime.v1',
            'scope': 'official-hidden-300', 'evaluation': asdict(configuration), 'cases': cls.rows,
            'automatic_retries': 0, 'build_feedback_attempt_limit': 0,
            'public_exclusion_file': str(public_path), 'public_exclusion_sha256': sha256_file(public_path),
            'material_acceptance_file': str(cls.materials_path), 'material_acceptance_sha256': '',
            'case_root': str(cls.root / 'cases'), 'output_root': str(cls.root / 'output'),
            'submission_root': str(cls.root / 'submissions'), 'kit_root': str(cls.root / 'kit'),
            'model': {'runtime_root': str(cls.root / 'model'), 'key_file': str(cls.root / 'never-read.fixture'),
                      'request_timeout_seconds': 600, 'max_output_tokens': 32768},
            'source_packaging_image': 'sha256:' + 'd' * 64, 'model_runtime_sha256': 'e' * 64,
            'agent_view_mode': 'source-and-metadata-v1', 'source_projection_mode': 'none',
            'admission': {}, 'model_concurrency': 1, 'artifact_tools': cls.tools,
            'apparmor_policy': str(cls.policy_file), 'apparmor_profiles_evidence': str(cls.root / 'never-read-observation'),
            'architecture_acceptances': [{
                'acceptance_id': 'inert-' + target, 'reviewer': 'offline-fixture-not-an-approval',
                'node_fingerprint': configuration.isolation_node_fingerprint, 'host_arch': 'aarch64',
                'target_arch': target, 'execution_mode': 'native' if target == 'aarch64' else 'binfmt-qemu',
                'validator_image': cls.image, 'agent_image': configuration.runtime_image_digest,
                'source_packaging_image': 'sha256:' + 'd' * 64, 'implementation_sha256': '8' * 64,
                'model_runtime_sha256': 'e' * 64, 'resource_profile_sha256': stable_digest(resource),
                'agent_view_mode': 'source-and-metadata-v1', 'projection_mode': 'none',
                'evidence_sha256': 'f' * 64, 'checks': dict.fromkeys(REQUIRED_CHECKS, True),
                'expires_at': '2099-01-01T00:00:00+00:00'} for target in ('aarch64', 'x86_64', 'riscv64')]}

    @staticmethod
    def selection_digest(rows):
        return stable_digest([{k: r[k] for k in ('snapshot_id', 'case_id', 'tree_sha256')} for r in rows])

    def setUp(self):
        self.manifest = deepcopy(self.manifest_template)
        self.materials = deepcopy(self.materials_template)
        # Only host ownership, accepted credentials/attestation and tool discovery
        # are replaced. Real paths, JSON, SHA-256 and FrozenBaselines still run.
        patches = [
            patch.object(main.FormalModelSettings, 'validate', return_value=None),
            patch.object(main.EvaluationConfig, 'readiness_error', return_value=None),
            patch.object(main.HostIdentityProbe, '_trusted_file', autospec=True,
                side_effect=lambda probe, path: sha256_file(physical_path(path, directory=False))),
            patch.object(main.HostIdentityProbe, '_artifact_tool_identity', return_value=deepcopy(self.tools)),
            patch.object(main.shutil, 'which', return_value=self.tools['dpkg_deb']['path']),
            patch.dict(os.environ, {'BB_FORMAL_ARTIFACT_LIBARCHIVE': self.tools['libarchive']['path']}),
            patch.object(main, 'model_factory', return_value=self.forbidden),
            patch.object(main, 'OfficialEvaluationStore', side_effect=self.forbidden),
            patch.object(main.FormalRuntimeExecutor, 'run', side_effect=self.forbidden),
            patch('subprocess.run', side_effect=self.forbidden),
            patch('subprocess.Popen', side_effect=self.forbidden),
            patch('socket.create_connection', side_effect=self.forbidden),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    @staticmethod
    def forbidden(*args, **kwargs):
        raise AssertionError('Loader tests must not call a process, model, network or database')

    def load(self):
        write_json(self.materials_path, self.materials)
        self.manifest['material_acceptance_sha256'] = sha256_file(self.materials_path)
        return main.load_runtime(self.manifest, database='')

    def rejects(self, message):
        with self.assertRaisesRegex(ValueError, message):
            self.load()

    def changed_file(self, path, data):
        original = path.read_bytes()
        self.addCleanup(path.write_bytes, original)
        path.write_bytes(data)

    def repin_tree(self, index=-1):
        row = self.manifest['cases'][index]
        digest = tree_digest(self.root / 'cases' / row['case_id'])
        row['tree_sha256'] = digest
        row['snapshot_id'] = 'CASE-' + stable_digest({'case_id': row['case_id'], 'tree_sha256': digest})[:40]
        self.materials['cases'][row['case_id']]['frozen_tree_sha256'] = digest
        self.manifest['evaluation']['case_ids'] = [r['snapshot_id'] for r in self.manifest['cases']]
        self.manifest['evaluation']['case_set_digest'] = self.selection_digest(self.manifest['cases'])

    def test_matching_v2_fields_and_all_300_real_fixture_trees_load_without_execution(self):
        configuration, executor, output, admission = self.load()
        self.assertEqual(300, len(executor.cases))
        self.assertEqual(self.root / 'output', output)
        self.assertEqual(self.manifest['evaluation'], asdict(configuration))
        self.assertEqual(self.manifest['model']['max_output_tokens'], executor.config.model.max_output_tokens)
        self.assertEqual(self.manifest['model']['request_timeout_seconds'], executor.config.model.request_timeout_seconds)
        self.assertEqual(0, self.manifest['automatic_retries'])
        self.assertEqual(0, self.manifest['build_feedback_attempt_limit'])
        self.assertEqual('hidden', configuration.feedback_policy)
        self.assertEqual(FORMAL_MODEL_POLICY, executor.config.model_call_policy)
        self.assertIs(executor.admission, admission)
        self.assertTrue(all(asdict(case.resources) == self.manifest['cases'][0]['resources']
                            for case in executor.cases.values()))
        main.HostIdentityProbe._trusted_file.assert_called_once()
        main.model_factory.assert_called_once_with(concurrency=1, on_infrastructure=admission.drain)
        main.FormalRuntimeExecutor.run.assert_not_called()
        main.OfficialEvaluationStore.assert_not_called()

    def test_runtime_top_level_missing_or_mismatched_pins_fail_even_when_materials_match_config(self):
        for key in self.pins:
            for missing in (False, True):
                with self.subTest(key=key, missing=missing):
                    self.manifest = deepcopy(self.manifest_template)
                    self.manifest.pop(key) if missing else self.manifest.update({key: 'wrong'})
                    self.rejects('Runtime material pins')

    def test_blank_malformed_or_mutable_config_pins_are_never_inferred(self):
        for key, bad in (('validator_image_digest', ''), ('validator_image_digest', 'image:latest'),
                         ('validator_image_digest', 'sha256:' + 'A' * 64),
                         ('isolation_apparmor_policy_sha256', ''), ('isolation_apparmor_policy_sha256', None),
                         ('isolation_apparmor_policy_sha256', 'sha256:' + '9' * 64)):
            with self.subTest(key=key, bad=bad):
                self.manifest['evaluation'] = deepcopy(self.manifest_template['evaluation'])
                self.manifest['evaluation'][key] = bad
                self.rejects('Exact Validator image and AppArmor policy')

    def test_changed_evaluation_image_or_policy_cannot_use_old_matching_material_claims(self):
        for key, value in (('validator_image_digest', 'sha256:' + '1' * 64),
                           ('isolation_apparmor_policy_sha256', '1' * 64)):
            with self.subTest(key=key):
                self.manifest = deepcopy(self.manifest_template)
                self.manifest['evaluation'][key] = value
                self.rejects('Runtime material pins')

    def test_actual_runtime_profile_is_authoritative_not_a_material_profile_claim(self):
        with patch.object(main, 'PROFILE', 'different-runtime-profile'):
            self.rejects('Runtime material pins')

    def test_material_top_level_missing_or_wrong_pins_fail_even_if_every_case_matches(self):
        for key in self.pins:
            for missing in (False, True):
                with self.subTest(key=key, missing=missing):
                    self.materials = deepcopy(self.materials_template)
                    self.materials.pop(key) if missing else self.materials.update({key: 'wrong'})
                    self.rejects('matching top-level runtime pins')

    def test_unknown_missing_or_old_material_schema_and_evidence_scope_are_rejected(self):
        for key, value in (('schema_version', None), ('schema_version', 'legacy'),
                           ('evidence_scope', None), ('evidence_scope', 'runtime-accepted')):
            with self.subTest(key=key, value=value):
                self.materials = deepcopy(self.materials_template)
                self.materials[key] = value
                self.rejects('Policy-bound material schema')

    def test_every_first_and_last_case_requires_all_pins_and_explicit_tree_binding(self):
        for index in (0, -1):
            cid = self.manifest['cases'][index]['case_id']
            for key in (*self.pins, 'frozen_tree_sha256', 'validator_image_binding', 'target_policy_binding'):
                for missing in (False, True):
                    with self.subTest(index=index, key=key, missing=missing):
                        self.materials = deepcopy(self.materials_template)
                        fact = self.materials['cases'][cid]
                        fact.pop(key) if missing else fact.update({key: 'wrong'})
                        self.rejects('Every Case material tree/image/profile/policy')

    def test_legacy_boolean_only_or_image_only_materials_are_not_silently_upgraded(self):
        for legacy in ('boolean-only', 'image-only'):
            with self.subTest(legacy=legacy):
                self.materials = deepcopy(self.materials_template)
                for value in (self.materials, *self.materials['cases'].values()):
                    value.pop('apparmor_profile')
                    value.pop('apparmor_policy_sha256')
                    if legacy == 'boolean-only':
                        value.pop('validator_image_digest')
                self.rejects('Policy-bound material schema')

    def test_every_case_requires_explicit_complete_normal_bootstrap_evidence(self):
        for index in (0, -1):
            cid = self.manifest['cases'][index]['case_id']
            for key, bad in (
                    ('target_baseline_bootstrap_completed', False),
                    ('target_baseline_bootstrap_completed', 1),
                    ('target_baseline_bootstrap_completed', None),
                    ('target_baseline_bootstrap_evidence_basis', 'dependency-recovery'),
                    ('target_baseline_bootstrap_evidence_basis', ''),
                    ('target_baseline_bootstrap_evidence_basis', None)):
                with self.subTest(index=index, key=key, bad=bad):
                    self.materials = deepcopy(self.materials_template)
                    self.materials['cases'][cid][key] = bad
                    self.rejects('Every Case material tree/image/profile/policy')
            for key in ('target_baseline_bootstrap_completed', 'target_baseline_bootstrap_evidence_basis'):
                with self.subTest(index=index, missing=key):
                    self.materials = deepcopy(self.materials_template)
                    self.materials['cases'][cid].pop(key)
                    self.rejects('Every Case material tree/image/profile/policy')

    def test_explicit_not_required_bootstrap_basis_is_supported(self):
        for fact in self.materials['cases'].values():
            fact['target_baseline_bootstrap_evidence_basis'] = \
                'debootstrap-not-required-by-config-or-runtime-marker-v1'
        _, executor, _, _ = self.load()
        self.assertEqual(300, len(executor.cases))

    def test_five_required_true_evidence_flags_and_complete_case_inventory_are_preserved(self):
        cid = self.manifest['cases'][-1]['case_id']
        for key in ('source_hashes_verified', 'dependencies_payload_verified', 'resolver_passed',
                    'target_baseline_reached_real_build', 'target_baseline_source_failure_confirmed'):
            for value in (False, 1, None):
                with self.subTest(key=key, value=value):
                    self.materials = deepcopy(self.materials_template)
                    self.materials['cases'][cid][key] = value
                    self.rejects('complete environment and negative-baseline evidence')
        self.materials = deepcopy(self.materials_template)
        self.materials['cases'].pop(cid)
        self.rejects('complete environment and negative-baseline evidence')

    def test_tampered_material_file_is_rejected_before_its_claims_are_read(self):
        self.load()
        self.materials_path.write_bytes(b'{}\n')
        with self.assertRaisesRegex(ValueError, 'Material acceptance evidence changed'):
            main.load_runtime(self.manifest, database='')

    def test_nonofficial_metadata_cannot_be_a_frozen_case(self):
        cid = self.manifest['cases'][-1]['case_id']
        path = self.root / 'cases' / cid / 'environment.json'
        value = json.loads(path.read_text(encoding='utf-8'))
        value['environment_scope'] = 'private-preparation-not-yet-accepted'
        self.changed_file(path, (json.dumps(value) + '\n').encode())
        self.repin_tree()
        self.rejects('Frozen Case environment metadata')

    def test_missing_environment_file_is_not_filled_from_material_claims(self):
        cid = self.manifest['cases'][-1]['case_id']
        path = self.root / 'cases' / cid / 'environment.json'
        original = path.read_bytes()
        self.addCleanup(path.write_bytes, original)
        path.unlink()
        self.repin_tree()
        self.rejects('Physical absolute organizer path required')

    def test_frozen_environment_pins_and_identity_must_match_even_with_rehashed_tree_and_claims(self):
        cid = self.manifest['cases'][-1]['case_id']
        path = self.root / 'cases' / cid / 'environment.json'
        old_bytes = path.read_bytes()
        self.addCleanup(path.write_bytes, old_bytes)
        for key, value in [*((key, 'wrong') for key in self.pins), ('case_id', 'another-case'),
                           ('source_arch', 'wrong-isa'), ('target_arch', 'wrong-isa')]:
            with self.subTest(key=key):
                environment = json.loads(old_bytes)
                environment[key] = value
                write_json(path, environment)
                self.repin_tree()
                with self.assertRaises(ValueError):
                    self.load()

    def test_source_manifest_case_identity_cannot_be_swapped_even_with_rehashed_material_facts(self):
        cid = self.manifest['cases'][-1]['case_id']
        path = self.root / 'cases' / cid / 'manifest.json'
        value = json.loads(path.read_text(encoding='utf-8'))
        value['case_id'] = 'another-case'
        self.changed_file(path, (json.dumps(value) + '\n').encode())
        self.repin_tree()
        self.rejects('Debian source and binary artifact verification')

    def test_file_payload_mutation_is_not_hidden_by_unchanged_material_claims(self):
        cid = self.manifest['cases'][-1]['case_id']
        self.changed_file(self.root / 'cases' / cid / 'input/source.dsc', b'MODIFIED INERT SOURCE\n')
        self.rejects('Frozen Case digest/identity mismatch')

    def test_consistent_fake_tree_claims_and_new_case_set_digest_cannot_substitute_for_actual_bytes(self):
        row = self.manifest['cases'][-1]
        row['tree_sha256'] = '0' * 64
        self.materials['cases'][row['case_id']]['frozen_tree_sha256'] = '0' * 64
        self.manifest['evaluation']['case_set_digest'] = self.selection_digest(self.manifest['cases'])
        self.rejects('Frozen Case digest/identity mismatch')

    def test_actual_root_policy_byte_change_is_rejected_even_when_all_config_and_material_claims_agree(self):
        self.changed_file(self.policy_file, b'DIFFERENT INERT POLICY\n')
        self.rejects('Actual root-owned AppArmor policy bytes')

    def test_root_policy_trust_failure_is_not_caught_or_replaced_with_a_claimed_hash(self):
        with patch.object(main.HostIdentityProbe, '_trusted_file', side_effect=ValueError('untrusted root fixture')):
            self.rejects('untrusted root fixture')

    def test_full_byte_guard_is_reused_and_still_detects_a_later_mutation(self):
        with patch('backend.runtime_baseline._scan', wraps=_scan) as scan:
            configuration, executor, _, _ = self.load()
            case = next(iter(executor.cases.values()))
            hashes = sum(call.kwargs.get('hash_files') is True for call in scan.call_args_list)
            self.assertEqual(300, hashes)
            executor.baselines.verify(case.root, case.tree_sha256)
            self.assertEqual(hashes, sum(call.kwargs.get('hash_files') is True for call in scan.call_args_list))
            self.changed_file(case.root / 'input/source.dsc', b'LATER INERT MUTATION\n')
            with self.assertRaisesRegex(ValueError, 'Frozen Case changed after preflight'):
                executor.baselines.verify(case.root, case.tree_sha256)

    def test_case_set_order_or_digest_changes_remain_rejected(self):
        for key, value in (('case_ids', list(reversed(self.manifest['evaluation']['case_ids']))),
                           ('case_set_digest', '0' * 64)):
            with self.subTest(key=key):
                self.manifest['evaluation'] = deepcopy(self.manifest_template['evaluation'])
                self.manifest['evaluation'][key] = value
                self.rejects('Case order|Case-set digest')

    def test_retry_feedback_and_hidden_result_protocol_are_not_widened(self):
        for key in ('automatic_retries', 'build_feedback_attempt_limit'):
            with self.subTest(key=key):
                self.manifest = deepcopy(self.manifest_template)
                self.manifest[key] = 1
                self.rejects('no-retry/no-build-feedback')
        for key, value in (('enabled', False), ('allow_unsafe_validator', True), ('feedback_policy', 'public_validation')):
            with self.subTest(key=key):
                self.manifest = deepcopy(self.manifest_template)
                self.manifest['evaluation'][key] = value
                self.rejects('Accepted private evaluation without unsafe bypass')


if __name__ == '__main__':
    unittest.main()
