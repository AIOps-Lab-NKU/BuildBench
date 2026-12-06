from pathlib import Path
import unittest
from unittest.mock import Mock

from backend.runtime_preflight import HostIdentityProbe


class ArtifactToolInventoryTests(unittest.TestCase):
    def setUp(self):
        self.inventory = {
            'dpkg_deb': {'path': str(Path('/usr/bin/dpkg-deb').absolute()),
                         'sha256': 'a' * 64, 'version': '1.22.6'},
            'libarchive': {'path': str(Path('/usr/lib/libarchive.so.13.7.2').absolute()),
                           'sha256': 'a' * 64, 'version': '3.7.2'},
        }
        self.probe = HostIdentityProbe(Mock(), apparmor_policy=Path('/policy'),
                                       targets=['aarch64'], artifact_tools=self.inventory)
        self.probe._trusted_file = Mock(return_value='a' * 64)

    def test_all_tool_hashes_are_observed(self):
        self.assertEqual(self.probe._artifact_tool_identity(), self.inventory)
        self.assertEqual(self.probe._trusted_file.call_count, 2)

    def test_drift_is_rejected(self):
        self.probe._trusted_file.return_value = 'b' * 64
        with self.assertRaises(ValueError):
            self.probe._artifact_tool_identity()

    def test_unbounded_or_ambiguous_tool_inventory_is_rejected(self):
        for name, value in [('path', 'relative.so'), ('sha256', 'a'), ('version', '')]:
            with self.subTest(name=name):
                original = self.inventory['libarchive'][name]
                self.inventory['libarchive'][name] = value
                with self.assertRaises(ValueError):
                    self.probe._artifact_tool_identity()
                self.inventory['libarchive'][name] = original
        self.inventory['unknown'] = {}
        with self.assertRaises(ValueError):
            self.probe._artifact_tool_identity()


if __name__ == '__main__':
    unittest.main()
