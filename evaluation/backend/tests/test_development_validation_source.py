import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from backend.development_validation_source import (
    SourceAssemblyError, SourceInputError, assemble, inspect_source_input, source_files,
)


class SourceInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.baseline = self.root / 'baseline'
        self.submitted = self.root / 'submitted'
        (self.baseline / 'input').mkdir(parents=True)
        (self.submitted / 'input').mkdir(parents=True)
        self.recipe = 'demo_1.0-1.dsc'
        (self.baseline / 'manifest.json').write_text(json.dumps({'build': {'recipe': 'input/' + self.recipe}}))
        payload = b'source archive fixture'
        name = 'demo_1.0.orig.tar.gz'
        (self.baseline / 'input' / name).write_bytes(payload)
        self.dsc = (
            'Format: 3.0 (quilt)\nSource: demo\nVersion: 1.0-1\n'
            f'Files:\n {hashlib.md5(payload).hexdigest()} {len(payload)} {name}\n'
            f'Checksums-Sha256:\n {hashlib.sha256(payload).hexdigest()} {len(payload)} {name}\n'
        )
        (self.baseline / 'input' / self.recipe).write_text(self.dsc)

    def make_tree(self):
        tree = self.submitted / 'input'
        (tree / 'debian/source').mkdir(parents=True)
        (tree / 'debian/control').write_text('Source: demo\nSection: devel\nPriority: optional\nMaintainer: Example <example@example.org>\nBuild-Depends: debhelper-compat (= 13)\n\nPackage: demo\nArchitecture: any\nDescription: demo\n fixture\n')
        (tree / 'debian/changelog').write_text('demo (1.0-1) unstable; urgency=medium\n\n  * Fixture.\n\n -- Example <example@example.org>  Mon, 21 Sep 2026 00:00:00 +0000\n')
        (tree / 'debian/rules').write_text('#!/usr/bin/make -f\n%:\n\tdh $@\n')
        (tree / 'debian/rules').chmod(0o755)
        (tree / 'debian/source/format').write_text('3.0 (quilt)\n')
        (tree / 'code.txt').write_text('repaired\n')
        return tree

    def test_unpackaged_source_accepted_without_dsc(self):
        self.make_tree()
        self.assertEqual(inspect_source_input(self.baseline, self.submitted)['mode'], 'unpacked-source')

    def test_existing_source_package_still_accepted(self):
        shutil.copytree(self.baseline / 'input', self.submitted / 'input', dirs_exist_ok=True)
        self.assertEqual(inspect_source_input(self.baseline, self.submitted, verify_hashes=True)['mode'], 'source-package')

    def test_missing_companion_is_actionable(self):
        (self.submitted / 'input' / self.recipe).write_text(self.dsc)
        with self.assertRaisesRegex(SourceInputError, 'Required source package file'):
            inspect_source_input(self.baseline, self.submitted)

    def test_checksum_mismatch_rejected(self):
        shutil.copytree(self.baseline / 'input', self.submitted / 'input', dirs_exist_ok=True)
        (self.submitted / 'input/demo_1.0.orig.tar.gz').write_bytes(b'X' * len(b'source archive fixture'))
        with self.assertRaisesRegex(SourceInputError, 'checksum or size mismatch'):
            inspect_source_input(self.baseline, self.submitted, verify_hashes=True)

    def test_mixed_inputs_rejected(self):
        self.make_tree()
        (self.submitted / 'input' / self.recipe).write_text(self.dsc)
        with self.assertRaisesRegex(SourceInputError, 'Do not mix'):
            inspect_source_input(self.baseline, self.submitted)

    def test_extra_directory_and_incomplete_tree_rejected(self):
        (self.submitted / 'input/demo/debian').mkdir(parents=True)
        with self.assertRaisesRegex(SourceInputError, 'extra package folder'):
            inspect_source_input(self.baseline, self.submitted)

    def test_wrong_package_identity_rejected(self):
        tree = self.make_tree()
        (tree / 'debian/changelog').write_text('demo (2.0-1) unstable; urgency=medium\n')
        with self.assertRaisesRegex(SourceInputError, 'package name and version'):
            inspect_source_input(self.baseline, self.submitted)

    def test_baseline_errors_are_organizer_errors(self):
        (self.baseline / 'input' / self.recipe).unlink()
        with self.assertRaises(SourceAssemblyError):
            inspect_source_input(self.baseline, self.submitted)

    def test_unsafe_dsc_filename_rejected(self):
        path = self.submitted / 'input' / self.recipe
        path.write_text(self.dsc.replace('demo_1.0.orig.tar.gz', '../outside.tar.gz'))
        with self.assertRaisesRegex(SourceInputError, 'unsafe or invalid'):
            source_files(path, verify_hashes=False)

    @unittest.skipUnless(shutil.which('dpkg-source'), 'requires the Linux source packaging image')
    def test_real_quilt_roundtrip_retains_edits_deletions_and_binary_files(self):
        tree = self.make_tree()
        original = self.root / 'demo-1.0'
        shutil.copytree(tree, original)
        (original / 'code.txt').write_text('original\n')
        (original / 'delete.txt').write_text('remove me\n')
        (original / '.gitignore').write_text('ignored-by-default\n')
        archive = self.root / 'demo_1.0.orig.tar.gz'
        with tarfile.open(archive, 'w:gz') as stream:
            stream.add(original / 'code.txt', arcname='demo-1.0/code.txt')
            stream.add(original / 'delete.txt', arcname='demo-1.0/delete.txt')
            stream.add(original / '.gitignore', arcname='demo-1.0/.gitignore')
        subprocess.run(['dpkg-source', '-b', str(original)], cwd=self.root, check=True, capture_output=True)
        for path in self.root.glob('demo_1*'):
            if path.is_file():
                shutil.copy2(path, self.baseline / 'input' / path.name)
        (tree / 'new.bin').write_bytes(bytes(range(256)))
        for path in tree.rglob('*'):
            if path.is_file():
                path.chmod(0o755)
        output = self.root / 'assembled'
        output.mkdir()
        result = assemble(self.baseline, self.submitted, output)
        self.assertTrue(result['roundtrip_verified'])
        self.assertIn('code.txt', result['changed_paths'])
        self.assertIn('delete.txt', result['changed_paths'])
        unpacked = self.root / 'verified'
        subprocess.run(['dpkg-source', '--no-check', '-x', str(output / 'input' / self.recipe), str(unpacked)], check=True, capture_output=True)
        self.assertEqual((unpacked / 'code.txt').read_text(), 'repaired\n')
        self.assertFalse((unpacked / 'delete.txt').exists())
        self.assertFalse((unpacked / '.gitignore').exists())
        self.assertFalse((unpacked / 'code.txt').stat().st_mode & 0o111)
        self.assertEqual((unpacked / 'new.bin').read_bytes(), bytes(range(256)))
        self.assertEqual((tree / 'code.txt').read_text(), 'repaired\n')
        self.assertEqual((self.baseline / 'input' / self.recipe).read_text(), (self.root / self.recipe).read_text())

    @unittest.skipUnless(shutil.which('dpkg-source'), 'requires the Linux source packaging image')
    def test_native_and_legacy_source_formats_preserve_repairs(self):
        for source_format in ('3.0 (native)', '1.0'):
            with self.subTest(source_format=source_format), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                baseline, submitted, output = root/'baseline', root/'submitted', root/'output'
                (baseline/'input').mkdir(parents=True)
                tree = root/'demo-1.0'
                (tree/'debian/source').mkdir(parents=True)
                (tree/'debian/control').write_text('Source: demo\nMaintainer: Example <example@example.org>\n\nPackage: demo\nArchitecture: all\nDescription: demo\n fixture\n')
                (tree/'debian/changelog').write_text('demo (1.0) unstable; urgency=medium\n\n  * Fixture.\n\n -- Example <example@example.org>  Mon, 21 Sep 2026 00:00:00 +0000\n')
                (tree/'debian/rules').write_text('#!/usr/bin/make -f\n')
                (tree/'debian/rules').chmod(0o755)
                (tree/'debian/source/format').write_text(source_format+'\n')
                (tree/'code.txt').write_text('original\n')
                subprocess.run(['dpkg-source','-b',str(tree)],cwd=root,check=True,capture_output=True)
                for path in root.glob('demo_*'):
                    shutil.copy2(path,baseline/'input'/path.name)
                (baseline/'manifest.json').write_text(json.dumps({'build':{'recipe':'input/demo_1.0.dsc'}}))
                shutil.copytree(tree,submitted/'input')
                (submitted/'input/code.txt').write_text('repaired\n')
                output.mkdir()
                self.assertTrue(assemble(baseline,submitted,output)['roundtrip_verified'])



if __name__ == '__main__':
    unittest.main()
