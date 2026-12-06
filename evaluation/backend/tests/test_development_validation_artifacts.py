import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

from backend.development_validation_artifacts import (
    ArtifactPolicyError, audit_artifact_policy, linux_arch_matches,
)


class ArtifactPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'input').mkdir()
        self.dsc = self.root / 'input/buteo-sync-plugins_1.dsc'
        self.dsc.write_text(
            'Format: 3.0 (quilt)\nSource: buteo-sync-plugins\nVersion: 1:1.0-2\n'
            'Binary: buteo-syncfw-plugins-doc, buteo-syncfw-plugins\nPackage-List:\n'
            ' buteo-syncfw-plugins-doc deb doc optional arch=all\n'
            ' buteo-syncfw-plugins deb x11 optional arch=any\n')
        self.manifest = {'case_id': 'test', 'package_type': 'deb',
                         'build': {'architecture': 'aarch64', 'recipe': 'input/' + self.dsc.name},
                         'expected_artifacts': {'binary': ['buteo-sync-plugins_*_arm64.deb'],
                                                'source': ['buteo-sync-plugins_*.dsc']}}

    def test_source_name_is_not_binary_name(self):
        before = copy.deepcopy(self.manifest)
        row = audit_artifact_policy(self.root, self.manifest)
        self.assertEqual(row['after']['binary'], ['buteo-syncfw-plugins_*_arm64.deb'])
        self.assertEqual(before, self.manifest)
        self.assertEqual(row['anchor']['architecture'], 'arm64')

    def test_correct_rule_is_unchanged(self):
        self.manifest['expected_artifacts']['binary'] = ['buteo-syncfw-plugins_*_arm64.deb']
        self.assertFalse(audit_artifact_policy(self.root, self.manifest)['changed'])

    def test_existing_broad_rule_not_broadened_further(self):
        self.manifest['expected_artifacts']['binary'] = ['*.deb']
        self.assertFalse(audit_artifact_policy(self.root, self.manifest)['changed'])

    def test_all_only_output(self):
        self.dsc.write_text(self.dsc.read_text().replace('arch=any', 'arch=all'))
        row = audit_artifact_policy(self.root, self.manifest)
        self.assertTrue(row['after']['binary'][0].endswith('_all.deb'))

    def test_architecture_restricted_output(self):
        self.dsc.write_text(self.dsc.read_text().replace('arch=any', 'arch=amd64'))
        row = audit_artifact_policy(self.root, self.manifest)
        self.assertEqual(row['anchor']['name'], 'buteo-syncfw-plugins-doc')

    def test_conditional_output_not_selected_as_anchor(self):
        self.dsc.write_text(self.dsc.read_text().replace('arch=any', 'arch=any profile=stage1'))
        self.assertEqual(audit_artifact_policy(self.root, self.manifest)['anchor']['architecture'], 'all')

    def test_unsupported_target_fails_closed(self):
        self.manifest['build']['architecture'] = 'armhf'
        with self.assertRaises(ArtifactPolicyError):
            audit_artifact_policy(self.root, self.manifest)

    def test_bad_source_pattern_and_epoch(self):
        self.manifest['expected_artifacts']['source'] = ['wrong_*.dsc']
        row = audit_artifact_policy(self.root, self.manifest)
        self.assertEqual(row['after']['source'], ['buteo-sync-plugins_*.dsc'])
        self.assertNotIn('1:1.0', row['anchor']['filename'])

    def test_missing_package_list_fails_closed(self):
        self.dsc.write_text('Source: test\nVersion: 1\nBinary: test\n')
        with self.assertRaises(ArtifactPolicyError):
            audit_artifact_policy(self.root, self.manifest)

    def test_linux_architecture_scope(self):
        for arch in ['amd64', 'arm64', 'riscv64']:
            for pattern in ['all', 'any', 'linux-any', arch, 'any-' + arch]:
                self.assertTrue(linux_arch_matches(arch, pattern))
            for pattern in ['any-arm', 'i386', 'hurd-' + arch, 'kfreebsd-' + arch]:
                self.assertFalse(linux_arch_matches(arch, pattern))
        with self.assertRaises(ArtifactPolicyError):
            linux_arch_matches('arm64', '!amd64')

    def test_hidden_riscv64_uses_the_official_binary_name(self):
        self.manifest['build']['architecture'] = 'riscv64'
        self.manifest['expected_artifacts']['binary'] = ['buteo-sync-plugins_*_riscv64.deb']
        row = audit_artifact_policy(self.root, self.manifest)
        self.assertEqual(row['after']['binary'], ['buteo-syncfw-plugins_*_riscv64.deb'])
        self.assertEqual(row['anchor']['architecture'], 'riscv64')



if __name__ == '__main__':
    unittest.main()
