from pathlib import Path
import json
import tempfile
from types import SimpleNamespace
import unittest

from backend.formal_environment import EnvironmentTemplates, dsc_environment
from backend.runtime_baseline import sha256_file
from backend.runtime_validator import digest_json


class EnvironmentTemplateTests(unittest.TestCase):
    def test_frozen_template_selected_only_for_matching_replayed_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / 'input').mkdir()
            recipe = root / 'input/source.dsc'
            source = ('Format: 3.0 (quilt)\nSource: pkg\nVersion: 1\nBuild-Depends: debhelper\n'
                      'Package-List:\n pkg deb misc optional arch=any\n')
            recipe.write_text(source, encoding='utf-8')
            self.assertEqual(dsc_environment(recipe)['package-list'], ' pkg deb misc optional arch=any')
            build = {'recipe': 'input/source.dsc', 'buildconfig': 'config'}
            (root / 'config').write_text('frozen build configuration', encoding='utf-8')
            (root / 'manifest.json').write_text(json.dumps({'case_id': 'case', 'build': build}), encoding='utf-8')
            lock = root / 'dependencies.snapshot-lock.json'
            lock.write_text('{"packages":[]}', encoding='utf-8')
            evidence = root / 'acceptance.json'
            evidence.write_text(json.dumps({'case_id': 'case', 'status': 'passed',
                                            'model_requests': 0, 'template_unchanged': True}), encoding='utf-8')
            inputs = {'case_id': 'case', 'build': build, 'packages': [],
                      'buildconfig_sha256': sha256_file(root / 'config'),
                      'dependency_lock_sha256': sha256_file(lock),
                      'dsc_environment': dsc_environment(recipe),
                      'protocol': 'buildbench-dependency-template-v1',
                      'vm_policy': 'isolated-chroot-no-network'}
            parent, warm = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
            entry = {'warm_image': warm, 'cold_parent_image': parent,
                     'acceptance_report': str(evidence), 'acceptance_sha256': sha256_file(evidence),
                     'descriptor': {'key': digest_json(inputs), 'inputs': inputs}}
            templates = EnvironmentTemplates(
                {'protocol': 'buildbench-validated-environment-images-v1', 'entries': {'case': entry}},
                [SimpleNamespace(case_id='case', root=root)], parent,
                image_layers=lambda _: {parent: ['parent'], warm: ['parent', 'warm']})
            self.assertEqual(templates.select(root, root), (warm, 'validated_template'))
            recipe.write_text(source.replace('debhelper', 'cmake'), encoding='utf-8')
            self.assertEqual(templates.select(root, root), (None, 'environment_identity_changed'))

            # The original descriptor can contain Dgit metadata that
            # dpkg-source omits when it reassembles the patched source.
            recipe.write_text(source + 'Dgit: original-tree\n', encoding='utf-8')
            proof = {
                'case_id': 'case', 'status': 'prepared_and_entry_checked',
                'model_requests': 0, 'agent_started': False, 'target_source_builds': 0,
                'template_unchanged': True, 'template_image_payload_verified': True,
                'clean_replay_verified': True, 'roundtrip_verified': True,
                'descriptor': entry['descriptor'], 'warm_image': warm, 'cold_parent_image': parent,
                'original_source_descriptor_sha256': sha256_file(recipe),
                'validator_container_entry': {'image': warm},
            }
            evidence.write_text(json.dumps(proof), encoding='utf-8')
            entry['acceptance_sha256'] = sha256_file(evidence)
            canonical = EnvironmentTemplates(
                {'protocol': 'buildbench-validated-environment-images-v1', 'entries': {'case': entry}},
                [SimpleNamespace(case_id='case', root=root)], parent,
                image_layers=lambda _: {parent: ['parent'], warm: ['parent', 'warm']})
            with tempfile.TemporaryDirectory() as reassembled:
                assembled = Path(reassembled).resolve()
                (assembled / 'input').mkdir()
                patched = assembled / 'input/source.dsc'
                patched.write_text(source, encoding='utf-8')
                self.assertEqual(canonical.select(root, assembled), (warm, 'validated_template'))
                patched.write_text(source.replace('debhelper', 'cmake'), encoding='utf-8')
                self.assertEqual(canonical.select(root, assembled), (None, 'environment_identity_changed'))

                fallback = 'sha256:' + 'c' * 64
                entry['cold_fallback_image'] = fallback
                layers = {parent: ['parent'], fallback: ['parent', 'fix'], warm: ['parent', 'fix', 'warm']}
                compatible = EnvironmentTemplates(
                    {'protocol': 'buildbench-validated-environment-images-v1', 'entries': {'case': entry}},
                    [SimpleNamespace(case_id='case', root=root)], parent, image_layers=lambda _: layers)
                self.assertEqual(compatible.select(root, assembled), (fallback, 'environment_identity_changed'))
                layers[warm] = ['parent', 'warm']
                with self.assertRaisesRegex(ValueError, 'not derived'):
                    EnvironmentTemplates(
                        {'protocol': 'buildbench-validated-environment-images-v1', 'entries': {'case': entry}},
                        [SimpleNamespace(case_id='case', root=root)], parent, image_layers=lambda _: layers)
